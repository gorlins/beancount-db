"""The example under examples/ stays canonical, loads cleanly, and imports the same way from scratch."""

import os
import re
import shutil
import subprocess
import sys

import pytest
from beancount import loader

from beancount_db import cli

EXAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples")


@pytest.fixture
def example(tmp_path):
    root = tmp_path / "examples"
    shutil.copytree(EXAMPLES, root)
    return root


def _import(root, *args):
    return subprocess.run(
        [sys.executable, str(root / "import.py"), "import", *args], capture_output=True, text=True, check=True
    ).stdout


def _store_text(ledger):
    """Every store file's entries, with the random ids flush assigns taken out.

    Entries are compared as a sorted list: canonical order breaks ties between same-day transactions by their random
    id, so their order differs from one import to the next. ``check`` verifies the order itself.
    """
    out = {}
    for dirpath, _, names in os.walk(ledger):
        for name in names:
            if name.endswith(".bdb"):
                path = os.path.join(dirpath, name)
                with open(path) as f:
                    text = re.sub(r'\n +id: "[^"]+"', "", f.read())
                    out[os.path.relpath(path, ledger)] = sorted(text.split("\n\n"))
    return out


def test_the_example_ledger_is_canonical_and_loads_cleanly(example):
    main = str(example / "ledger" / "main.beancount")
    _, errors, _ = loader.load_file(main)
    assert errors == []
    assert cli.main(["check", main]) == 0


def test_reimporting_the_example_adds_nothing(example):
    assert "nothing new to import" in _import(example)


def test_importing_the_example_from_scratch_gives_the_committed_store(example):
    ledger = example / "ledger"
    committed = _store_text(ledger)
    for rel in committed:
        os.remove(ledger / rel)
    (ledger / "db.bdb").write_text("")
    for dirpath, dirnames, _ in os.walk(ledger, topdown=False):
        for d in dirnames:
            if not os.listdir(os.path.join(dirpath, d)):
                os.rmdir(os.path.join(dirpath, d))
    _import(example)
    assert _store_text(ledger) == committed
    assert cli.main(["check", str(ledger / "main.beancount")]) == 0
    assert loader.load_file(str(ledger / "main.beancount"))[1] == []
