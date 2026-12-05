"""Plugins: their output is persisted, repeated flushes settle, and a plugin can't change what was booked."""

import textwrap

import pytest

from beancount_db import cli
from beancount_db.store import FlushError

from .conftest import MAIN, inbox

PLUGINS = {
    # Tags every transaction that has a link. It runs first, so it only sees links persisted by an earlier flush.
    "bdb_test_tagger": """
        from beancount.core import data

        __plugins__ = ["tag"]

        def tag(entries, options_map):
            return [
                e._replace(tags=frozenset(e.tags | {"linked"})) if isinstance(e, data.Transaction) and e.links else e
                for e in entries
            ], []
    """,
    # Links every transaction.
    "bdb_test_linker": """
        from beancount.core import data

        __plugins__ = ["link"]

        def link(entries, options_map):
            return [
                e._replace(links=frozenset(e.links | {"auto"})) if isinstance(e, data.Transaction) else e
                for e in entries
            ], []
    """,
    # Flips a metadata value on every load, so it never settles.
    "bdb_test_flipper": """
        from beancount.core import data

        __plugins__ = ["flip"]

        def flip(entries, options_map):
            out = []
            for e in entries:
                if isinstance(e, data.Transaction):
                    e = e._replace(meta={**e.meta, "phase": "off" if e.meta.get("phase") == "on" else "on"})
                out.append(e)
            return out, []
    """,
    # Changes the date of every lot a transaction reduces, after booking.
    "bdb_test_recoster": """
        import datetime

        from beancount.core import data

        __plugins__ = ["recost"]

        def recost(entries, options_map):
            out = []
            for e in entries:
                if isinstance(e, data.Transaction):
                    e = e._replace(postings=[
                        p._replace(cost=p.cost._replace(date=datetime.date(2019, 1, 1)))
                        if p.cost is not None and p.units.number < 0 else p
                        for p in e.postings
                    ])
                out.append(e)
            return out, []
    """,
}

ENTRY = '2026-11-02 * "Grocer"\n  Liabilities:Card   -10.00 USD\n  Expenses:Food\n'


@pytest.fixture
def with_plugins(ledger, tmp_path_factory, monkeypatch):
    """Install the test plugins, and return a function that turns some of them on in the ledger, in order."""
    modules = tmp_path_factory.mktemp("plugins")
    for name, source in PLUGINS.items():
        (modules / f"{name}.py").write_text(textwrap.dedent(source))
    monkeypatch.syspath_prepend(str(modules))

    def use(*names):
        ledger.write("main.beancount", "".join(f'plugin "{n}"\n' for n in names) + MAIN)
        return ledger

    return use


def test_order_dependent_plugins_settle(with_plugins, capsys):
    ledger = with_plugins("bdb_test_tagger", "bdb_test_linker")
    inbox(ledger, ENTRY)
    # The tag only appears once the link has been persisted, so it takes two flushes to settle.
    assert cli.main(["check", ledger.main, "--converge", "5"]) == 1  # the store isn't canonical yet
    out = capsys.readouterr().out
    assert "converged after 2 flush(es)" in out
    ledger.flush()
    ledger.flush()
    assert ledger.flush().empty
    text = ledger.read("Liabilities/Card/2026/2026-11.bdb")
    assert "#linked" in text and "^auto" in text
    assert cli.main(["check", ledger.main, "--converge", "5"]) == 0
    assert "converged after 0 flush(es)" in capsys.readouterr().out


def test_converge_reports_a_cycling_plugin(with_plugins, capsys):
    ledger = with_plugins("bdb_test_flipper")
    inbox(ledger, ENTRY)
    ledger.flush()
    assert cli.main(["check", ledger.main, "--converge", "4"]) == 1
    out = capsys.readouterr().out
    assert "didn't converge within 4 flushes" in out
    assert "Liabilities/Card/2026/2026-11.bdb" in out
    # The check worked on a copy.
    assert "phase:" in ledger.read("Liabilities/Card/2026/2026-11.bdb")


def test_a_plugin_that_changes_booked_lots_fails_the_flush(with_plugins):
    ledger = with_plugins("bdb_test_recoster")
    inbox(
        ledger,
        """\
2020-01-02 * "Buy"
  Assets:Broker:VTI      10 VTI {100.00 USD}
  Assets:Broker   -1000.00 USD

2021-01-02 * "Sell"
  Assets:Broker:VTI     -10 VTI {} @ 150.00 USD
  Assets:Broker    1500.00 USD
  Income:Gains
""",
    )
    before = ledger.read("inbox.bdb")
    with pytest.raises(FlushError, match="verification failed"):
        ledger.flush()
    assert ledger.read("inbox.bdb") == before
