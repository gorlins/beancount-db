"""Import statements into the store with beangulp importers. See docs/importing.md.

The pipeline is beangulp's ``extract`` command, with the store in place of the printed output: identify each source
file, extract its entries, sort them, mark the ones the ledger already has, run the hooks, and flush what's left as
new entries. Needs beangulp (``pip install beancount-db[import]``); the rest of beancount-db doesn't.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

import beangulp
import click
from beancount.core import data
from beancount.core.number import MISSING
from beangulp import archive as bg_archive
from beangulp import extract as bg_extract
from beangulp import identify as bg_identify
from beangulp import utils as bg_utils
from beangulp.importer import Adapter, ImporterProtocol

from . import route
from .config import Config
from .documents import NAME_META, document_path, file_id, name_date, name_period, with_period_of
from .errors import BeancountDbError, IngestError
from .store import Plan, Store, sha256

#: Metadata key beangulp marks a duplicate with; its value is the existing entry it duplicates.
DUPLICATE = bg_extract.DUPLICATE
#: Metadata that says where an entry was read from, never copied onto an existing entry.
_LOCATION = frozenset({"filename", "lineno"})
#: Metadata key that holds the :class:`Match` of a duplicate while hooks run.
_MATCH = "__bdb_match__"


# ---------------------------------------------------------------------------------------------------------------------
# Matching new entries with the ledger


def _missing(amount) -> bool:
    return amount is None or amount is MISSING or amount.number is None or amount.number is MISSING


@dataclass(frozen=True)
class Line:
    """One line of a statement as a transaction states it: a posting with an amount, or the postings held at cost in
    one account and commodity, added up, because booking splits a sale across lots."""

    account: str
    currency: str
    at_cost: bool
    number: Decimal
    #: Indexes of the transaction's postings that make up the line.
    postings: tuple[int, ...]

    def same_amount(self, other: Line) -> bool:
        return (self.account, self.currency, self.at_cost, self.number) == (
            other.account,
            other.currency,
            other.at_cost,
            other.number,
        )


def _elided(txn: data.Transaction) -> tuple[int, data.Amount] | None:
    """The one posting an importer left for beancount to fill in, and its amount, when that's plain arithmetic: every
    other posting has units in one currency and no cost or price. A new entry isn't booked yet, so without this the
    other side of a transfer, as an importer usually writes it, would be no line at all."""
    missing = [i for i, p in enumerate(txn.postings) if _missing(p.units)]
    if len(missing) != 1:
        return None
    rest = [p for i, p in enumerate(txn.postings) if i != missing[0]]
    currencies = {p.units.currency for p in rest}
    if not rest or len(currencies) != 1 or any(p.cost is not None or p.price is not None for p in rest):
        return None
    return missing[0], data.Amount(-sum(p.units.number for p in rest), currencies.pop())


def lines(txn: data.Transaction, account: str | None = None) -> list[Line]:
    """``txn``'s lines in ``account`` and its sub-accounts, or in every account when ``account`` is None. A posting
    with its amount left out counts with the amount beancount would fill in, when that's plain arithmetic."""
    out, lots = [], {}
    elided = _elided(txn)
    for i, p in enumerate(txn.postings):
        units = elided[1] if elided and elided[0] == i else p.units
        if _missing(units) or (account and not _under(p.account, account)):
            continue
        if p.cost is None:
            out.append(Line(p.account, units.currency, False, units.number, (i,)))
        else:
            number, idx = lots.get((p.account, units.currency), (Decimal(0), ()))
            lots[(p.account, units.currency)] = (number + units.number, (*idx, i))
    return out + [Line(a, c, True, n, idx) for (a, c), (n, idx) in lots.items()]


def _differs(new: data.Amount, ledger: data.Amount) -> bool:
    """Whether ``new`` says something else than ``ledger``, at the precision the ledger writes it with (importers
    that go through floats produce digits like 91991.57000000000698)."""
    if new.currency != ledger.currency:
        return True
    exponent = ledger.number.as_tuple().exponent
    return new.number.quantize(Decimal(1).scaleb(exponent)) != ledger.number


def _meta_ids(meta, id_keys) -> set[tuple[str, str]]:
    return {(k, str(meta[k])) for k in id_keys if meta and meta.get(k) is not None}


def _other_key(entry):
    """What makes a directive other than a transaction the same as one the ledger has. The ledger's copy wins."""
    match entry:
        case data.Balance():
            return ("balance", entry.date, entry.account, entry.amount.currency)
        case data.Price():
            return ("price", entry.date, entry.currency, entry.amount.currency)
        case data.Note():
            return ("note", entry.date, entry.account, entry.comment)
        case data.Document():
            return ("document", entry.date, entry.account, os.path.basename(entry.filename))
        case data.Open() | data.Close():
            return (type(entry).__name__, entry.account)
        case data.Commodity():
            return ("commodity", entry.currency)
        case data.Event():
            return ("event", entry.date, entry.type, entry.description)
    return None


@dataclass
class Match:
    """An existing entry a new one duplicates. For transactions, which line of the existing transaction each of the
    new one's statement lines is, and the ids they disagree on."""

    target: object
    #: (new line, existing line) pairs.
    pairs: list[tuple[Line, Line]] = field(default_factory=list)
    #: Descriptions of ids the two lines of a pair both have for one key, with different values.
    conflicts: list[str] = field(default_factory=list)


class Matcher:
    """Pairs the statement lines of each file's transactions with lines of existing transactions, one to one.

    Ids are a property of a posting (a line), not of a transaction: one transaction can have a line on each of
    several statements, such as the two sides of a transfer, and one statement can list several lines of one
    transaction, such as the principal, interest, and escrow of a loan payment. A transaction-level id counts as the
    id of the transaction's one line in a real account (in a new transaction: its one line in the statement's
    account); on a transaction with more than one, such as a transfer, it's ambiguous and doesn't count.

    A new transaction is an existing one when:

    - a line of each shares an id (any of ``id_keys``), and the existing line is in the statement's account, since
      banks only keep ids unique within an account. The new transaction's other lines pair with the existing one's by
      id or amount where they can. Or else
    - they're on the same date, and every line the new one states in the statement's account (or its sub-accounts)
      pairs with a line of the existing one with the same account and amount. Legs in other accounts (categories,
      fees, income) are the importer's guesses, which people edit, so they don't take part, unless no leg is in the
      statement's account.

    Within a file, each existing line pairs at most once, and every id match is made before any match by amount, so
    two identical charges on one day are two transactions unless the ledger has two. Each file matches on its own
    (see :meth:`match_file`), so overlapping statements each match the ledger's copy. A pair whose lines have
    different values for one id key is a conflict, which the caller treats as an error. Other directives match by
    :func:`_other_key`.
    """

    def __init__(self, existing, id_keys=(), config: Config | None = None):
        self.id_keys = tuple(id_keys)
        self.config = config or Config()
        self.by_id: dict[tuple[str, str], list] = defaultdict(list)
        self.by_date: dict = defaultdict(list)
        self.others: dict = {}
        self.add(existing)

    def add(self, entries) -> None:
        """Make ``entries`` matchable, such as the new entries of a file, so later files don't add them again."""
        for e in entries:
            if isinstance(e, data.Transaction):
                ids = _meta_ids(e.meta, self.id_keys).union(*(_meta_ids(p.meta, self.id_keys) for p in e.postings))
                for key in sorted(ids):
                    self.by_id[key].append(e)
                self.by_date[e.date].append(e)
            else:
                key = _other_key(e)
                if key is not None:
                    self.others.setdefault(key, e)

    # Ids of lines

    def _real_lines(self, txn) -> list[Line]:
        return [ln for ln in lines(txn) if route.is_real(ln.account, self.config)]

    def existing_ids(self, txn, line: Line) -> set[tuple[str, str]]:
        """The ids of a line of an existing transaction: its postings' own, plus the transaction's when the line is
        the transaction's only one in a real account."""
        ids = set().union(*(_meta_ids(txn.postings[i].meta, self.id_keys) for i in line.postings))
        real = self._real_lines(txn)
        if len(real) == 1 and real[0] == line:
            ids |= _meta_ids(txn.meta, self.id_keys)
        return ids

    def new_ids(self, txn, line: Line, statement: list[Line]) -> set[tuple[str, str]]:
        """The ids of a line of a new transaction: its postings' own, plus the transaction's when the line is the
        only one in the statement."""
        ids = set().union(*(_meta_ids(txn.postings[i].meta, self.id_keys) for i in line.postings))
        if len(statement) == 1:
            ids |= _meta_ids(txn.meta, self.id_keys)
        return ids

    # Matching

    def match_file(self, entries, account: str | None = None) -> list[Match | None]:
        """The match of each of ``entries``, from one statement of ``account``, or None for an entry that's new."""
        used: set[tuple[int, tuple[int, ...]]] = set()
        found: list[Match | None] = [None] * len(entries)
        statements = {}
        for i, e in enumerate(entries):
            if isinstance(e, data.Transaction):
                statements[i] = lines(e, account) or lines(e)
            else:
                key = _other_key(e)
                target = self.others.get(key) if key is not None else None
                found[i] = Match(target) if target is not None else None

        for i, statement in statements.items():  # by id
            e = entries[i]
            for line in statement:
                for key in sorted(self.new_ids(e, line, statement)):
                    for cand in self.by_id.get(key, ()):
                        if any(
                            (id(cand), c.postings) not in used and key in self.existing_ids(cand, c)
                            for c in lines(cand, account)
                        ):
                            found[i] = self._pair(e, statement, cand, used, by_amount=False)
                            break
                    if found[i]:
                        break
                if found[i]:
                    break

        for i, statement in statements.items():  # by date and amount
            if found[i] is not None:
                continue
            # A look-alike with another id is tried last: pairing with it is an error, while an earlier candidate
            # without one is simply the same transaction.
            tries = [
                self._pair(entries[i], statement, cand, set(used), by_amount=True)
                for cand in self.by_date.get(entries[i].date, ())
            ]
            best = next((m for m in tries if m and not m.conflicts), None) or next((m for m in tries if m), None)
            if best is not None:
                found[i] = self._pair(entries[i], statement, best.target, used, by_amount=True)
        return found

    def _pair(self, new, statement, cand, used, *, by_amount: bool) -> Match | None:
        """Pair ``statement``'s lines with ``cand``'s unused lines: by id, then by account and amount. By amount,
        every line must pair; by id, the lines that can."""
        free = [c for c in lines(cand) if (id(cand), c.postings) not in used]
        pairs = []
        rest = list(statement)
        if not by_amount:
            for line in list(rest):
                ids = self.new_ids(new, line, statement)
                hit = next((c for c in free if c.account == line.account and ids & self.existing_ids(cand, c)), None)
                if hit is not None:
                    pairs.append((line, hit))
                    free.remove(hit)
                    rest.remove(line)
        for line in list(rest):
            hit = next((c for c in free if c.same_amount(line)), None)
            if hit is not None:
                pairs.append((line, hit))
                free.remove(hit)
                rest.remove(line)
        if not pairs or (by_amount and rest):
            return None
        match = Match(cand, pairs)
        for line, c in pairs:
            used.add((id(cand), c.postings))
            mine, theirs = self.new_ids(new, line, statement), self.existing_ids(cand, c)
            for key in self.id_keys:
                a = sorted(v for k, v in mine if k == key)
                b = sorted(v for k, v in theirs if k == key)
                if a and b and not set(a) & set(b):
                    match.conflicts.append(
                        f"{new.date} {line.account} {line.number} {line.currency}: {key} {', '.join(a)} from the "
                        f"source, {', '.join(b)} in the ledger ({cand.date} {cand.payee or cand.narration!r})"
                    )
        return match

    def match(self, entry, account: str | None = None):
        """The existing entry a single new entry duplicates, or None."""
        found = self.match_file([entry], account)[0]
        return found.target if found else None


def fill_metadata(existing, new, pairs, statement, matcher: Matcher):
    """``existing`` with the metadata ``new`` has and it doesn't, added where ``new``'s importer put it: on the
    transaction, or on the posting of the paired line. Values the ledger has are never changed, and keys already on
    the transaction aren't added to a posting, or the other way around.

    The exception is an id on ``new``'s transaction when ``existing`` has more than one line in a real account, such
    as a transfer: it goes on the paired posting, where it isn't ambiguous. Returns ``existing`` itself when there's
    nothing to add.
    """

    def missing(have, give, skip=()):
        return {
            k: v
            for k, v in (give or {}).items()
            if k not in (have or {}) and k not in skip and k not in _LOCATION and not k.startswith("_")
        }

    id_keys = set(matcher.id_keys)
    postings = list(existing.postings)
    meta_add = {}
    ambiguous = len(matcher._real_lines(existing)) != 1
    if not pairs:
        meta_add = missing(existing.meta, new.meta, id_keys)
    for line, theirs in pairs:
        target = theirs.postings[0]
        have_ids = {k for k, _ in matcher.existing_ids(existing, theirs)}
        on_txn = missing(existing.meta, new.meta, have_ids)
        if ambiguous:
            to_posting = {k: v for k, v in on_txn.items() if k in id_keys and len(statement) == 1}
            on_txn = {k: v for k, v in on_txn.items() if k not in id_keys}
        else:
            to_posting = {}
        meta_add.update({k: v for k, v in on_txn.items() if k not in meta_add})
        for i in line.postings:
            to_posting.update(missing(postings[target].meta, new.postings[i].meta, set(existing.meta or {}) | have_ids))
        to_posting = {k: v for k, v in to_posting.items() if k not in (postings[target].meta or {})}
        if to_posting:
            postings[target] = postings[target]._replace(meta={**(postings[target].meta or {}), **to_posting})
    if not meta_add and postings == list(existing.postings):
        return existing
    return existing._replace(meta={**existing.meta, **meta_add}, postings=postings)


# ---------------------------------------------------------------------------------------------------------------------
# Extracting


def _one_line(entry) -> str:
    """A short description of a new entry: date, type or payee and narration, and its stated amounts."""
    match entry:
        case data.Transaction():
            text = " ".join(filter(None, [entry.payee, entry.narration]))
            amounts = ", ".join(
                f"{p.account} {p.units.number} {p.units.currency}"
                + (
                    f" {{{p.cost.number_per if hasattr(p.cost, 'number_per') else p.cost.number} {p.cost.currency}}}"
                    if p.cost
                    else ""
                )
                for p in entry.postings
                if not _missing(p.units)
            )
            return f"{entry.date} {text!r}: {amounts}"
        case data.Balance():
            return f"{entry.date} balance {entry.account} {entry.amount}"
    return f"{entry.date} {type(entry).__name__.lower()} {getattr(entry, 'account', '')}".rstrip()


@dataclass
class FileResult:
    path: str
    importer: str
    account: str
    extracted: int = 0
    new: int = 0
    duplicates: int = 0
    filled: int = 0
    #: The file's new entries.
    entries: list = field(default_factory=list, repr=False)
    #: The file's absolute path, and the importer that identified it, for archiving.
    source: str = field(default="", repr=False)
    importer_obj: object = field(default=None, repr=False)

    def __str__(self):
        line = f"{self.path}: {self.account} ({self.importer}): {self.new} new, {self.duplicates} already in the ledger"
        return line + (f", {self.filled} with metadata added" if self.filled else "")


@dataclass
class ImportResult:
    files: list[FileResult] = field(default_factory=list)
    #: Files no importer identified.
    unidentified: list[str] = field(default_factory=list)
    #: Files left out by ``account``, or for being too large, with the reason.
    skipped: list[tuple[str, str]] = field(default_factory=list)
    #: Files whose importer raised, or whose lines have other ids than the ledger's, with the error. Nothing is
    #: flushed when there are any, unless ``keep_going``.
    failed: list[tuple[str, str]] = field(default_factory=list)
    #: Entries to add to the ledger, as the importers and hooks wrote them.
    new_entries: list = field(default_factory=list)
    #: Existing entries with metadata added, by ``id()`` of the entry they replace.
    replacements: dict[int, object] = field(default_factory=dict)
    #: Directives the ledger already has with a different value, such as a balance with another amount.
    conflicts: list[str] = field(default_factory=list)
    #: ``document`` directives to add for the imported files.
    documents: list[data.Document] = field(default_factory=list)
    #: Files moved to the archive or to the store's document folders (or, in a dry run, that would be), and where to.
    archived: list[tuple[str, str]] = field(default_factory=list)
    #: Files that couldn't be archived, with the reason.
    not_archived: list[tuple[str, str]] = field(default_factory=list)

    def apply_to(self, entries) -> list:
        """``entries`` with the metadata-filled replacements swapped in."""
        if not self.replacements:
            return list(entries)
        return [self.replacements.get(id(e), e) for e in entries]

    def summary(self) -> str:
        out = []
        for f in self.files:
            out.append(str(f))
            out += [f"  + {_one_line(e)}" for e in f.entries]
        out += [f"failed {path}: {err}" for path, err in self.failed]
        out += [f"kept the ledger's {c}" for c in self.conflicts]
        out += [f"archive {path} -> {dest}" for path, dest in self.archived]
        out += [f"not archived {path}: {why}" for path, why in self.not_archived]
        if self.unidentified:
            out.append(f"{len(self.unidentified)} file(s) no importer identified")
        out.append(
            f"{len(self.files)} file(s) imported: {len(self.new_entries)} new entries, "
            f"{len(self.documents)} document(s) recorded, "
            f"{sum(f.duplicates for f in self.files)} already in the ledger, {len(self.replacements)} with metadata "
            f"added; {len(self.skipped)} skipped, {len(self.failed)} failed"
        )
        return "\n".join(out)


def as_importers(importers) -> list:
    """Importers from a list, or from a ``beangulp.Ingest``. Old-style importers are wrapped as beangulp does."""
    if isinstance(importers, beangulp.Ingest):
        return list(importers.importers)
    out = []
    for imp in importers:
        if isinstance(imp, beangulp.Importer):
            out.append(imp)
        elif isinstance(imp, ImporterProtocol):
            out.append(Adapter(imp))
        else:
            raise TypeError(f"expected a beangulp.Importer, not {type(imp)}")
    return out


def source_files(paths) -> list[str]:
    """Every file under ``paths``, once, in a stable order. Which to import is up to each importer's ``identify``."""
    out = []
    for p in paths:
        if not os.path.isdir(p):
            out.append(os.path.abspath(p))
            continue
        for dirpath, dirnames, filenames in os.walk(p):
            dirnames.sort()
            out += [os.path.abspath(os.path.join(dirpath, name)) for name in sorted(filenames)]
    once: dict[object, str] = {}
    for path in out:
        once.setdefault(file_id(path) or path, path)
    return list(once.values())


def _shown(path: str) -> str:
    """``path`` relative to the working directory when it's under it."""
    rel = os.path.relpath(path)
    return path if rel.startswith("..") else rel


def _under(account: str, prefix: str) -> bool:
    return account == prefix or account.startswith(prefix + ":")


def _overrides_deduplicate(importer) -> bool:
    return getattr(type(importer), "deduplicate", None) is not beangulp.Importer.deduplicate


def extract_new(
    importers,
    sources,
    existing,
    hooks=(),
    *,
    config: Config | None = None,
    account: str | None = None,
    year: str | None = None,
    fill: bool = True,
    log=None,
) -> ImportResult:
    """Extract every source file and work out which entries are new. Writes nothing and changes no entry.

    Importers that override ``deduplicate`` use their own; the rest use :class:`Matcher`, which never treats two
    entries of one statement as copies of one ledger entry (beangulp's default comparator can). A file whose lines
    have other ids than the ledger's lines they match fails, like a file whose importer raises. ``hooks`` are beangulp
    hooks, called after deduplication with the duplicates marked, as beangulp calls them, but once per file.
    """
    log = log or (lambda msg: None)
    importers = as_importers(importers)
    result = ImportResult()
    existing = list(existing)
    matcher = Matcher(existing, (config or Config()).import_id_keys, config)

    extracted = []
    for path in source_files(sources):
        if year and not os.path.basename(path).startswith(str(year)):
            continue  # a selection of sources, like naming a folder
        if os.path.getsize(path) > bg_identify.FILE_TOO_LARGE_THRESHOLD:
            result.skipped.append((path, "too large"))
            continue
        try:
            importer = bg_identify.identify(importers, path)
            if importer is None:
                result.unidentified.append(path)
                continue
            acct = importer.account(path)
            if account and not _under(acct, account):
                result.skipped.append((path, f"{acct} isn't under {account}"))
                continue
            log(f"extracting {path}")
            entries = bg_extract.extract_from_file(importer, path, existing)
        except Exception as exc:  # noqa: BLE001 - an importer can raise anything
            result.failed.append((path, f"{type(exc).__name__}: {exc}"))
            continue
        extracted.append((path, entries, acct, importer))

    bg_extract.sort_extracted_entries(extracted)

    # Deduplicate each file against the ledger and the files before it, never against itself.
    pool = list(existing)
    kept = []
    for path, entries, acct, importer in extracted:
        if _overrides_deduplicate(importer):
            importer.deduplicate(entries, pool)
        else:
            matches = matcher.match_file(entries, acct)
            conflicts = [c for m in matches if m for c in m.conflicts]
            if conflicts:
                result.failed.append((path, "ids differ from the ledger's: " + "; ".join(conflicts)))
                continue
            for e, m in zip(entries, matches, strict=True):
                if m is not None:
                    e.meta[DUPLICATE] = m.target
                    e.meta[_MATCH] = m
        fresh = [e for e in entries if not e.meta.get(DUPLICATE)]
        matcher.add(fresh)
        pool.extend(fresh)
        kept.append((path, entries, acct, importer))
    extracted = kept

    # One call per file: smart_importer retrains its model for each file of a call, and predicting with a model fit
    # on another account's data fails, so one call for every file only works for a single account. A file with
    # nothing new skips the hooks, since all they could change is dropped.
    for hook in hooks:
        extracted = [
            item
            for one in extracted
            for item in (hook([one], pool) if any(not e.meta.get(DUPLICATE) for e in one[1]) else [one])
        ]

    for path, entries, acct, importer in extracted:
        name = importer.name if isinstance(importer.name, str) else type(importer).__qualname__
        fr = FileResult(_shown(path), name, acct, extracted=len(entries), source=path, importer_obj=importer)
        for e in entries:
            target = e.meta.get(DUPLICATE)
            if not target:
                fr.new += 1
                fr.entries.append(e._replace(meta={k: v for k, v in e.meta.items() if k not in (DUPLICATE, _MATCH)}))
                result.new_entries.append(fr.entries[-1])
                continue
            fr.duplicates += 1
            if isinstance(e, data.Balance) and isinstance(target, data.Balance) and _differs(e.amount, target.amount):
                conflict = (
                    f"balance of {target.account} on {target.date}: {target.amount}, not {e.amount} from {fr.path}"
                )
                if conflict not in result.conflicts:
                    result.conflicts.append(conflict)
            if fill and isinstance(e, data.Transaction) and isinstance(target, data.Transaction):
                statement = lines(e, acct) or lines(e)
                match = e.meta.get(_MATCH) or matcher._pair(e, statement, target, set(), by_amount=False)
                current = result.replacements.get(id(target), target)
                filled = fill_metadata(current, e, match.pairs if match else [], statement, matcher)
                if filled is not current:
                    result.replacements[id(target)] = filled
                    fr.filled += 1
        result.files.append(fr)

    # Only entries of the ledger itself can be replaced; a match with an earlier file's new entry adds nothing.
    in_ledger = {id(e) for e in existing}
    result.replacements = {k: v for k, v in result.replacements.items() if k in in_ledger}
    return result


def archive_files(result: ImportResult, archive_root: str, *, dry_run: bool = False) -> None:
    """Move each imported file to where beangulp's ``archive`` files it under ``archive_root``, and record the moves
    in ``result.archived``. A file already there stays; one whose place is taken is left where it is and reported."""
    taken = set()
    for f in result.files:
        home = os.path.join(archive_root, f.account.replace(":", os.sep))
        if os.path.dirname(f.source) == os.path.abspath(home) and re.match(
            r"\d\d\d\d-\d\d-\d\d\.", os.path.basename(f.source)
        ):
            continue  # already archived
        try:
            dest = os.path.join(archive_root, bg_archive.filepath(f.importer_obj, f.source))
        except Exception as exc:  # noqa: BLE001 - importer.filename and importer.date can raise anything
            result.not_archived.append((f.path, f"{type(exc).__name__}: {exc}"))
            continue
        if os.path.abspath(dest) == os.path.abspath(f.source):
            continue
        if dest in taken or os.path.exists(dest):
            result.not_archived.append((f.path, f"{_shown(dest)} already exists"))
            continue
        taken.add(dest)
        if not dry_run:
            bg_archive.move(f.source, dest)
        result.archived.append((f.path, _shown(dest)))


def _filed_name_and_date(importer, path: str):
    """What to call an imported file's document, and its date: the last day of the period its name starts with, or
    else what beangulp's ``archive`` uses, except that a date in the name comes before the file's modification time."""
    base = os.path.basename(path)
    name = importer.filename(path) or base
    if "/" in name or os.sep in name:
        raise ValueError("the importer's file name contains a path separator")
    name = with_period_of(name, base)
    period = name_period(name)
    if period is not None:
        return name, period.last
    return name, importer.date(path) or name_date(base) or bg_utils.getmdate(path)


def drop_recorded_documents(result: ImportResult, entries) -> None:
    """Drop the ``document`` directives importers wrote for files their account already has one for. The ledger's
    directive wins, whatever its date, since a person may have changed it."""
    recorded = {(e.account, file_id(e.filename)) for e in entries if isinstance(e, data.Document)}
    dropped = set()
    for f in result.files:
        again = {
            id(e) for e in f.entries if isinstance(e, data.Document) and (e.account, file_id(e.filename)) in recorded
        }
        f.entries = [e for e in f.entries if id(e) not in again]
        f.new -= len(again)
        f.duplicates += len(again)
        dropped |= again
    result.new_entries = [e for e in result.new_entries if id(e) not in dropped]


def record_documents(result: ImportResult, store: Store, entries) -> None:
    """Add a ``document`` directive to ``result`` for each imported file that has none. The flush then files it.

    An importer can write the directive itself, by extracting one that points to the file. A file that can't be
    recorded, or that the account already has a copy of, is left where it is and reported.
    """
    everything = [*entries, *result.new_entries]
    opened = {e.account: e.date for e in everything if isinstance(e, data.Open)}
    existing = [e for e in entries if isinstance(e, data.Document)]
    recorded = {file_id(e.filename) for e in existing}
    copies = {(e.account, sha256(e.filename)): e.filename for e in existing}
    taken: dict[str, str] = {}
    dropped = set()
    for f in result.files:
        if file_id(f.source) in recorded:
            continue
        own = next(
            (e for e in f.entries if isinstance(e, data.Document) and file_id(e.filename) == file_id(f.source)), None
        )
        content = sha256(f.source)
        why = target = None
        try:
            if own is not None:
                doc, name = own, os.path.basename(f.source)
            else:
                name, day = _filed_name_and_date(f.importer_obj, f.source)
                meta = {**data.new_metadata(f.source, 0), NAME_META: name}
                doc = data.Document(meta, day, f.account, f.source, data.EMPTY_SET, data.EMPTY_SET)
        except Exception as exc:  # noqa: BLE001 - importer.filename and importer.date can raise anything
            result.not_archived.append((f.path, f"{type(exc).__name__}: {exc}"))
            continue
        if (doc.account, content) in copies:
            why = f"the ledger already has a copy, {_shown(copies[doc.account, content])}"
        elif doc.account not in opened:
            why = f"the ledger doesn't open {doc.account}"
        elif doc.date < opened[doc.account]:
            why = f"{doc.date} is before {doc.account} was opened"
        elif store.config.manage_documents:
            target = store.abspath(f"{route.key_to_path(doc.account)}/{document_path(doc.date, name)}")
            if (taken.get(target) or sha256(target) or content) != content:
                why = f"{_shown(target)} already exists"
        if why is not None:
            result.not_archived.append((f.path, why))
            if own is not None:
                dropped.add(id(own))
                f.entries = [e for e in f.entries if e is not own]
                f.new -= 1
            continue
        copies[doc.account, content] = target or f.source
        if own is None:
            result.documents.append(doc)
        if target is not None:
            taken[target] = content
            if file_id(target) != file_id(f.source):
                result.archived.append((f.path, _shown(target)))
    result.new_entries = [e for e in result.new_entries if id(e) not in dropped]


def import_files(
    store: Store,
    entries,
    options_map,
    errors,
    importers,
    sources=None,
    hooks=None,
    *,
    account: str | None = None,
    year: str | None = None,
    fill: bool = True,
    keep_going: bool = False,
    archive: bool = False,
    archive_root: str | None = None,
    dry_run: bool = False,
    log=None,
) -> tuple[ImportResult, Plan | None]:
    """Import ``sources`` into the store, and flush.

    ``importers`` is a list of importers or a ``beangulp.Ingest``, whose hooks are used unless ``hooks`` is given.
    With no ``sources``, it reimports the files the ledger's ``document`` directives point to, or, with the
    ``import_documents`` setting off, the archive root. Refuses to start on a ledger that wouldn't flush, and flushes
    nothing when a file fails unless ``keep_going``.

    With the ``import_documents`` setting on, the flush also records each imported file with a ``document`` directive
    and files it (see :func:`record_documents`). With it off, ``archive`` moves each imported file under
    ``archive_root`` (default: the store root) once the flush has succeeded, as beangulp's ``archive`` does.

    Returns the import result and the flush plan, or no plan when there was nothing new.
    """
    if hooks is None:
        hooks = importers.hooks if isinstance(importers, beangulp.Ingest) else ()
    archive_root = archive_root or store.root
    record = store.config.import_documents
    if archive and record and not store.config.manage_documents:
        raise IngestError("archiving would move files that new directives point to; turn on manage_documents instead")
    if not sources and record:
        # The directive says which year a file belongs to, better than its name does.
        documents = [e for e in entries if isinstance(e, data.Document)]
        sources = [e.filename for e in documents if not year or e.date.isoformat().startswith(str(year))]
        year = None
        if not documents and log:
            log("the ledger has no document directives to reimport from; name the files or folders to import")
    elif not sources:
        sources = [archive_root]
    store.check_errors(errors)  # before a long extraction, not after
    with store.lock():
        result = extract_new(
            importers,
            sources,
            entries,
            hooks,
            config=store.config,
            account=account,
            year=year,
            fill=fill,
            log=log,
        )
        if result.failed and not keep_going:
            if log:
                log(result.summary())
            raise IngestError(
                f"{len(result.failed)} file(s) failed to import; nothing was written",
                [f"{p}: {err}" for p, err in result.failed],
            )
        drop_recorded_documents(result, entries)
        if record:
            record_documents(result, store, entries)
        plan = None
        if result.new_entries or result.documents or result.replacements:
            plan = store.flush(
                result.apply_to(entries),
                options_map,
                errors,
                new_entries=[*result.new_entries, *result.documents],
                dry_run=dry_run,
            )
        if archive and not record:
            archive_files(result, archive_root, dry_run=dry_run)
        if log:
            log(result.summary())
        return result, plan


# ---------------------------------------------------------------------------------------------------------------------
# beangulp integration


def load_ingest(spec: str):
    """The object ``spec`` names: ``path/to/script.py:NAME`` or ``package.module:NAME``."""
    target, sep, name = spec.rpartition(":")
    if not sep or not target or not name:
        raise BeancountDbError(f"--ingest must look like script.py:NAME or module:NAME, not {spec!r}")
    if target.endswith(".py") or os.sep in target:
        path = os.path.abspath(target)
        if not os.path.exists(path):
            raise BeancountDbError(f"no such file: {target}")
        mod_name = os.path.splitext(os.path.basename(path))[0]
        mod_spec = importlib.util.spec_from_file_location(mod_name, path)
        module = importlib.util.module_from_spec(mod_spec)
        sys.path.insert(0, os.path.dirname(path))
        try:
            mod_spec.loader.exec_module(module)
        finally:
            sys.path.remove(os.path.dirname(path))
    else:
        module = importlib.import_module(target)
    try:
        return getattr(module, name)
    except AttributeError:
        raise BeancountDbError(f"{target} has no {name}") from None


def run_import(ledger: str, ingest, sources, *, root=None, hooks=None, dry_run=False, **kw) -> int:
    """Load ``ledger``, import ``sources`` into its store, and print what happened. The CLI commands call this."""
    from .cli import _load  # the loader with the copied-cache guard

    store = Store(root or os.path.dirname(os.path.abspath(ledger)))
    # Held from loading the ledger to the last write, including the second flush, so no other command can write in
    # between.
    with store.lock():
        entries, errors, options_map = _load(ledger)
        errors_before = errors
        _, plan = import_files(
            store, entries, options_map, errors, ingest, sources, hooks, dry_run=dry_run, log=print, **kw
        )
        if plan is None:
            print("nothing new to import")
            return 0
        print(plan.summary())
        if dry_run or plan.empty:
            return 0
        # New entries are flushed as the importers wrote them, so the ledger's plugins haven't run on them yet. A
        # second flush of the reloaded ledger persists what the plugins add, so the store ends up canonical.
        entries, errors, options_map = _load(ledger)
        settled = store.flush(entries, options_map, errors)
    if not settled.empty:
        print(f"persisted plugin output in {len(settled.writes)} file(s)")
    added = new_errors(errors_before, errors)
    if added:
        print(f"warning: the ledger has {len(added)} load error(s) it didn't have before the import:")
        for line in added[:50]:
            print(f"  {line}")
    return 0


def new_errors(before, after) -> list[str]:
    """Load errors in ``after`` that ``before`` didn't have, such as balances an import made fail. Flush lets these
    through (``ignorable_errors``), so an import reports them instead."""

    def key(e):
        entry = e.entry
        where = (entry.date, getattr(entry, "account", None)) if entry is not None else None
        return (type(e).__name__, where)

    seen = {key(e) for e in before}
    return [f"{type(e).__name__}: {e.message}" for e in after if key(e) not in seen]


@click.command("import")
@click.argument("src", nargs=-1, type=click.Path(exists=True, resolve_path=True))
@click.option(
    "--ledger",
    "-l",
    envvar="BEANCOUNT_FILE",
    type=click.Path(exists=True),
    help="The ledger's root beancount file (default: $BEANCOUNT_FILE, or the ledger the script names).",
)
@click.option("--root", type=click.Path(file_okay=False), help="Store root (default: the ledger's directory).")
@click.option("--account", "-a", help="Only import files whose importer's account is this one or under it.")
@click.option("--year", "-y", help="Only import files whose name, or document directive's date, starts with this year.")
@click.option("--fill-metadata/--no-fill-metadata", default=True, help="Add new metadata keys to matched entries.")
@click.option("--keep-going", "-k", is_flag=True, help="Flush the files that worked when some fail.")
@click.option(
    "--archive",
    is_flag=True,
    help="Move imported files into the archive, as the archive command does (when import_documents is off).",
)
@click.option(
    "--archive-root",
    type=click.Path(file_okay=False),
    help="With import_documents off, where documents are archived, and what to import by default (default: the "
    "script's archive_root, or the store root).",
)
@click.option("--dry-run", "-n", is_flag=True, help="Print the plan and stop.")
@click.pass_obj
def _import_command(
    ingest, src, ledger, root, account, year, fill_metadata, keep_going, archive, archive_root, dry_run
):
    """Import documents into the ledger's store.

    Walk the SRC files and directories (default: the files the ledger's document directives point to), extract entries
    with the configured importers, leave out the ones the ledger already has, run the hooks, and flush the rest into the
    store.
    """
    ledger = ledger or getattr(ingest, "ledger", None)
    if not ledger:
        raise click.UsageError("no ledger given: pass --ledger, set $BEANCOUNT_FILE, or give StoreIngest a ledger")
    try:
        status = run_import(
            ledger,
            ingest,
            list(src),
            root=root,
            account=account,
            year=year,
            fill=fill_metadata,
            keep_going=keep_going,
            archive=archive,
            archive_root=archive_root or getattr(ingest, "archive_root", None),
            dry_run=dry_run,
        )
    except BeancountDbError as exc:
        raise click.ClickException(str(exc)) from None
    sys.exit(status)


class StoreIngest(beangulp.Ingest):
    """``beangulp.Ingest`` with an ``import`` command that imports straight into a beancount-db store.

    ``ledger`` is the default for ``import --ledger``, and ``archive_root`` for ``import --archive-root``.
    """

    def __init__(self, importers, hooks=None, ledger: str | None = None, archive_root: str | None = None):
        super().__init__(importers, hooks)
        self.ledger = ledger
        self.archive_root = archive_root
        self.cli.add_command(_import_command)
