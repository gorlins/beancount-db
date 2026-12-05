"""Verify catches bad renders, and a crash at any point of apply leaves the old store or the new one."""

import os

import pytest

from beancount_db import atomic
from beancount_db import store as store_mod
from beancount_db.store import FlushError

from .conftest import ACCOUNTS, MAIN, Ledger, inbox

GROCERY = """\
2026-11-02 * "Grocer" "Weekly shop"
  id: "g1"
  Expenses:Food                  84.12 USD
  Liabilities:Card
"""

PART = "Liabilities/Card/2026/2026-11.bdb"


@pytest.mark.parametrize(
    "corrupt, message",
    [
        (lambda t: t.replace("-84.12 USD", "-84.13 USD"), "postings differ"),
        (lambda t: t.replace('"Weekly shop"', '"Weekly shopping"'), "payee or narration differs"),
        (lambda t: t.replace('  id: "g1"\n', '  id: "g1"\n  extra: "x"\n'), "metadata differs"),
        (lambda t: t[: t.index("2026-11-02")], "missing from the rendered store"),
        (lambda t: t + '\n2026-11-03 * "Ghost"\n  Expenses:Food  1.00 USD\n  Liabilities:Card\n', "not in the input"),
        (lambda t: t.replace("Expenses:Food", "Expenses:Food\n  !!!"), "doesn't parse"),
        (lambda t: t.replace("Liabilities:Card ", "Liabilities:Card    "), "rendering isn't stable"),
        (lambda t: t.replace("  Expenses:Food\n", "  Expenses:Food  80.00 USD\n"), "postings differ"),
        (lambda t: t.replace("  Expenses:Food\n", "  Expenses:Food\n  Assets:Broker:VTI  -1 VTI {}\n"), "doesn't book"),
    ],
)
def test_verify_catches_a_corrupted_render(ledger, corrupt, message):
    inbox(ledger, GROCERY)
    entries, errors, options_map = ledger.load()
    store = ledger.store()
    plan = store.plan(entries, options_map, errors)
    store.verify(plan, options_map)  # the honest render passes
    plan.rendered[PART] = corrupt(plan.rendered[PART])
    with pytest.raises(FlushError, match=message):
        store.verify(plan, options_map)


# ---------------------------------------------------------------------------------------------------------------------
# Crashes


class Crash(BaseException):
    """Stands in for the process dying: nothing catches it."""


def _snapshot(*dirs):
    """Every file under the given folders, with its contents, and every folder (so empty ones show up)."""
    out = {}
    for i, base in enumerate(dirs):
        for dirpath, _, names in os.walk(base):
            rel = os.path.relpath(dirpath, base)
            out[(i, rel, "/")] = None
            for n in names:
                with open(os.path.join(dirpath, n), "rb") as f:
                    out[(i, rel, n)] = f.read()
    return out


def _files(snapshot):
    return {k: v for k, v in snapshot.items() if k[2] != "/"}


def _setup(root):
    """A flushed store, then an inbox with a new entry, a misplaced one, and a document from outside the store."""
    led = Ledger(root / "ledger")
    led.write("main.beancount", MAIN)
    led.write("accounts.beancount", ACCOUNTS)
    led.write("beancount-db.toml", 'virtual_accounts = ["Assets:Z"]\n')
    inbox(led, GROCERY + '\n2026-10-05 * "Old"\n  id: "o1"\n  Expenses:Food  1.00 USD\n  Assets:Savings\n')
    led.flush()
    # Move the October entry somewhere wrong by hand, so the flush moves it back and empties a folder.
    wrong = "Assets/Savings/2026/2026-10.bdb"
    misplaced = led.read(wrong)
    os.remove(os.path.join(led.root, wrong))
    os.rmdir(os.path.join(led.root, "Assets/Savings/2026"))
    led.write("Assets/Checking/2025/2025-01.bdb", misplaced)
    index = led.read("db.bdb").replace("Assets/Savings/2026/2026-10.bdb", "Assets/Checking/2025/2025-01.bdb")
    downloads = root / "downloads"
    downloads.mkdir()
    (downloads / "statement.pdf").write_bytes(b"%PDF statement")
    inbox(
        led,
        '2026-11-20 * "Cafe"\n  id: "c1"\n  Expenses:Food  4.50 USD\n  Liabilities:Card\n\n'
        f'2026-11-30 document Assets:Checking "{downloads / "statement.pdf"}"\n',
    )
    led.write("db.bdb", index + 'include "inbox.bdb"\n')
    return led, downloads


#: The functions apply and recovery change the disk with; a crash is injected before one of them runs.
_DISK_OPS = [(os, "replace"), (os, "unlink"), (os, "fsync"), (os, "rmdir"), (atomic.shutil, "copyfile")]


def _apply_crashing_at(store, plan, monkeypatch, at):
    """Apply the plan, crashing just before disk operation number ``at``. Returns the number of operations run."""
    count = 0
    for module, name in _DISK_OPS:
        real = getattr(module, name)

        def op(*args, _real=real, **kw):
            nonlocal count
            count += 1
            if count == at:
                raise Crash
            return _real(*args, **kw)

        monkeypatch.setattr(module, name, op)
    try:
        store.apply(plan)
    finally:
        monkeypatch.undo()
    return count


def test_a_crash_at_every_apply_step_leaves_the_old_store_or_the_new_one(tmp_path, monkeypatch):
    led, downloads = _setup(tmp_path / "reference")
    before = _snapshot(led.root, str(downloads))
    entries, errors, options_map = led.load()
    store = led.store()
    plan = store.plan(entries, options_map, errors)
    assert plan.writes and plan.removes and plan.moves and plan.empty_dirs  # every kind of step is exercised
    steps = _apply_crashing_at(store, plan, monkeypatch, at=0)
    after = _snapshot(led.root, str(downloads))
    assert after != before and led.flush().empty

    outcomes = set()
    for at in range(1, steps + 1):
        led, downloads = _setup(tmp_path / f"crash-{at}")
        entries, errors, options_map = led.load()
        store = led.store()
        plan = store.plan(entries, options_map, errors)
        before = _snapshot(led.root, str(downloads))  # the inbox names this copy's downloads folder
        with pytest.raises(Crash):
            _apply_crashing_at(store, plan, monkeypatch, at)
        store.recover()
        # The files are the old store's or the new one's. Folders apply created for files it never wrote may
        # remain until the next flush removes them.
        state = _files(_snapshot(led.root, str(downloads)))
        assert state in (_files(before), _files(after)), f"crash before disk operation {at} left a half-written store"
        outcomes.add("old" if state == _files(before) else "new")
        # Either way, flushing again reaches the same store, folders included.
        led.flush()
        assert _snapshot(led.root, str(downloads)) == after, at
    assert outcomes == {"old", "new"}


def test_a_second_command_on_a_locked_store_is_refused(ledger, capsys):
    from filelock import FileLock

    from beancount_db import cli
    from beancount_db.errors import StoreLocked

    inbox(ledger, GROCERY)
    with FileLock(os.path.join(ledger.root, store_mod.LOCK)):  # as another process would hold it
        with pytest.raises(StoreLocked, match="another beancount-db command"):
            ledger.flush()
        assert cli.main(["flush", ledger.main]) == 2
        assert "another beancount-db command" in capsys.readouterr().err
    assert ledger.exists("inbox.bdb")
    assert ledger.exists(store_mod.LOCK)  # the other holder's lock is left alone
    ledger.flush()
    assert not ledger.exists("inbox.bdb")


def test_the_lock_file_is_removed_after_every_command(ledger):
    from filelock import FileLock

    from beancount_db import cli

    inbox(ledger, GROCERY)
    assert cli.main(["flush", ledger.main]) == 0
    assert not ledger.exists(store_mod.LOCK)
    ledger.write("inbox.bdb", "2026-11-01 * broken")  # a parse error: the flush refuses
    ledger.write("db.bdb", ledger.read("db.bdb") + 'include "inbox.bdb"\n')
    with pytest.raises(FlushError):
        ledger.flush()
    assert not ledger.exists(store_mod.LOCK)

    # A process that was waiting on the removed file locks a new one, so it still excludes the next command.
    store = ledger.store()
    with store.lock():
        with store.lock():  # re-entrant: the file stays until the outermost hold ends
            pass
        assert ledger.exists(store_mod.LOCK)
        waiting = FileLock(os.path.join(ledger.root, store_mod.LOCK), timeout=0)
    with waiting:
        assert ledger.exists(store_mod.LOCK)
        with pytest.raises(store_mod.StoreLocked), store.lock():
            pass


def test_a_copy_with_the_originals_loader_cache_is_caught(ledger, tmp_path_factory):
    import pickle
    import shutil

    from beancount import loader

    from beancount_db import cli

    inbox(ledger, GROCERY)
    ledger.flush()
    # Write the loader cache beancount would write for a slow ledger, and copy the ledger with it.
    cache = loader.get_cache_filename(loader.PICKLE_CACHE_FILENAME, ledger.main)
    entries, errors, options_map = ledger.load()
    options_map["input_hash"] = loader.compute_input_hash(options_map["include"])
    with open(cache, "wb") as f:
        pickle.dump((entries, errors, options_map), f)
    copy = Ledger(tmp_path_factory.mktemp("copy") / "ledger")
    shutil.copytree(ledger.root, copy.root)
    copy.write("inbox.bdb", '2026-11-20 * "Cafe"\n  id: "c1"\n  Expenses:Food  4.50 USD\n  Liabilities:Card\n')
    copy.write("db.bdb", copy.read("db.bdb") + 'include "inbox.bdb"\n')
    original = {f: ledger.read(f) for f in ledger.files() if not f.endswith(".picklecache")}

    # Loading the copy returns the original's ledger, which the store refuses.
    entries, errors, options_map = loader.load_file(copy.main)
    assert options_map["filename"] == ledger.main
    with pytest.raises(FlushError, match="doesn't include this store's index"):
        copy.store().flush(entries, options_map, errors)

    # The CLI notices, drops the copied cache, and flushes the copy itself.
    assert cli.main(["flush", copy.main]) == 0
    assert "Cafe" in copy.read(PART)
    assert {f: ledger.read(f) for f in ledger.files() if not f.endswith(".picklecache")} == original
