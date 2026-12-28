"""Keep a beancount ledger's store files canonical.

``bean-db flush | import | compact | split | check | sign | config``.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from datetime import date

from beancount import loader

from .config import CONFIG_NAME, Config
from .errors import BeancountDbError, FlushError
from .partition import apply_changes, plan_compaction, plan_split
from .sign import diff as sign_diff
from .sign import signature
from .store import LOCK, Store


def _store(args) -> Store:
    root = args.root or os.path.dirname(os.path.abspath(args.ledger))
    return Store(root)


def _load(ledger: str):
    """Load the ledger. A loader cache copied from another ledger is removed, and the ledger loaded again.

    beancount keeps its cache next to the root file and checks it against the files the cache itself lists, so a
    copied ledger can load the original's entries from a copied cache.
    """
    entries, errors, options_map = loader.load_file(ledger)
    if _loaded_from(options_map) != os.path.realpath(ledger):
        pattern = os.getenv("BEANCOUNT_LOAD_CACHE_FILENAME") or loader.PICKLE_CACHE_FILENAME
        cache = loader.get_cache_filename(pattern, os.path.abspath(ledger))
        if os.path.exists(cache):
            os.remove(cache)
        entries, errors, options_map = loader.load_file(ledger)
        if _loaded_from(options_map) != os.path.realpath(ledger):
            raise BeancountDbError(f"loading {ledger} returned another ledger ({options_map.get('filename')})")
    return entries, errors, options_map


def _loaded_from(options_map) -> str:
    return os.path.realpath(options_map.get("filename") or "")


def _report_signature(args, before_entries, must_match: bool) -> int:
    """With ``--sign``, reload the ledger and compare its signature with the one from before the command."""
    if not getattr(args, "sign", False) or args.dry_run:
        return 0
    after_entries, _, _ = _load(args.ledger)
    before, after = signature(before_entries), signature(after_entries)
    if before == after:
        print(f"signature unchanged: {after}")
        return 0
    gone, new = sign_diff(before_entries, after_entries)
    print(
        f"signature changed: {before} → {after} ({len(gone)} entries changed or removed, {len(new)} changed or added)"
    )
    for e in (gone + new)[:20]:
        filename = (e.meta or {}).get("filename", "?")
        if os.path.isabs(filename):
            filename = os.path.relpath(filename, os.path.dirname(os.path.abspath(args.ledger)))
        where = f"{filename}:{(e.meta or {}).get('lineno', '?')}"
        print(f"  {'-' if any(e is g for g in gone) else '+'} {e.date} {type(e).__name__} {where}")
    return 1 if must_match else 0


def cmd_flush(args) -> int:
    store = _store(args)
    with store.lock():  # held from loading the ledger to signing it again
        entries, errors, options_map = _load(args.ledger)
        plan = store.flush(entries, options_map, errors, dry_run=args.dry_run)
        print(plan.summary())
        return _report_signature(args, entries, must_match=False)


def cmd_import(args) -> int:
    try:
        from . import ingest
    except ModuleNotFoundError as exc:
        raise BeancountDbError(f"import needs beangulp ({exc}); install beancount-db[import]") from None
    target = ingest.load_ingest(args.ingest)
    return ingest.run_import(
        args.ledger,
        target,
        args.source,
        root=args.root,
        account=args.account,
        year=args.year,
        fill=args.fill_metadata,
        keep_going=args.keep_going,
        archive=args.archive,
        archive_root=args.archive_root or getattr(target, "archive_root", None),
        dry_run=args.dry_run,
    )


def _relayout(args, planner) -> int:
    store = _store(args)
    with store.lock():  # held from the first plan to the last write
        return _relayout_locked(args, store, planner)


def _relayout_locked(args, store, planner) -> int:
    if args.sign is None:
        args.sign = True  # compact and split promise to change only the layout, so they check it unless told not to
    entries, errors, options_map = _load(args.ledger)
    if not args.dry_run:
        store.recover()
    current = store.plan(entries, options_map, errors)
    if not current.empty:
        raise FlushError(
            f"the store isn't canonical yet, so {args.command} would change more than the layout; run flush first"
        )
    changes = planner(store, current)
    if not changes:
        print("nothing to change")
        return 0
    for change in changes:
        print(change)
    layout = apply_changes(current.layout, changes)
    plan = store.flush(entries, options_map, errors, dry_run=args.dry_run, layout=layout)
    print(plan.summary())
    return _report_signature(args, entries, must_match=True)


def cmd_compact(args) -> int:
    today = args.as_of or date.today()
    return _relayout(args, lambda store, plan: plan_compaction(plan.counts, today, store.config))


def cmd_split(args) -> int:
    return _relayout(args, lambda store, plan: plan_split(plan.counts, store.config))


def cmd_config(args) -> int:
    """Print (or write) a complete beancount-db.toml for a profile, keeping the settings that describe this ledger."""
    root = args.root or (os.path.dirname(os.path.abspath(args.ledger)) if args.ledger else os.getcwd())
    path = os.path.join(root, CONFIG_NAME)
    current = Config.load(path)
    if args.least_disruptive:
        config, title = Config.least_disruptive(current), "least disruptive (every opinion off)"
    else:
        config, title = Config.standard(current), "standard (every opinion on)"
    text = config.to_toml(title)
    if not args.write:
        print(text, end="")
        return 0
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)
    print(f"wrote {path}")
    return 0


def cmd_sign(args) -> int:
    """Print the ledger's signature, or compare it with an expected one."""
    entries, errors, _ = _load(args.ledger)
    sig = signature(entries)
    if args.expect:
        if sig != args.expect:
            print(f"signature changed: expected {args.expect}, got {sig}", file=sys.stderr)
            return 1
        print(f"signature matches ({len(entries)} entries)")
        return 0
    print(sig)
    return 0


def cmd_check(args) -> int:
    store = _store(args)
    entries, errors, options_map = _load(args.ledger)
    plan = store.flush(entries, options_map, errors, dry_run=True)
    status = 0
    if plan.empty:
        for line in plan.warnings():
            print(line)
        print("the store is canonical")
    else:
        print(plan.summary())
        print("the store isn't in canonical form")
        status = 1
    if args.converge:
        # Plugin output that isn't persisted yet makes the store non-canonical, so convergence is checked either way.
        status = max(status, _converge(args))
    return status


def _converge(args) -> int:
    """Flush a scratch copy of the ledger up to N times, and report whether it stops changing."""
    src_dir = os.path.dirname(os.path.abspath(args.ledger))
    root = os.path.abspath(args.root or src_dir)
    with tempfile.TemporaryDirectory() as tmp:
        dst_dir = os.path.join(tmp, "ledger")

        def copy(src, dst):
            if src.endswith(".picklecache"):
                return  # the loader's cache would point back at the original files
            if src.endswith((".bdb", ".beancount", ".toml")):
                shutil.copy2(src, dst)
            else:
                os.symlink(os.path.abspath(src), dst)

        shutil.copytree(src_dir, dst_dir, copy_function=copy, ignore=shutil.ignore_patterns(".git", LOCK))
        ledger = os.path.join(dst_dir, os.path.relpath(os.path.abspath(args.ledger), src_dir))
        store = Store(os.path.join(dst_dir, os.path.relpath(root, src_dir)))
        for i in range(1, args.converge + 1):
            entries, errors, options_map = _load(ledger)
            plan = store.flush(entries, options_map, errors)
            if plan.empty:
                print(f"converged after {i - 1} flush(es)")
                return 0
            print(f"flush {i} changed {len(plan.writes)} file(s)")
        print(f"didn't converge within {args.converge} flushes; last changes:")
        print(plan.summary())
        return 1


#: Environment variable that fava and other beancount tools read the ledger's path from.
LEDGER_ENV = "BEANCOUNT_FILE"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="bean-db", description=__doc__)

    # Arguments every command takes.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "ledger",
        nargs="?",
        default=os.environ.get(LEDGER_ENV),
        help=f"the ledger's root beancount file (default: ${LEDGER_ENV})",
    )
    common.add_argument("--root", help="store root (default: the ledger's directory)")
    dry_run = argparse.ArgumentParser(add_help=False)
    dry_run.add_argument("--dry-run", "-n", action="store_true", help="print the plan and stop")
    dry_run.add_argument(
        "--sign",
        action=argparse.BooleanOptionalAction,
        help="sign the ledger, as loaded with plugins, before and after, and report whether its meaning changed "
        "(default: on for compact and split, which fail if it did; off for flush)",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    flush = sub.add_parser(
        "flush",
        parents=[common, dry_run],
        help="render the ledger canonically, verify it, and write the files that differ",
    )
    flush.set_defaults(func=cmd_flush)

    imp = sub.add_parser(
        "import",
        parents=[common],
        help="import documents with beangulp importers, leave out what the ledger has, and flush the rest",
        description="Extract entries from source documents with beangulp importers, leave out the ones the ledger "
        "already has, run the importers' hooks, and flush the rest into the store. See docs/importing.md.",
    )
    imp.add_argument(
        "--ingest",
        required=True,
        metavar="SCRIPT.py:NAME",
        help="the importers: a beangulp.Ingest or a list of importers, named as script.py:NAME or module:NAME",
    )
    imp.add_argument(
        "--source",
        nargs="+",
        action="extend",
        metavar="PATH",
        help="files and folders to import (default: the files the ledger's document directives point to)",
    )
    imp.add_argument("--account", "-a", help="only files whose importer's account is this one or under it")
    imp.add_argument("--year", "-y", help="only files whose name, or document directive's date, starts with this year")
    imp.add_argument(
        "--fill-metadata",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="add metadata keys only the import has to the ledger's matching entries (default: on)",
    )
    imp.add_argument("--keep-going", "-k", action="store_true", help="flush the files that worked when some fail")
    imp.add_argument(
        "--archive",
        action="store_true",
        help="move imported files into the archive, as beangulp's archive does (when import_documents is off)",
    )
    imp.add_argument(
        "--archive-root",
        metavar="DIR",
        help="with import_documents off, where documents are archived, and what to import by default (default: the "
        "ingest's archive_root, or the store root)",
    )
    imp.add_argument("--dry-run", "-n", action="store_true", help="print the plan and stop")
    imp.set_defaults(func=cmd_import)

    compact = sub.add_parser("compact", parents=[common, dry_run], help="merge small, old partitions")
    compact.add_argument(
        "--as-of",
        metavar="YYYY-MM-DD",
        type=date.fromisoformat,
        default=None,
        help="decide which years are past as of this date instead of today",
    )
    compact.set_defaults(func=cmd_compact)

    split = sub.add_parser("split", parents=[common, dry_run], help="split oversized partitions")
    split.set_defaults(func=cmd_split)

    config = sub.add_parser(
        "config",
        parents=[common],
        help="print a complete beancount-db.toml: the standard profile, or the least disruptive one",
        description="Print a complete beancount-db.toml with every setting documented. Settings that describe the "
        "ledger (clearing accounts, provenance keys, precision, and so on) are kept from the existing file.",
    )
    profile = config.add_mutually_exclusive_group()
    profile.add_argument("--standard", action="store_true", help="every opinion on (the default)")
    profile.add_argument("--least-disruptive", action="store_true", help="every opinion off")
    config.add_argument("--write", action="store_true", help=f"replace {CONFIG_NAME} instead of printing")
    config.set_defaults(func=cmd_config)

    sign = sub.add_parser(
        "sign",
        parents=[common],
        help="print a hash of everything the loaded ledger means, ignoring where and how entries are written",
    )
    sign.add_argument("--expect", metavar="HEX", help="fail unless the signature is this one")
    sign.set_defaults(func=cmd_sign)

    check = sub.add_parser("check", parents=[common], help="fail if any file isn't canonical")
    check.add_argument("--converge", type=int, metavar="N", help="also check that N flushes with plugins settle")
    check.set_defaults(func=cmd_check)

    args = parser.parse_args(argv)
    if not args.ledger and args.command != "config":
        parser.error(f"no ledger given, and ${LEDGER_ENV} isn't set")
    try:
        return args.func(args)
    except BeancountDbError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
