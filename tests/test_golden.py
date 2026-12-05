"""The golden test: a realistic synthetic ledger goes through every command, and its meaning never changes."""

import os
from collections import defaultdict

from beancount import loader
from beancount.core import data, inventory

from beancount_db import cli
from beancount_db.sign import signature
from beancount_db.store import Store

from .golden import generate


def _write(root, files):
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)


def _load(main):
    entries, errors, options_map = loader.load_file(main)
    assert not errors, [e.message for e in errors]
    return entries, options_map


def _without_ids(entries):
    """The entries with their assigned ``id`` removed, which is the one change the first flush makes on purpose."""
    return [
        e._replace(meta={k: v for k, v in e.meta.items() if k != "id"}) if isinstance(e, data.Transaction) else e
        for e in entries
    ]


def _holdings(entries):
    out = defaultdict(inventory.Inventory)
    for e in entries:
        if isinstance(e, data.Transaction):
            for p in e.postings:
                out[p.account].add_position(p)
    return {account: inv for account, inv in out.items() if not inv.is_empty()}


def test_golden_ledger(tmp_path, capsys):
    root = str(tmp_path)
    _write(root, generate())
    main = os.path.join(root, "main.beancount")
    original, options_map = _load(main)
    txns = sum(isinstance(e, data.Transaction) for e in original)
    assert txns > 500

    # The first flush moves everything into partitions and assigns ids, and changes nothing else.
    plan = Store(root).flush(original, options_map)
    assert not plan.dropped
    assert not any(name.startswith("import") for name in os.listdir(root))
    flushed, options_map = _load(main)
    assert sum(isinstance(e, data.Transaction) for e in flushed) == txns
    assert signature(_without_ids(flushed)) == signature(_without_ids(original))
    assert _holdings(flushed) == _holdings(original)
    assert all("trip" in e.tags for e in flushed if isinstance(e, data.Transaction) and e.payee == "Hotel")
    # The broker's cash sub-account counts as the broker, so purchases, sales, and dividends share its folder.
    assert not os.path.exists(os.path.join(root, "Assets", "Broker", "Cash"))
    trades = [
        os.path.relpath(e.meta["filename"], root)
        for e in flushed
        if isinstance(e, data.Transaction) and e.narration in ("Buy VTI", "Sell VTI", "Dividend")
    ]
    assert trades and all(f.startswith(os.path.join("Assets", "Broker", "2")) for f in trades)

    # Now the store is canonical, settled, and a fixed point.
    assert Store(root).flush(flushed, options_map).empty
    assert cli.main(["check", main, "--converge", "3"]) == 0
    capsys.readouterr()

    # Compaction and split only move entries.
    signed = signature(flushed)
    files = len([f for _, _, names in os.walk(root) for f in names])
    assert cli.main(["compact", main, "--as-of", "2026-11-22"]) == 0
    assert "signature unchanged" in capsys.readouterr().out
    compacted = len([f for _, _, names in os.walk(root) for f in names])
    assert compacted < files
    assert signature(_load(main)[0]) == signed
    with open(os.path.join(root, "beancount-db.toml"), "w") as f:
        f.write("split_limit = 20\n")  # small enough that some compacted partitions split again
    assert cli.main(["split", main]) == 0
    out = capsys.readouterr().out
    assert "→" in out and "signature unchanged" in out
    assert cli.main(["check", main]) == 0
