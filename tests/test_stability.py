"""An entry's rendering depends only on the entry, and lot reductions keep their shape."""

from .conftest import inbox

GROCERY = """\
2026-11-02 * "Grocer" "Weekly shop"
  id: "g1"
  Liabilities:Card   -84.12 USD
  Expenses:Food
"""

PART = "Liabilities/Card/2026/2026-11.bdb"


def _block(text, first_line):
    """The entry starting with ``first_line``, up to the next blank line."""
    start = text.index(first_line)
    end = text.find("\n\n", start)
    return text[start:] if end < 0 else text[start : end + 1]


def test_an_entry_renders_the_same_whatever_else_is_in_its_file(ledger):
    inbox(ledger, GROCERY)
    ledger.flush()
    alone = _block(ledger.read(PART), '2026-11-02 * "Grocer"')
    # Neighbours with a much longer account name, much larger amounts, a flag, tags, and other commodities.
    long_account = "Expenses:Food:Restaurants:Fine-Dining:Special-Occasions"
    ledger.write("accounts.beancount", ledger.read("accounts.beancount") + f"2000-01-01 open {long_account}\n")
    ledger.write(
        "inbox.bdb",
        """\
2026-11-01 ! "Restaurant" #dinner
  id: "r1"
  Liabilities:Card                                   -123456789.5 USD
  ! Expenses:Food:Restaurants:Fine-Dining:Special-Occasions

2026-11-03 * "Grocer" "Another shop"
  id: "g2"
  Liabilities:Card   -1 USD
  Expenses:Food
""",
    )
    ledger.write("db.bdb", ledger.read("db.bdb") + 'include "inbox.bdb"\n')
    ledger.flush()
    text = ledger.read(PART)
    assert text.count("\n2026-11-") == 3
    assert _block(text, '2026-11-02 * "Grocer"') == alone


SALES = """\
2020-01-02 * "Buy"
  Assets:Broker:VTI      10 VTI {100.00 USD}
  Assets:Broker   -1000.00 USD

2020-02-02 * "Buy"
  Assets:Broker:VTI      10 VTI {120.00 USD}
  Assets:Broker   -1200.00 USD

2021-01-02 * "Sell two named lots"
  Assets:Broker:VTI      -5 VTI {100.00 USD} @ 150.00 USD
  Assets:Broker:VTI      -5 VTI {120.00 USD} @ 150.00 USD
  Assets:Broker    1500.00 USD
  Income:Gains

2021-01-03 * "Sell twice unspecified"
  Assets:Broker:VTI      -2 VTI {} @ 150.00 USD
  Assets:Broker:VTI      -3 VTI {} @ 150.00 USD
  Assets:Broker     750.00 USD
  Income:Gains
"""


def test_two_reductions_of_one_commodity_stay_separate(ledger):
    inbox(ledger, SALES)
    ledger.flush()
    text = ledger.read("Assets/Broker/2021/2021-01.bdb")
    named = _block(text, '2021-01-02 * "Sell two named lots"')
    assert "-5 VTI {100.00 USD} @@ 750.00 USD" in named
    assert "-5 VTI {120.00 USD} @@ 750.00 USD" in named
    # Every lot is named, but the gains are still elided, and the cash is written out.
    assert named.rstrip().endswith("\n  Income:Gains") and "1500.00 USD" in named
    unspecified = _block(text, '2021-01-03 * "Sell twice unspecified"')
    assert "-2 VTI {} @@ 300.00 USD" in unspecified
    assert "-3 VTI {} @@ 450.00 USD" in unspecified
    assert "-5 VTI" not in unspecified
    assert ledger.flush().empty


def test_entries_of_one_day_sort_by_their_date_metadata(ledger):
    def charge(name, meta):
        return f'2026-11-10 * "{name}"\n  id: "{name}"\n{meta}  Liabilities:Card   -1.00 USD\n  Expenses:Food\n\n'

    inbox(
        ledger,
        charge("a-late", "  date: 2026-11-09\n")
        + charge("b-none", "")
        + charge("c-early", "  date: 2026-11-07\n")
        + charge("d-early-pm", '  date: 2026-11-07\n  datetime: "2026-11-07T15:00:00"\n')
        + charge("e-early-am", '  date: 2026-11-07\n  datetime: "2026-11-07T09:00:00"\n'),
    )
    ledger.flush()
    text = ledger.read(PART)
    order = [line.split('"')[1] for line in text.splitlines() if line.startswith("2026-11-10")]
    # By the date metadata, then the time of day; no date metadata counts as the entry's own date.
    assert order == ["c-early", "e-early-am", "d-early-pm", "a-late", "b-none"]
    assert ledger.flush().empty


def test_ties_are_broken_by_id(ledger):
    # A transfer has no single main account, but it's stored with checking, next to checking's own transactions. The
    # id decides their order, not whether they have a main account.
    inbox(
        ledger,
        '2026-11-10 * "Groceries"\n  id: "a1"\n  Assets:Checking   -5.00 USD\n  Expenses:Food\n\n'
        '2026-11-10 * "To savings"\n  id: "b2"\n  Assets:Checking   -9.00 USD\n  Assets:Savings     9.00 USD\n\n'
        '2026-11-10 * "Lunch"\n  id: "c3"\n  Assets:Checking   -7.00 USD\n  Expenses:Food\n',
    )
    ledger.flush()
    text = ledger.read("Assets/Checking/2026/2026-11.bdb")
    assert [line.split('"')[1] for line in text.splitlines() if line.startswith("  id:")] == ["a1", "b2", "c3"]
