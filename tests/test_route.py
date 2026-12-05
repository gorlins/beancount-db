from beancount.parser import parser

from beancount_db.config import Config
from beancount_db.partition import Period, normalize, route
from beancount_db.route import main_account

CONFIG = Config(virtual_accounts=("Assets:Z",))


def txn(text):
    entries, errors, _ = parser.parse_string(text)
    assert not errors
    return entries[0]


def test_explicit_balance_sheet_account_wins():
    t = txn('2026-01-01 * "x"\n  Assets:Checking  -100 USD\n  Assets:Transfers\n')
    assert main_account(t, CONFIG) == "Assets:Checking"


def test_only_candidate_without_explicit_amount():
    t = txn('2026-01-01 * "x"\n  Income:Salary  -100 USD\n  Assets:Retirement\n')
    assert main_account(t, CONFIG) == "Assets:Retirement"


def test_currency_subaccount_folds():
    t = txn('2026-01-01 * "x"\n  Assets:Broker:VTI  1 VTI {100 USD}\n  Assets:Broker  -100 USD\n')
    assert main_account(t, CONFIG) == "Assets:Broker"


def test_clearing_account_never_owns():
    t = txn('2026-01-01 * "x"\n  Assets:Z:Xfer  100 USD\n  Assets:Checking  -100 USD\n')
    assert main_account(t, CONFIG) == "Assets:Checking"


def test_two_owners():
    t = txn('2026-01-01 * "x"\n  Assets:Checking  -100 USD\n  Assets:Savings  100 USD\n')
    assert main_account(t, CONFIG) is None


def test_period_parse_and_route():
    assert Period.parse("2024-Q3.bdb") == Period(2024, "Q", 3)
    assert Period.parse("2024-08.bdb") == Period(2024, "M", 8)
    assert Period.parse("2019.bdb") == Period(2019, "Y")
    assert Period.parse("2019.VTI.bdb") is None
    layout = normalize({"A": [Period(2024, "Q", 3), Period(2024, "M", 8), Period(2024, "M", 1)]})
    assert layout["A"] == [Period(2024, "M", 1), Period(2024, "Q", 3)]
    from datetime import date

    assert route(layout, "A", date(2024, 8, 15)) == Period(2024, "Q", 3)
    assert route(layout, "A", date(2024, 2, 1)) == Period(2024, "M", 2)


def test_numbers_keep_their_written_digits():
    from decimal import Decimal

    from beancount_db.format import fmt_number

    # Trailing zeros set beancount's inferred tolerance, so they're kept as written.
    config = Config(precision={"USD": 2})
    assert fmt_number(Decimal("48.924000"), "VTI", config) == "48.924000"
    assert fmt_number(Decimal("10"), "VTI", config) == "10"
    assert fmt_number(Decimal("1.2300"), "USD", config) == "1.2300"
    # Currencies are padded to their precision, so a bank dropping zeros doesn't cause churn.
    assert fmt_number(Decimal("1.5"), "USD", config) == "1.50"
    assert fmt_number(Decimal("7"), "USD", config) == "7.00"
    assert fmt_number(Decimal("-0.00"), "USD", config) == "0.00"


def test_period_parent_children_and_containment():
    from datetime import date

    import pytest

    month = Period(2024, "M", 8)
    assert month.parent() == Period(2024, "Q", 3)
    assert month.parent().parent() == Period(2024, "Y")
    assert month in month.parent() and month.parent() in Period(2024, "Y")
    assert date(2024, 8, 31) in month and date(2024, 9, 1) not in month
    assert Period(2024, "Y").children()[2] == month.parent()
    assert month in Period(2024, "Q", 3).children()
    with pytest.raises(ValueError):
        Period(2024, "Y").parent()
    with pytest.raises(ValueError):
        month.children()
    with pytest.raises(ValueError):
        Period(2024, "W", 1)
    with pytest.raises(ValueError):
        Period(2024, "Q", 5)


def test_routing_keys():
    from decimal import Decimal

    from beancount_db.route import routing_key

    assert routing_key({"Assets:Checking": Decimal(-1)}) == "Assets:Checking"
    both = {"Assets:Checking": Decimal(-1), "Assets:Savings": Decimal(1)}
    assert routing_key(both) == "Assets:Checking"  # where the money came from
    pay = {"Assets:Checking": Decimal(-1), "Liabilities:Card": Decimal(1)}
    assert routing_key(pay) == "Assets:Checking"
    draw = {"Assets:Checking": Decimal(1), "Liabilities:Loan": Decimal(-1)}
    assert routing_key(draw) == "Liabilities:Loan"
    inflows = {"Assets:Savings": Decimal(1), "Assets:Checking": Decimal(2)}
    assert routing_key(inflows) == "Assets:Checking"  # no outflow: the first by name


def test_cli_reads_the_ledger_from_the_environment(monkeypatch, tmp_path, capsys):
    import pytest

    from beancount_db import cli

    monkeypatch.delenv(cli.LEDGER_ENV, raising=False)
    with pytest.raises(SystemExit):
        cli.main(["check"])
    assert "BEANCOUNT_FILE" in capsys.readouterr().err
    main = tmp_path / "main.beancount"
    main.write_text('include "db.bdb"\n')
    (tmp_path / "db.bdb").write_text("")
    monkeypatch.setenv(cli.LEDGER_ENV, str(main))
    assert cli.main(["flush"]) == 0
    assert cli.main(["check"]) == 0


def test_partition_paths():
    from beancount_db.partition import parse_path, partition_path

    q = Period(2026, "Q", 4)
    assert partition_path("Liabilities/Card", q) == "Liabilities/Card/2026/2026-Q4.bdb"
    assert parse_path("Liabilities/Card/2026/2026-Q4.bdb") == ("Liabilities/Card", q)
    assert parse_path("Liabilities/Card/2026/2026-Q4.repayments.bdb") is None
    assert parse_path("2026/2026-Q4.bdb") is None
    assert parse_path("prices/USD/2026.USD.bdb") is None


def test_cash_folds():
    from beancount.parser import parser

    from beancount_db.route import cash_folds

    entries, _, options_map = parser.parse_string(
        """\
option "operating_currency" "USD"
2000-01-01 open Assets:Broker:Cash USD
2000-01-01 open Assets:Broker:VTI VTI
2000-01-01 open Assets:Broker:Margin USD,EUR
2000-01-01 open Assets:Bank:Checking USD
2000-01-01 open Assets:Bank:Savings USD
2000-01-01 open Assets:Wallet:Cash
"""
    )
    # Only the broker's USD-only sub-account folds: the bank has no commodity sub-account, Margin also holds EUR, and
    # Wallet:Cash declares no currencies to go by.
    assert cash_folds(entries, options_map) == {"Assets:Broker:Cash": "Assets:Broker"}
    assert cash_folds(entries, {}) == {}  # no operating currency, nothing to infer from
