"""The store: plan, verify, and apply a flush. See docs/writing-safely.md."""

from __future__ import annotations

import difflib
import hashlib
import os
import posixpath
import re
from collections import defaultdict
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal

from beancount.core import data
from beancount.ops import validation
from beancount.parser import booking, parser
from filelock import FileLock, Timeout

from .atomic import Changeset, Journal
from .canonical import (
    ID_KEY,
    SOURCE_META,
    CTxn,
    canonical_directive,
    canonical_meta,
    canonical_txn,
    clean_text,
    round_derived,
    sort_key,
)
from .config import CONFIG_NAME, Config
from .dedup import Item, dedup
from .documents import NAME_META, document_path, file_id, find_unrecorded
from .errors import CanonicalError, FlushError, StoreLocked  # FlushError is re-exported for callers
from .format import HEADER, render_directive, render_file, render_txn
from .partition import Layout, Period, discover, normalize, parse_path, partition_path, route
from .route import (
    IMPLICIT_PRICE_META,
    SYNTHETIC_FLAGS,
    account_key,
    cash_folds,
    key_to_path,
    open_settings,
    posting_currency,
)

JOURNAL = ".beancount-db.journal"
#: Held while a command reads and writes the store, so two can't run at once. Removed when the command ends.
LOCK = ".beancount-db.lock"
_ACCOUNT_TYPES = (data.Open, data.Close, data.Balance, data.Pad, data.Note, data.Document)
_INCLUDE = re.compile(r'^include\s+"([^"]+)"', re.MULTILINE)
_NEW_META = "__bdb_new__"
#: Files that don't keep a folder alive: macOS Finder writes these into any folder it opens.
_JUNK_FILES = frozenset({".DS_Store"})


class TxnKeys:
    """Keys that match each stored transaction with its input: its ``id``, or for a transaction without one (when
    ``assign_ids`` is off), its rendering plus a count of identical renderings seen so far."""

    def __init__(self):
        self.seen: dict[str, int] = defaultdict(int)

    def __call__(self, meta: dict, rendered: str) -> str:
        if ID_KEY in meta:
            return str(meta[ID_KEY])
        n = self.seen[rendered]
        self.seen[rendered] += 1
        return f"{rendered}\n#{n}"


def _shown(key: str) -> str:
    """A transaction key as it appears in a message: the id, or the first line of the rendering."""
    return key.split("\n", 1)[0]


def index_order(rel: str, account_file: str = "account.bdb"):
    """Sort key for the index: by account folder, its account file first, then its partitions in time order.

    A quarter sorts before October (``2026-Q3`` before ``2026-10``) because it starts first. Partitions that start on
    the same day put the coarser one first.
    """
    folder, _, name = rel.rpartition("/")
    if name == account_file:
        return (tuple(folder.split("/")), 0)
    parsed = parse_path(rel)
    if parsed is not None:
        account_folder, period = parsed
        return (tuple(account_folder.split("/")), 1, period.start, -period.rank)
    return (tuple(folder.split("/")), 2, name)


def sha256(path: str) -> str | None:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return None


@dataclass
class Plan:
    root: str
    layout: Layout
    #: Every store file's correct content, by store-relative path.
    rendered: dict[str, str]
    #: Files whose content differs from disk (including the index).
    writes: dict[str, str]
    #: Store files to remove.
    removes: list[str]
    #: Document files to bring to their location: (absolute source, store-relative target).
    moves: list[tuple[str, str]]
    #: Document sources to delete once the changeset is applied.
    remove_sources: list[str]
    #: Hash of every path the plan touches, as read (None if the file didn't exist).
    hashes: dict[str, str | None]
    dropped: list[Item]
    #: Files in document folders the plan adds a directive for: (store-relative path, date).
    recorded: list[tuple[str, date]]
    #: Files in document folders that have no directive and can't be given one: (store-relative path, reason).
    unrecorded: list[tuple[str, str]]
    #: Transactions in each partition, by account folder. A partition can hold only documents, and then has none.
    counts: dict[str, dict[Period, int]]
    #: Canonical transactions by id, with the input entries they came from.
    sources: dict[str, data.Transaction] = field(default_factory=dict)
    canonical: dict[str, str] = field(default_factory=dict)
    routed: int = 0
    #: The configuration resolved against the ledger (precision and account types) that the plan was rendered with.
    config: Config | None = None
    #: Store-relative folders that will hold no files once the plan is applied, deepest first.
    empty_dirs: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.writes or self.removes or self.moves or self.remove_sources or self.empty_dirs)

    def summary(self) -> str:
        lines = []
        for rel in sorted(self.writes):
            lines.append(f"{'write' if self.hashes.get(rel) else 'create'} {rel}")
        lines += [f"remove {rel}" for rel in sorted(self.removes)]
        lines += [f"record document {rel} on {day}" for rel, day in self.recorded]
        lines += [f"move {src} → {dst}" for src, dst in self.moves]
        lines += [f"remove empty folder {rel}" for rel in self.empty_dirs]
        lines += [f"drop duplicate {type(i.entry).__name__} on {i.entry.date}" for i in self.dropped]
        lines += self.warnings()
        lines.append(
            f"{self.routed} entries in {len(self.rendered) - 1} files; {len(self.writes)} to write, "
            f"{len(self.removes)} to remove, {len(self.moves)} documents to move, {len(self.dropped)} duplicates"
        )
        return "\n".join(lines)

    def warnings(self) -> list[str]:
        """What a flush can't put right by itself, one line each. It doesn't stop the flush."""
        return [f"no document directive for {rel}: {why}" for rel, why in self.unrecorded]


class Store:
    def __init__(self, root: str, config: Config | None = None):
        self.root = os.path.abspath(root)
        self.config = config or Config.load(os.path.join(self.root, CONFIG_NAME))
        self._lock = FileLock(os.path.join(self.root, LOCK), timeout=0)
        self._lock_depth = 0
        self.journal = Journal(os.path.join(self.root, JOURNAL), self.root)

    @contextmanager
    def lock(self):
        """Hold the store's lock, or raise :class:`StoreLocked` if another command holds it. Re-entrant.

        The lock file is removed when the outermost hold ends.
        """
        try:
            self._lock.acquire()
        except Timeout:
            raise StoreLocked(f"another beancount-db command is working on {self.root}") from None
        self._lock_depth += 1
        try:
            yield
        finally:
            self._lock_depth -= 1
            if self._lock_depth == 0:
                # Removed while still held, so no other process can lock this file in between. filelock notices when
                # the file it locked has been removed, and locks a new one instead.
                with suppress(OSError):
                    os.unlink(self._lock.lock_file)
            self._lock.release()

    # -----------------------------------------------------------------------------------------------------------------
    # Files

    def abspath(self, rel: str) -> str:
        return os.path.join(self.root, *rel.split("/"))

    def relpath(self, path: str) -> str:
        return os.path.relpath(path, self.root).replace(os.sep, "/")

    @property
    def index(self) -> str:
        return self.config.index

    def owned_files(self) -> set[str]:
        """Store files: everything the index includes, plus files named like store files."""
        owned = set()
        index_abs = self.abspath(self.index)
        if os.path.exists(index_abs):
            with open(index_abs) as f:
                owned |= {inc for inc in _INCLUDE.findall(f.read())}
        for rel_dir, period_list in discover(self.root).items():
            owned |= {partition_path(rel_dir, p) for p in period_list}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                rel = self.relpath(os.path.join(dirpath, name))
                if name == self.config.account_file or re.fullmatch(r"prices/[^/]+/\d{4}\.[^/]+\.bdb", rel):
                    owned.add(rel)
        return owned

    # -----------------------------------------------------------------------------------------------------------------
    # Plan

    def check_errors(self, errors) -> None:
        blocking = [e for e in errors if type(e).__name__ not in self.config.ignorable_errors]
        if blocking:
            raise FlushError(
                f"the ledger loaded with {len(blocking)} error(s); refusing to flush an incomplete ledger",
                [f"{type(e).__name__}: {e.message}" for e in blocking],
            )

    def check_loaded(self, options_map) -> None:
        """Refuse a ledger that doesn't include this store's index, such as one a loader cache took from a copy."""
        index = self.abspath(self.index)
        loaded = {os.path.realpath(p) for p in options_map.get("include", [])}
        if os.path.exists(index) and os.path.realpath(index) not in loaded:
            raise FlushError(
                f"the loaded ledger doesn't include this store's index ({self.index}); if the ledger was copied, "
                "remove the loader's .picklecache file next to it, or load with BEANCOUNT_DISABLE_LOAD_CACHE set"
            )

    def _book_new(self, new_entries, options_map, raw_cache) -> list:
        """Book new (unbooked) entries against the rest of the ledger, as written, without plugins."""
        if not new_entries:
            return []
        tagged = []
        for i, e in enumerate(new_entries):
            meta = dict(e.meta or {})
            meta[_NEW_META] = i
            if isinstance(e, data.Transaction):
                postings = [p._replace(meta={**(p.meta or {}), SOURCE_META: j}) for j, p in enumerate(e.postings)]
                e = e._replace(postings=postings)
            tagged.append(e._replace(meta=meta))
        raw_all = []
        for path in options_map.get("include", []):
            raw_all.extend(raw_cache(path))
        booked, errors = booking.book(data.sorted(raw_all + tagged), options_map)
        new_errors = [
            e
            for e in errors
            if (e.entry is not None and _NEW_META in (e.entry.meta or {}))
            or (isinstance(e.source, dict) and (_NEW_META in e.source or SOURCE_META in e.source))
        ]
        if new_errors:
            raise FlushError("new entries don't book", [_describe(e) for e in new_errors])
        out = [None] * len(tagged)
        for e in booked:
            i = (e.meta or {}).get(_NEW_META)
            if i is not None:
                out[i] = e
        if any(e is None for e in out):
            raise FlushError("booking dropped some new entries")
        # A new entry that doesn't balance would leave a ledger that no longer loads, and so can't be flushed again.
        unbalanced = validation.validate_check_transaction_balances(out, options_map)
        if unbalanced:
            raise FlushError("new entries don't balance", [_describe(e) for e in unbalanced])
        return list(zip(out, tagged, strict=True))

    def plan(self, entries, options_map, errors=(), new_entries=(), layout: Layout | None = None) -> Plan:
        """Work out the store's correct content and what has to change on disk. Writes nothing."""
        self.check_errors(errors)
        self.check_loaded(options_map)
        if self.journal.pending:
            raise FlushError("an interrupted flush left a journal; run recovery first")
        config = self.config.for_ledger(options_map)
        everything = list(entries) + list(new_entries)
        virtual, part_of, problems = open_settings(everything)
        if problems:
            raise FlushError("account settings in open metadata are invalid", problems)
        config = replace(config, folds={**cash_folds(everything, options_map), **part_of}, virtual_opens=virtual)
        if layout is None:
            layout = normalize(discover(self.root))
        owned = self.owned_files()
        owned_abs = {self.abspath(r) for r in owned}
        loaded = set(options_map.get("include", []))

        raw_files: dict[str, list] = {}

        def raw_cache(path):
            if path not in raw_files:
                raw_files[path] = parser.parse_file(path)[0] if os.path.exists(path) else []
            return raw_files[path]

        def raw_txn(e):
            filename, lineno = e.meta.get("filename"), e.meta.get("lineno")
            if filename not in loaded:
                return None
            for r in raw_cache(filename):
                if isinstance(r, data.Transaction) and r.meta.get("lineno") == lineno:
                    return r
            return None

        commodities = set()
        for e in list(entries) + list(new_entries):
            if isinstance(e, data.Commodity):
                commodities.add(e.currency)
            elif isinstance(e, data.Open):
                commodities.update(e.currencies or ())
            elif isinstance(e, data.Transaction):
                commodities.update(c for c in map(posting_currency, e.postings) if c)
            elif isinstance(e, data.Price):
                commodities.add(e.currency)

        recorded, unrecorded = [], []
        if self.config.scan_documents:
            recorded, unrecorded = self._scan_documents(everything, config)

        # Classify and canonicalize.
        problems: list[str] = []
        items: list[tuple[str, Item]] = []
        sources: dict[str, data.Transaction] = {}
        candidates = [(e, None) for e in entries] + self._book_new(list(new_entries), options_map, raw_cache)
        candidates += [(e, None) for e in recorded]
        for entry, raw_new in candidates:
            meta = entry.meta or {}
            filename = meta.get("filename") or ""
            if isinstance(entry, data.Transaction) and entry.flag in SYNTHETIC_FLAGS:
                continue
            if isinstance(entry, data.Price) and meta.get(IMPLICIT_PRICE_META):
                continue
            if raw_new is None:
                if filename.startswith("<"):
                    continue
                if filename in loaded and filename not in owned_abs:
                    continue  # lives in a file outside the store
            where = f"{filename}:{meta.get('lineno')}"
            try:
                if isinstance(entry, data.Transaction):
                    needs_raw = any(p.cost is not None for p in entry.postings)
                    raw = raw_new if raw_new is not None else (raw_txn(entry) if needs_raw else None)
                    c = canonical_txn(entry, raw, config)
                    key = key_to_path(c.key)
                    rel = partition_path(key, route(layout, key, c.date))
                    item = Item(c, source=entry)
                elif isinstance(entry, _ACCOUNT_TYPES):
                    c = canonical_directive(entry, config)
                    key = key_to_path(account_key(c.account, commodities, config))
                    if isinstance(c, data.Document):
                        rel = partition_path(key, route(layout, key, c.date))
                    else:
                        rel = f"{key}/{config.account_file}"
                    item = Item(c)
                    if isinstance(c, data.Document):
                        item.file_hash = sha256(c.filename)
                        item.file_id = file_id(c.filename)
                        item.name = meta.get(NAME_META)
                elif isinstance(entry, data.Price):
                    c = canonical_directive(entry, config)
                    rel = f"prices/{c.currency}/{c.date.year}.{c.currency}.bdb"
                    item = Item(c)
                else:
                    problems.append(f"{where}: a {type(entry).__name__} directive has no place in the store")
                    continue
            except CanonicalError as exc:
                problems.append(f"{where}: {exc}")
                continue
            items.append((rel, item))
        if problems:
            raise FlushError("some entries can't be stored", problems)

        # Never lose data: every entry written in a store file must come back out of the loader and be routed.
        accounted = {(e.meta.get("filename"), e.meta.get("lineno")) for e, _ in candidates if e.meta}
        for rel in sorted(owned):
            path = self.abspath(rel)
            if rel == self.index or not os.path.exists(path):
                continue
            for r in raw_cache(path):
                if (path, r.meta.get("lineno")) not in accounted:
                    problems.append(f"{rel}:{r.meta.get('lineno')}: {type(r).__name__} would be lost")
        if problems:
            raise FlushError("entries in store files didn't come back from the loader; refusing to flush", problems)

        # Duplicates first, so only the documents that are kept get placed. Documents dedup by file contents, so
        # their provisional rendering (with the path as loaded) is only used to order duplicates.
        def render(item, doc_path=None):
            e = item.entry
            if isinstance(e, CTxn):
                return render_txn(e, config)
            return render_directive(e, config, doc_path)

        for _, item in items:
            item.rendered = render(item, getattr(item.entry, "filename", None))
        rel_of = {id(item): rel for rel, item in items}
        kept, dropped = dedup([item for _, item in items], config)
        dropped_ids = {id(i) for i in dropped}
        kept_items = [(rel_of[id(item)], item) for item in kept]

        # Documents: each file has one location.
        if config.manage_documents:
            moves, remove_sources, doc_paths, doc_targets = self._plan_documents(kept_items, problems)
        else:
            # Leave the files where they are, and point to them relative to the file that will hold the directive.
            moves, remove_sources, doc_targets = [], [], set()
            doc_paths = {
                id(item): os.path.relpath(item.entry.filename, os.path.dirname(self.abspath(rel))).replace(os.sep, "/")
                for rel, item in kept_items
                if isinstance(item.entry, data.Document)
            }
        if problems:
            raise FlushError("document files can't be placed", problems)
        for item in kept:
            item.rendered = render(item, doc_paths.get(id(item)))

        # Files.
        by_file: dict[str, list[Item]] = defaultdict(list)
        for item in kept:
            by_file[rel_of[id(item)]].append(item)
        rendered: dict[str, str] = {}
        counts: dict[str, dict[Period, int]] = defaultdict(lambda: defaultdict(int))
        canonical_text: dict[str, str] = {}
        txn_key = TxnKeys()
        for rel, file_items in sorted(by_file.items()):
            file_items.sort(key=lambda i: sort_key(i.entry, i.rendered))
            rendered[rel] = render_file([i.rendered for i in file_items], config)
            partition = parse_path(rel)
            if partition is not None:
                key, period = partition
                counts[key][period] = sum(isinstance(i.entry, CTxn) for i in file_items)
            for i in file_items:
                if isinstance(i.entry, CTxn):
                    k = txn_key(i.entry.meta, i.rendered)
                    canonical_text[k] = i.rendered
                    sources[k] = i.source
        rendered[self.index] = HEADER + "".join(
            f'include "{rel}"\n' for rel in sorted(rendered, key=lambda r: index_order(r, config.account_file))
        )

        writes, hashes = {}, {}
        for rel, content in rendered.items():
            path = self.abspath(rel)
            current = None
            if os.path.exists(path):
                with open(path, "rb") as f:
                    current = f.read()
            if current != content.encode():
                writes[rel] = content
                hashes[rel] = hashlib.sha256(current).hexdigest() if current is not None else None
        removes = sorted(r for r in owned if r not in rendered and os.path.exists(self.abspath(r)))

        # On a filesystem that ignores case, two paths that differ only in case are one file, so writing one and
        # removing the other would lose it.
        by_folded: dict[str, set[str]] = defaultdict(set)
        for rel in list(rendered) + removes:
            by_folded[rel.casefold()].add(rel)
        clashes = sorted(" and ".join(sorted(paths)) for paths in by_folded.values() if len(paths) > 1)
        if clashes:
            raise FlushError("some store paths differ only in case", clashes)
        for rel in removes:
            hashes[rel] = sha256(self.abspath(rel))
        for src, dst in moves:
            hashes[dst] = None
            hashes[src] = sha256(src)

        return Plan(
            root=self.root,
            layout=layout,
            rendered=rendered,
            writes=writes,
            removes=removes,
            moves=moves,
            remove_sources=remove_sources,
            hashes=hashes,
            dropped=[i for _, i in items if id(i) in dropped_ids],
            recorded=[(self.relpath(e.filename), e.date) for e in recorded],
            unrecorded=[(rel, why) for rel, why in unrecorded if rel not in doc_targets],
            counts={k: dict(v) for k, v in counts.items()},
            sources=sources,
            canonical=canonical_text,
            routed=len(items),
            config=config,
            empty_dirs=self._folders(owned, set(rendered), set(removes), moves, remove_sources, doc_targets)
            if config.remove_empty_folders
            else [],
        )

    def _folders(self, owned, rendered, removes, moves, remove_sources, doc_targets) -> list[str]:
        """Folders under the root (hidden ones aside) that will hold no files once the plan is applied, deepest first.

        Raises FlushError if the store is moving all of its own files out of a folder that still holds other files,
        rather than leave those files behind on their own.
        """
        files, dirs = set(), set()
        for dirpath, dirnames, filenames in os.walk(self.root):
            hidden = [d for d in dirnames if d.startswith(".")]
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            rel_dir = self.relpath(dirpath)
            if rel_dir != ".":
                dirs.add(rel_dir)
            files |= {self.relpath(os.path.join(dirpath, d)) for d in hidden}  # a hidden folder keeps its parent
            files |= {self.relpath(os.path.join(dirpath, n)) for n in filenames if n not in _JUNK_FILES}
        sources = {self.relpath(src) for src in remove_sources if src.startswith(self.root + os.sep)}
        targets = doc_targets | {dst for _, dst in moves}
        after = (files - removes - sources) | rendered | targets
        managed_before = (set(owned) | doc_targets) & files
        managed_after = rendered | targets

        def ancestors(paths):
            out = set()
            for rel in paths:
                parent = os.path.dirname(rel)
                while parent and parent not in out:
                    out.add(parent)
                    parent = os.path.dirname(parent)
            return out

        vacated = ancestors(managed_before) - ancestors(managed_after)
        left_behind = sorted(f for f in after - managed_after if any(f.startswith(d + "/") for d in vacated))
        if left_behind:
            raise FlushError(
                "the store is moving its files out of folders that still hold other files; move or remove them first",
                left_behind,
            )
        return sorted(dirs - ancestors(after), key=lambda d: (-d.count("/"), d))

    def _scan_documents(self, entries, config) -> tuple[list[data.Document], list[tuple[str, str]]]:
        """Directives for the files in document folders that have none, and the files that can't have one."""
        documents = [e for e in entries if isinstance(e, data.Document)]
        opened = {e.account: e.date for e in entries if isinstance(e, data.Open)}
        found, skipped = find_unrecorded(
            self.root, {file_id(e.filename) for e in documents}, opened, set(config.account_types)
        )
        out = []
        if found and config.drop_duplicates:
            # A copy of a recorded document would only be dropped again as a duplicate, on every flush.
            same = {(e.date, e.account, sha256(e.filename)): e.filename for e in documents}
            for e in found:
                key = (e.date, e.account, sha256(e.filename))
                if key in same:
                    skipped.append((e.filename, f"it's a copy of {os.path.basename(same[key])}"))
                else:
                    same[key] = e.filename
                    out.append(e)
        else:
            out = found
        return out, sorted((self.relpath(path), why) for path, why in skipped)

    def _plan_documents(self, items, problems):
        moves, remove_sources, doc_paths = [], [], {}
        targets: dict[str, str | None] = {}
        for rel, item in items:
            e = item.entry
            if not isinstance(e, data.Document):
                continue
            src = e.filename
            # In the folder of the directive's own account, even when the directive is in a parent's file.
            target_rel = f"{key_to_path(e.account)}/{document_path(e.date, item.name or os.path.basename(src))}"
            doc_paths[id(item)] = posixpath.relpath(target_rel, posixpath.dirname(rel))
            target_abs = self.abspath(target_rel)
            if os.path.abspath(src) == target_abs or (item.file_hash and file_id(src) == file_id(target_abs)):
                targets[target_rel] = item.file_hash
                continue
            if item.file_hash is None:
                problems.append(f"document file {src} doesn't exist")
                continue
            existing = targets.get(target_rel) or sha256(target_abs)
            if existing is not None and existing != item.file_hash:
                problems.append(f"{target_rel} already holds a different file than {src}; rename or delete one")
                continue
            if existing is None:
                moves.append((src, target_rel))
            targets[target_rel] = item.file_hash
            remove_sources.append(src)
        # Never remove a file that's also in its place, for this directive or another one.
        in_place = {file_id(self.abspath(rel)) for rel in targets} - {None}
        remove_sources = [src for src in remove_sources if file_id(src) not in in_place]
        return moves, remove_sources, doc_paths, set(targets)

    # -----------------------------------------------------------------------------------------------------------------
    # Verify

    def verify(self, plan: Plan, options_map) -> None:
        """Re-parse and re-book the rendered store, and compare it with the input. Raises FlushError on any mismatch."""
        config = plan.config or self.config.for_ledger(options_map)
        problems = []
        parsed_store = []
        for rel, content in sorted(plan.rendered.items()):
            if rel == self.index:
                continue
            entries, errors, _ = parser.parse_string(content, report_filename=self.abspath(rel))
            problems += [f"{rel}: {e.message}" for e in errors]
            parsed_store.extend(entries)
        if problems:
            raise FlushError("the rendered store doesn't parse cleanly", problems)

        owned_abs = {self.abspath(r) for r in self.owned_files()} | {self.abspath(r) for r in plan.rendered}
        external = []
        for path in options_map.get("include", []):
            if path not in owned_abs and os.path.exists(path):
                external.extend(parser.parse_file(path)[0])
        booked, errors = booking.book(data.sorted(parsed_store + external), options_map)
        # A booking error may carry its entry or only its source location.
        store_errors = [e for e in errors if self._in_store(e.entry.meta if e.entry else e.source, plan)]
        if store_errors:
            raise FlushError("the rendered store doesn't book", [e.message for e in store_errors])

        raw_by_loc = {
            (e.meta["filename"], e.meta["lineno"]): e for e in parsed_store if isinstance(e, data.Transaction)
        }
        seen = set()
        txn_key = TxnKeys()
        by_file: dict[str, list[tuple[object, str]]] = defaultdict(list)
        for e in booked:
            if not self._in_store(e.meta, plan):
                continue
            rel = self.relpath(e.meta["filename"])
            try:
                if isinstance(e, data.Transaction):
                    raw = raw_by_loc.get((e.meta["filename"], e.meta["lineno"]))
                    c = canonical_txn(e, raw, config)
                    text = render_txn(c, config)
                else:
                    c = canonical_directive(e, config)
                    doc = None
                    if isinstance(e, data.Document):
                        doc = os.path.relpath(e.filename, os.path.dirname(e.meta["filename"])).replace(os.sep, "/")
                    text = render_directive(c, config, doc)
            except CanonicalError as exc:
                problems.append(f"{rel}:{e.meta.get('lineno')}: {exc}")
                continue
            by_file[rel].append((c, text))
            if not isinstance(e, data.Transaction):
                continue
            txn_id = txn_key(e.meta, text)
            seen.add(txn_id)
            source = plan.sources.get(txn_id)
            if source is None:
                problems.append(f"{_shown(txn_id)}: in the rendered store but not in the input")
            else:
                diff = _compare_txn(source, e)
                if diff:
                    problems.append(f"{_shown(txn_id)} ({e.date}): {diff}")
        for rel, content in plan.rendered.items():
            if rel == self.index:
                continue
            blocks = sorted(by_file.get(rel, []), key=lambda ct: sort_key(ct[0], ct[1]))
            again = render_file([t for _, t in blocks], config)
            if again != content:
                diff = difflib.unified_diff(
                    content.splitlines(), again.splitlines(), "rendered", "re-rendered", n=1, lineterm=""
                )
                shown = "\n    ".join(list(diff)[2:14])
                problems.append(f"{rel}: rendering isn't stable; re-rendering the parsed file differs:\n    {shown}")
        missing = set(plan.sources) - seen
        problems += [f"{_shown(k)}: in the input but missing from the rendered store" for k in sorted(missing)]
        stored = sum(1 for e in parsed_store) + len(plan.dropped)
        if stored != plan.routed:
            problems.append(f"{plan.routed} entries went in, but {stored} came out (including duplicates dropped)")
        if problems:
            raise FlushError("verification failed; nothing was written", problems)

    def _in_store(self, meta, plan: Plan) -> bool:
        """Whether an entry (by its metadata or source location) is in a file the plan renders."""
        filename = (meta or {}).get("filename", "")
        return filename.startswith(self.root + os.sep) and self.relpath(filename) in plan.rendered

    # -----------------------------------------------------------------------------------------------------------------
    # Apply

    def apply(self, plan: Plan) -> None:
        with self.lock():
            self._apply(plan)

    def _apply(self, plan: Plan) -> None:
        if self.journal.pending:
            raise FlushError("an interrupted flush left a journal; run recovery first")
        changed = []
        for rel, expected in plan.hashes.items():
            path = rel if os.path.isabs(rel) else self.abspath(rel)
            if sha256(path) != expected:
                changed.append(rel)
        if changed:
            raise FlushError("files changed since the plan was made; nothing was written", sorted(changed))

        # The index goes last, so a store whose index is in place has every file the index names.
        ordered = sorted(plan.writes, key=lambda r: (r == self.index, r))
        moved = {self.abspath(rel) for _, rel in plan.moves}
        self.journal.apply(
            Changeset(
                writes={self.abspath(rel): plan.writes[rel].encode("utf-8") for rel in ordered},
                copies=[(src, self.abspath(rel)) for src, rel in plan.moves],
                removes=[self.abspath(r) for r in plan.removes]
                + [src for src in plan.remove_sources if os.path.abspath(src) not in moved],
            )
        )
        self._remove_empty_dirs(plan.empty_dirs)

    def _remove_empty_dirs(self, rels: list[str]) -> None:
        """Remove folders the plan found empty, deepest first, if they still hold nothing but junk files."""
        for rel in rels:
            path = self.abspath(rel)
            if not os.path.isdir(path):
                continue
            names = os.listdir(path)
            if any(n not in _JUNK_FILES for n in names):
                continue
            for n in names:
                os.unlink(os.path.join(path, n))
            os.rmdir(path)

    def recover(self) -> bool:
        """Finish a flush a crash interrupted, and clean up temp files. Returns True if there was anything to do."""
        with self.lock():
            return self.journal.recover()

    # -----------------------------------------------------------------------------------------------------------------
    # Commands

    def flush(self, entries, options_map, errors=(), new_entries=(), dry_run=False, layout=None) -> Plan:
        with self.lock():
            if not dry_run:
                self.recover()
            plan = self.plan(entries, options_map, errors, new_entries, layout)
            self.verify(plan, options_map)
            if not dry_run and not plan.empty:
                self.apply(plan)
            return plan


def _describe(error) -> str:
    """A load or booking error with the entry it's about."""
    e = error.entry
    if e is None:
        return error.message
    what = " ".join(filter(None, [getattr(e, "payee", None), getattr(e, "narration", None)])) or type(e).__name__
    meta = {k: v for k, v in (e.meta or {}).items() if not k.startswith("_")}
    where = f"{os.path.basename(str(meta.get('filename', '?')))}:{meta.get('lineno', '?')}"
    return f"{error.message}: {e.date} {what} ({where})"


def _num(n):
    return round_derived(n) if isinstance(n, Decimal) else n


def _posting_sig(p: data.Posting):
    cost = None
    if p.cost is not None:
        cost = (_num(p.cost.number), p.cost.currency, p.cost.date, p.cost.label)
    price = (_num(p.price.number), p.price.currency) if p.price is not None else None
    meta = tuple(canonical_meta(p.meta).items())
    return (p.account, _num(p.units.number), p.units.currency, cost, price, p.flag, meta)


def _compare_txn(a: data.Transaction, b: data.Transaction) -> str | None:
    """Differences in meaning between an input transaction and its re-booked rendering."""
    if a.date != b.date or a.flag != b.flag:
        return "date or flag differs"
    if (clean_text(a.payee) or None) != (clean_text(b.payee) or None) or clean_text(a.narration) != clean_text(
        b.narration
    ):
        return "payee or narration differs"
    if set(a.tags or ()) != set(b.tags or ()) or set(a.links or ()) != set(b.links or ()):
        return "tags or links differ"
    ma = {k: v for k, v in canonical_meta(a.meta).items() if k != ID_KEY}
    mb = {k: v for k, v in canonical_meta(b.meta).items() if k != ID_KEY}
    if ma != mb:
        return f"metadata differs: {ma} vs {mb}"
    pa = sorted(map(_posting_sig, a.postings), key=repr)
    pb = sorted(map(_posting_sig, b.postings), key=repr)
    if pa != pb:
        return f"postings differ: {pa} vs {pb}"
    return None
