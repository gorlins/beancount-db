import os
from datetime import date

import pytest
from beancount.core import data
from beancount.parser import parser

from beancount_db import cli
from beancount_db import store as store_mod
from beancount_db.partition import Period, apply_changes, plan_compaction
from beancount_db.store import FlushError

from .conftest import inbox

GROCERY = """\
2026-11-02 txn  "Grocer"   "Weekly   shop" #vacation ^receipt-4411
  id: "g1"
  zeta: "last"
  Expenses:Food                  84.12 USD
  Liabilities:Card
"""


def test_canonical_rendering(ledger):
    inbox(ledger, GROCERY)
    ledger.flush()
    text = ledger.read("Liabilities/Card/2026/2026-11.bdb")
    assert text == (
        ";; -*- mode: beancount -*-\n"
        "; beancount database file\n"
        "\n"
        '2026-11-02 * "Grocer" "Weekly shop"\n'
        "  #vacation\n"
        "  ^receipt-4411\n"
        '  id: "g1"\n'
        '  zeta: "last"\n'
        "  Liabilities:Card                                                  -84.12 USD\n"
        "  Expenses:Food\n"
    )
    line = text.splitlines()[-2]
    assert line.index("USD") == 75  # the currency starts at column 76


def test_currencies_align_whatever_the_number(ledger):
    inbox(
        ledger,
        """\
2026-10-01 * "Buy"
  Assets:Broker:VTI      12.5 VTI {100.00 USD}
  Assets:Broker
""",
    )
    ledger.flush()
    lines = ledger.read("Assets/Broker/2026/2026-10.bdb").splitlines()
    vti = next(line for line in lines if "VTI {" in line)
    cash = next(line for line in lines if line.endswith(" USD") and "Assets:Broker " in line)
    assert vti.index(" VTI") + 1 == cash.index(" USD") + 1 == 75


def test_flush_is_idempotent_and_removes_inbox(ledger):
    inbox(
        ledger,
        GROCERY
        + """
2026-10-01 * "Employer" "Pay"
  Income:Salary   -1000 USD
  Assets:Checking

2026-10-01 balance Assets:Checking  5 USD
""",
    )
    before = len(ledger.load()[0])
    ledger.flush()
    assert not ledger.exists("inbox.bdb")
    assert ledger.exists("Assets/Checking/2026/2026-10.bdb")
    assert ledger.exists("Assets/Checking/account.bdb")
    entries, errors, _ = ledger.load()
    assert len(entries) == before
    assert [type(e).__name__ for e in errors] == ["BalanceError"]
    assert ledger.flush().empty


def test_written_amount_and_salary_routing(ledger):
    inbox(
        ledger,
        """\
2026-10-01 * "Employer" "Pay into retirement"
  Income:Salary   -1000 USD
  Assets:Retirement

2026-10-02 * "Coffee"
  Assets:Checking   -4.50 USD
  Expenses:Food

2026-10-03 * "Coffee"
  Assets:Checking   -3.75 USD
  Expenses:Food
""",
    )
    ledger.write("accounts.beancount", ledger.read("accounts.beancount") + "2000-01-01 open Assets:Retirement\n")
    ledger.flush()
    text = ledger.read("Assets/Retirement/2026/2026-10.bdb")
    # Padded to 2 decimals, the most common precision for USD in the ledger.
    assert "  Assets:Retirement" in text and "1000.00 USD" in text
    assert text.rstrip().endswith("Income:Salary")  # the category is elided


def test_a_transfer_between_assets_is_stored_with_the_account_it_came_from(ledger):
    inbox(
        ledger,
        """\
2026-10-03 * "Move money"
  Assets:Savings     100 USD
  Assets:Checking   -100 USD

2026-10-04 * "Within the broker"
  Assets:Broker:VTI:Cash   -50 USD
  Assets:Broker:MMF:Cash    50 USD
""",
    )
    ledger.write(
        "accounts.beancount",
        ledger.read("accounts.beancount")
        + "2000-01-01 open Assets:Broker:VTI:Cash USD\n2000-01-01 open Assets:Broker:MMF:Cash USD\n",
    )
    ledger.flush()
    lines = _block(ledger.read("Assets/Checking/2026/2026-10.bdb"), "Move money").splitlines()
    assert lines[-2].startswith("  Assets:Checking") and lines[-1].startswith("  Assets:Savings")  # outflow first
    assert "Within the broker" in ledger.read("Assets/Broker/VTI/Cash/2026/2026-10.bdb")
    assert not [f for f in ledger.files() if "transfers" in f]


def test_payments_between_an_asset_and_a_liability_go_with_the_account_they_left(ledger):
    inbox(
        ledger,
        """\
2026-10-05 * "Pay the card"
  Assets:Checking   -500 USD
  Liabilities:Card   500 USD

2026-10-06 * "Cash advance"
  Liabilities:Card  -200 USD
  Assets:Checking    200 USD

2026-10-07 * "Balance transfer"
  Liabilities:Card2       300 USD
  Liabilities:Card       -300 USD
""",
    )
    ledger.write("accounts.beancount", ledger.read("accounts.beancount") + "2000-01-01 open Liabilities:Card2 USD\n")
    ledger.flush()
    # A known limitation: the card's folder doesn't show its payments (see "Known limitations" in partitions.md).
    assert "Pay the card" in ledger.read("Assets/Checking/2026/2026-10.bdb")
    card = ledger.read("Liabilities/Card/2026/2026-10.bdb")
    assert "Cash advance" in card and "Balance transfer" in card  # the card the money left
    assert not [f for f in ledger.files() if "repayments" in f or "withdrawals" in f]
    assert ledger.flush().empty


def test_several_owners_go_to_the_first_one(ledger):
    inbox(
        ledger,
        """\
2026-10-08 * "Split paycheck"
  Income:Salary     -1000 USD
  Liabilities:Card    100 USD
  Assets:Savings      300 USD
  Assets:Checking     600 USD

2026-10-09 * "Rebalance"
  Assets:Savings      -50 USD
  Liabilities:Card     80 USD
  Assets:Checking     -30 USD
""",
    )
    ledger.flush()
    # No account loses money in the paycheck, so the first by name owns it.
    assert "Split paycheck" in ledger.read("Assets/Checking/2026/2026-10.bdb")
    # Money leaves checking and savings; checking comes first by name, and its posting comes first.
    rebalance = _block(ledger.read("Assets/Checking/2026/2026-10.bdb"), "Rebalance")
    assert [line.split()[0] for line in rebalance.splitlines()[2:]] == [
        "Assets:Checking",
        "Assets:Savings",
        "Liabilities:Card",
    ]
    assert not [f for f in ledger.files() if "transfers" in f]


def test_virtual_accounts_are_like_categories(ledger):
    ledger.write("beancount-db.toml", 'virtual_accounts = ["Assets:Z", "Assets:House:Improvements"]\n')
    ledger.write(
        "accounts.beancount", ledger.read("accounts.beancount") + "2000-01-01 open Assets:House:Improvements\n"
    )
    inbox(
        ledger,
        """\
2026-10-10 * "Contractor" "New roof"
  Assets:House:Improvements   5000.00 USD
  Liabilities:Card

2026-12-31 * "Depreciation"
  Assets:House:Improvements   -100.00 USD
  Expenses:Fees
""",
    )
    ledger.flush()
    roof = _block(ledger.read("Liabilities/Card/2026/2026-10.bdb"), "New roof")
    assert roof.splitlines()[-2].startswith("  Liabilities:Card") and roof.endswith("  Assets:House:Improvements\n")
    assert "Depreciation" in ledger.read("Assets/House/Improvements/2026/2026-12.bdb")
    assert ledger.flush().empty


def _block(text, needle):
    """The entry whose header line contains ``needle``."""
    start = text.rindex("\n", 0, text.index(needle)) + 1
    end = text.find("\n\n", start)
    return text[start:] if end < 0 else text[start : end + 1]


def test_a_virtual_account_is_elided(ledger):
    inbox(
        ledger,
        """\
2026-10-03 * "To savings"
  Assets:Z:Transfers   100 USD
  Assets:Checking     -100 USD
""",
    )
    ledger.flush()
    text = ledger.read("Assets/Checking/2026/2026-10.bdb")
    assert text.rstrip().endswith("  Assets:Z:Transfers")


TRADES = """\
2020-01-02 * "Buy"
  Assets:Broker   -1000.00 USD
  Assets:Broker:VTI      10 VTI {{1000.00 USD}}

2020-02-02 * "Buy"
  Assets:Broker:VTI      10 VTI {120.00 USD}
  Assets:Broker

2021-01-02 * "Sell unspecified"
  Income:Gains
  Assets:Broker:VTI     -15 VTI {} @ 150.00 USD
  Assets:Broker    2250.00 USD

2021-01-03 * "Sell specified"
  Assets:Broker:VTI     -5 VTI {120.00 USD, 2020-02-02} @ 150.00 USD
  Assets:Broker    750.00 USD
  Income:Gains
"""


def test_lot_specs_are_kept_as_written(ledger):
    inbox(ledger, TRADES)
    ledger.flush()
    text = ledger.read("Assets/Broker/2021/2021-01.bdb")
    assert "-15 VTI {} @@ 2250.00 USD" in text  # prices are totals
    assert "-5 VTI {120.00 USD, 2020-02-02} @@ 750.00 USD" in text  # a sale's lot spec stays as written
    blocks = text.split("\n\n")
    unspecified = next(b for b in blocks if "unspecified" in b).splitlines()
    assert unspecified[-1] == "  Income:Gains"  # gains elided: its amount depends on booking
    assert unspecified[-3].startswith("  Assets:Broker:VTI")  # position first, then cash
    assert "10 VTI {{1000.00 USD}}" in ledger.read("Assets/Broker/2020/2020-01.bdb")  # purchases are totals
    assert "10 VTI {{1200.00 USD}}" in ledger.read("Assets/Broker/2020/2020-02.bdb")
    assert ledger.flush().empty


def test_costs_and_prices_are_totals(ledger):
    inbox(
        ledger,
        """\
2026-02-02 * "Buy a third"
  Assets:Broker:VTI      3 VTI {{100.00 USD}}
  Assets:Broker

2026-02-03 * "Sell at a total"
  Assets:Broker:VTI     -3 VTI {} @@ 110.00 USD
  Assets:Broker      110.00 USD
  Income:Gains

2026-02-04 * "Buy at a per-unit price"
  Assets:Broker:VTI      4 VTI {{100.00 USD}} @@ 100.00 USD
  Assets:Broker
""",
    )
    ledger.flush()
    text = ledger.read("Assets/Broker/2026/2026-02.bdb")
    assert "3 VTI {{100.00 USD}}" in text
    assert "-100.00 USD" in text  # the interpolated cash amount, without division noise
    assert "99.9999" not in text
    assert "-3 VTI {} @@ 110.00 USD" in text
    assert "4 VTI {{100.00 USD}} @@ 100.00 USD" in text
    assert ledger.flush().empty


def test_money_market_uses_per_unit(ledger):
    inbox(
        ledger,
        """\
2026-01-05 * "Sweep"
  Assets:Broker:MMF     250 MMF {1.00 USD}
  Assets:Broker   -250 USD

2026-01-06 * "Sweep at a total"
  Assets:Broker:MMF     100 MMF {{100.00 USD}}
  Assets:Broker   -100.00 USD

2026-01-07 * "Redeem"
  Assets:Broker:MMF    -50 MMF {} @@ 50.00 USD
  Assets:Broker     50.00 USD
""",
    )
    ledger.flush()
    text = ledger.read("Assets/Broker/2026/2026-01.bdb")
    # A fund pegged to 1.00 is the one exception to totals: its cost and price stay per unit.
    assert "250 MMF {1.00 USD}" in text and "100 MMF {1.00 USD}" in text
    assert "-50 MMF {} @ 1.00 USD" in text
    assert ledger.flush().empty


def test_pushtag_is_applied_and_comments_dropped(ledger):
    inbox(
        ledger,
        """\
pushtag #trip
; a comment
2026-03-01 * "Cafe"
  Liabilities:Card   -4.50 USD
  Expenses:Food
poptag #trip
""",
    )
    ledger.flush()
    text = ledger.read("Liabilities/Card/2026/2026-03.bdb")
    assert "  #trip" in text and "comment" not in text and "pushtag" not in text


def test_overlap_merges_into_coarser_partition(ledger):
    ledger.write(
        "Liabilities/Card/2024/2024-Q3.bdb",
        """\
2024-07-01 * "A"
  id: "a"
  Liabilities:Card   -1 USD
  Expenses:Food
""",
    )
    ledger.write(
        "Liabilities/Card/2024/2024-08.bdb",
        """\
2024-08-01 * "B"
  id: "b"
  Liabilities:Card   -2 USD
  Expenses:Food
""",
    )
    ledger.write("db.bdb", 'include "Liabilities/Card/2024/2024-Q3.bdb"\ninclude "Liabilities/Card/2024/2024-08.bdb"\n')
    ledger.flush()
    assert not ledger.exists("Liabilities/Card/2024/2024-08.bdb")
    text = ledger.read("Liabilities/Card/2024/2024-Q3.bdb")
    assert '"A"' in text and '"B"' in text


def test_misplaced_entry_moves_to_its_partition(ledger):
    inbox(ledger, GROCERY)
    ledger.flush()
    misplaced = ledger.read("Liabilities/Card/2026/2026-11.bdb").replace("2026-11-02", "2026-12-02")
    ledger.write("Liabilities/Card/2026/2026-11.bdb", misplaced)
    ledger.flush()
    assert not ledger.exists("Liabilities/Card/2026/2026-11.bdb")
    assert ledger.exists("Liabilities/Card/2026/2026-12.bdb")


def test_parse_error_blocks_flush(ledger):
    inbox(ledger, GROCERY + '\n2026-11-03 * "broken\n  Liabilities:Card  -1 USD\n')
    with pytest.raises(FlushError, match="refusing to flush"):
        ledger.flush()
    assert ledger.exists("inbox.bdb")


def test_duplicate_balances_are_dropped_and_conflicts_fail(ledger):
    inbox(
        ledger,
        """\
2026-10-01 balance Assets:Checking  0 USD
2026-10-01 balance Assets:Checking  0 USD
""",
    )
    plan = ledger.flush()
    assert len(plan.dropped) == 1
    assert ledger.read("Assets/Checking/account.bdb").count("balance") == 1

    inbox(
        ledger,
        """\
2026-10-02 balance Assets:Savings  0 USD
2026-10-02 balance Assets:Savings  5 USD
""",
    )
    ledger.write("db.bdb", ledger.read("db.bdb") + 'include "inbox.bdb"\n')
    with pytest.raises(FlushError, match="Duplicate balance"):
        ledger.flush()


def test_duplicate_ids_fail(ledger):
    inbox(ledger, GROCERY + "\n" + GROCERY)
    with pytest.raises(FlushError, match="share id"):
        ledger.flush()


def test_unroutable_entry_in_store_fails(ledger):
    inbox(ledger, '2026-01-01 event "location" "Boston"\n')
    with pytest.raises(FlushError, match="no place in the store"):
        ledger.flush()


def test_external_files_are_left_alone(ledger):
    inbox(ledger, GROCERY)
    before = ledger.read("accounts.beancount")
    ledger.flush()
    assert ledger.read("accounts.beancount") == before


def test_changed_file_refuses_apply(ledger):
    inbox(ledger, GROCERY)
    entries, errors, options_map = ledger.load()
    store = ledger.store()
    plan = store.plan(entries, options_map, errors)
    ledger.write("inbox.bdb", ledger.read("inbox.bdb") + "\n")
    with pytest.raises(FlushError, match="changed since"):
        store.apply(plan)
    assert not ledger.exists("Liabilities/Card/2026/2026-11.bdb")


def test_crash_is_recovered_from_journal(ledger, monkeypatch):
    inbox(ledger, GROCERY)
    entries, errors, options_map = ledger.load()
    store = ledger.store()
    plan = store.plan(entries, options_map, errors)

    def crash(journal):
        raise KeyboardInterrupt

    monkeypatch.setattr(store.journal, "_roll_forward", crash)
    with pytest.raises(KeyboardInterrupt):
        store.apply(plan)
    assert ledger.exists(store_mod.JOURNAL)
    monkeypatch.undo()
    assert ledger.store().recover()
    assert not ledger.exists(store_mod.JOURNAL)
    assert ledger.exists("Liabilities/Card/2026/2026-11.bdb")
    assert not ledger.exists("inbox.bdb")
    assert ledger.flush().empty


def test_new_entries_are_booked_and_routed(ledger):
    inbox(ledger, TRADES)
    ledger.flush()
    new, _, _ = parser.parse_string(
        """\
2021-05-01 * "Buy again"
  Assets:Broker:VTI      4 VTI {{600.00 USD}}
  Assets:Broker

2021-06-01 * "Sell more"
  Assets:Broker:VTI     -2 VTI {} @ 160.00 USD
  Assets:Broker    320.00 USD
  Income:Gains
"""
    )
    ledger.flush(new_entries=new)
    text = ledger.read("Assets/Broker/2021/2021-06.bdb")
    assert "-2 VTI {} @@ 320.00 USD" in text
    assert ledger.flush().empty


def test_new_entries_that_dont_book_fail(ledger):
    inbox(ledger, TRADES)
    ledger.flush()
    new, _, _ = parser.parse_string(
        """\
2021-06-01 * "Sell shares already sold"
  Assets:Broker:VTI     -2 VTI {} @ 160.00 USD
  Assets:Broker    320.00 USD
  Income:Gains
"""
    )
    with pytest.raises(FlushError, match="don't book"):
        ledger.flush(new_entries=new)


def test_document_file_is_moved_into_the_store(ledger, tmp_path_factory):
    outside = tmp_path_factory.mktemp("downloads") / "statement.pdf"
    outside.write_bytes(b"%PDF statement")
    inbox(ledger, f'2026-11-30 document Assets:Checking "{outside}"\n')
    ledger.flush()
    assert ledger.exists("Assets/Checking/2026/docs/2026-11-30.statement.pdf")
    assert not outside.exists()
    assert 'document Assets:Checking "docs/2026-11-30.statement.pdf"' in ledger.read("Assets/Checking/2026/2026-11.bdb")
    assert ledger.flush().empty


def test_document_collision_fails(ledger, tmp_path_factory):
    outside = tmp_path_factory.mktemp("downloads") / "statement.pdf"
    outside.write_bytes(b"new")
    ledger.write("Assets/Checking/2026/docs/2026-11-30.statement.pdf", "old")
    inbox(ledger, f'2026-11-30 document Assets:Checking "{outside}"\n')
    with pytest.raises(FlushError, match="different file"):
        ledger.flush()
    assert outside.exists()


def test_compaction_merges_old_months(ledger):
    months = "".join(
        f"""
2019-{m:02d}-01 * "Fee"
  id: "f{m}"
  Liabilities:Card   -1 USD
  Expenses:Fees
"""
        for m in range(1, 13)
    )
    inbox(ledger, months)
    plan = ledger.flush()
    changes = plan_compaction(plan.counts, date(2026, 11, 21), ledger.store().config)
    assert [str(c) for c in changes] == [
        "Liabilities/Card: " + ", ".join(f"2019-{m:02d}" for m in range(1, 13)) + " → 2019 (12 transactions)"
    ]
    ledger.flush(layout=apply_changes(plan.layout, changes))
    assert ledger.exists("Liabilities/Card/2019/2019.bdb")
    assert not ledger.exists("Liabilities/Card/2019/2019-01.bdb")
    assert ledger.flush().empty


def test_compaction_merges_documents_with_the_transactions(ledger):
    """Files that hold only documents are merged too, or they'd overlap the file for the year."""
    docs = "Liabilities/Card/2019/docs"
    for month in (1, 4, 5):
        ledger.write(f"{docs}/2019-{month:02d}.statement.pdf", str(month))
    inbox(
        ledger,
        '2019-01-05 * "Fee"\n  id: "a"\n  Liabilities:Card  -1 USD\n  Expenses:Fees\n\n'
        '2019-02-05 * "Fee"\n  id: "b"\n  Liabilities:Card  -1 USD\n  Expenses:Fees\n',
    )
    ledger.flush()
    assert '"docs/2019-04.statement.pdf"' in ledger.read("Liabilities/Card/2019/2019-04.bdb")
    assert cli.main(["compact", ledger.main]) == 0
    assert ledger.files_under("Liabilities/Card/2019") == [
        "Liabilities/Card/2019/2019.bdb",
        *(f"{docs}/2019-{month:02d}.statement.pdf" for month in (1, 4, 5)),
    ]
    assert ledger.read("Liabilities/Card/2019/2019.bdb").count(" document ") == 3
    assert ledger.flush().empty


def test_quarter_compaction_when_year_is_too_big(ledger):
    store = ledger.store()
    months = {1: 100, 2: 100, 4: 100, 5: 200}  # 500 in the year: too many for one file
    counts = {"A": {Period(2025, "M", m): n for m, n in months.items()}}
    changes = plan_compaction(counts, date(2026, 1, 1), store.config)
    # Q1 fits in a quarter (200 ≤ 250), and Q2 doesn't (300).
    assert [str(c) for c in changes] == ["A: 2025-01, 2025-02 → 2025-Q1 (200 transactions)"]


def test_private_metadata_is_dropped():
    from beancount_db.canonical import canonical_meta

    assert canonical_meta({"b": "2026-01-02", "_p": 1, "__q": 2, "a": "x", "filename": "f", "lineno": 3}) == {
        "a": "x",
        "b": date(2026, 1, 2),
    }


def test_entries_missing_from_the_load_block_the_flush(ledger):
    inbox(ledger, GROCERY)
    entries, errors, options_map = ledger.load()
    entries = [e for e in entries if not isinstance(e, data.Transaction)]  # as if a plugin or cache lost them
    with pytest.raises(FlushError, match="would be lost"):
        ledger.store().flush(entries, options_map, errors)
    assert ledger.exists("inbox.bdb")


def test_index_lists_account_files_first(ledger):
    inbox(
        ledger,
        GROCERY
        + """
2026-11-01 balance Liabilities:Card  0 USD
""",
    )
    ledger.flush()
    includes = [line for line in ledger.read("db.bdb").splitlines() if line.startswith("include")]
    card = [line for line in includes if "Liabilities/Card/" in line]
    assert card[0] == 'include "Liabilities/Card/account.bdb"'


def test_dedup_errors_are_flush_errors():
    from beancount_db.errors import DedupError

    assert issubclass(DedupError, FlushError)


def test_paths_that_differ_only_in_case_fail(ledger):
    inbox(
        ledger,
        """\
2026-10-01 * "Upper"
  Assets:ABC   -1 USD
  Expenses:Food

2026-10-01 * "Mixed"
  Assets:Abc   -1 USD
  Expenses:Food
""",
    )
    ledger.write(
        "accounts.beancount",
        ledger.read("accounts.beancount") + "2000-01-01 open Assets:ABC\n2000-01-01 open Assets:Abc\n",
    )
    with pytest.raises(FlushError, match="differ only in case"):
        ledger.flush()


def test_opening_balance_belongs_to_its_account(ledger):
    inbox(
        ledger,
        """\
2026-01-01 * "Opening balance"
  Assets:Checking          1000.00 USD
  Equity:Opening-Balances
""",
    )
    ledger.write("accounts.beancount", ledger.read("accounts.beancount") + "2000-01-01 open Equity:Opening-Balances\n")
    ledger.flush()
    text = ledger.read("Assets/Checking/2026/2026-01.bdb")
    assert text.rstrip().endswith("  Equity:Opening-Balances")  # elided, like any other category


def test_empty_folders_are_removed(ledger):
    inbox(ledger, GROCERY)
    ledger.write("Old/Empty/.DS_Store", "")
    os.makedirs(os.path.join(ledger.root, "Bare/Nested"))
    ledger.write("Kept/.gitkeep", "")
    os.makedirs(os.path.join(ledger.root, "WithHidden/.git"))
    plan = ledger.flush(dry_run=True)
    assert plan.empty_dirs == ["Bare/Nested", "Old/Empty", "Bare", "Old"]
    ledger.flush()
    assert not ledger.exists("Old") and not ledger.exists("Bare")
    assert ledger.exists("Kept/.gitkeep") and ledger.exists("WithHidden/.git")
    assert ledger.flush().empty


def test_files_left_in_a_vacated_folder_fail(ledger):
    # A store file in the wrong folder, next to a file the store doesn't manage.
    ledger.write("Misplaced/2026/2026-11.bdb", GROCERY)
    ledger.write("Misplaced/notes.txt", "keep me")
    ledger.write("db.bdb", 'include "Misplaced/2026/2026-11.bdb"\n')
    with pytest.raises(FlushError, match="still hold other files") as info:
        ledger.flush()
    assert "Misplaced/notes.txt" in str(info.value)
    assert ledger.exists("Misplaced/2026/2026-11.bdb")  # nothing was written
    os.remove(os.path.join(ledger.root, "Misplaced/notes.txt"))
    ledger.flush()
    assert not ledger.exists("Misplaced")


def test_split_reverses_compaction(ledger):
    from beancount_db.partition import plan_split

    ledger.write("beancount-db.toml", 'virtual_accounts = ["Assets:Z"]\nsplit_limit = 3\n')
    months = "".join(
        f"""
2019-{m:02d}-01 * "Fee"
  id: "f{m}"
  Liabilities:Card   -1 USD
  Expenses:Fees
"""
        for m in (1, 2, 4, 5)
    )
    inbox(ledger, months)
    plan = ledger.flush()
    ledger.flush(
        layout=apply_changes(plan.layout, plan_compaction(plan.counts, date(2026, 11, 21), ledger.store().config))
    )
    assert ledger.exists("Liabilities/Card/2019/2019.bdb")
    plan = ledger.flush(dry_run=True)
    changes = plan_split(plan.counts, ledger.store().config)
    assert [str(c) for c in changes] == ["Liabilities/Card: 2019 → 2019-Q1, 2019-Q2, 2019-Q3, 2019-Q4 (4 transactions)"]
    ledger.flush(layout=apply_changes(plan.layout, changes))
    assert ledger.exists("Liabilities/Card/2019/2019-Q1.bdb") and ledger.exists("Liabilities/Card/2019/2019-Q2.bdb")
    assert not ledger.exists("Liabilities/Card/2019/2019.bdb")
    assert ledger.flush().empty


def test_index_lists_partitions_in_time_order():
    from beancount_db.store import index_order

    files = [
        "Liabilities/Card/Sub/2026/2026-01.bdb",
        "Liabilities/Card/2026/2026-10.bdb",
        "Liabilities/Card/2026/2026-Q1.bdb",
        "Liabilities/Card/2025/2025.bdb",
        "Liabilities/Card/account.bdb",
        "Liabilities/Card/2026/2026-02.bdb",
        "prices/VTI/2026.VTI.bdb",
        "Assets/Checking/2026/2026-01.bdb",
    ]
    assert sorted(files, key=index_order) == [
        "Assets/Checking/2026/2026-01.bdb",
        "Liabilities/Card/account.bdb",
        "Liabilities/Card/2025/2025.bdb",
        "Liabilities/Card/2026/2026-Q1.bdb",
        "Liabilities/Card/2026/2026-02.bdb",
        "Liabilities/Card/2026/2026-10.bdb",
        "Liabilities/Card/Sub/2026/2026-01.bdb",
        "prices/VTI/2026.VTI.bdb",
    ]


def test_open_metadata_marks_virtual_and_part_of_accounts(ledger):
    ledger.write(
        "accounts.beancount",
        ledger.read("accounts.beancount")
        + """
2000-01-01 open Assets:House
  bdb-virtual: TRUE
2000-01-01 open Assets:House:Roof
2000-01-01 open Assets:Broker:Sweep USD
  bdb-part-of: "Assets:Broker"
""",
    )
    inbox(
        ledger,
        """\
2026-10-10 * "Roofer" "New roof"
  Assets:House:Roof   5000.00 USD
  Liabilities:Card

2026-10-11 * "Sweep to the broker"
  Assets:Broker:Sweep   -100.00 USD
  Assets:Broker:VTI      1 VTI {{100.00 USD}}
""",
    )
    ledger.flush()
    # A sub-account of a virtual account is virtual too, so the card owns the roof, and its posting is elided.
    roof = ledger.read("Liabilities/Card/2026/2026-10.bdb")
    assert roof.rstrip().endswith("  Assets:House:Roof")
    # The sweep account counts as the broker, so the trade has one owner.
    assert "Sweep to the broker" in ledger.read("Assets/Broker/2026/2026-10.bdb")
    assert ledger.flush().empty


def test_invalid_open_metadata_fails(ledger):
    ledger.write(
        "accounts.beancount",
        ledger.read("accounts.beancount") + '2000-01-01 open Assets:Elsewhere\n  bdb-part-of: "Assets:Broker"\n',
    )
    inbox(ledger, GROCERY)
    with pytest.raises(FlushError, match="must name one of its parent accounts"):
        ledger.flush()
