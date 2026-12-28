"""Document files: periods in their names, and directives for files saved in the document folders."""

from datetime import date

import pytest
from fava.util.date_parser import parse_date

from beancount_db import cli
from beancount_db.documents import document_path, name_date, name_period
from beancount_db.store import FlushError

from .conftest import inbox

ACCOUNT_FILE = "Assets/Checking/account.bdb"
YEAR = "Assets/Checking/2026"
DOCS = f"{YEAR}/docs"


@pytest.fixture(autouse=True)
def empty_store(ledger):
    ledger.write("db.bdb", "")


# Names


@pytest.mark.parametrize(
    "period",
    [
        "2026-Q1",
        "2026-Q4",
        "2024-02",
        "2026-12",
        "2026-W05",
        "2020-W53",
        "2026",
        "2026-01-18 - 2026-02-17",
        "2025-12 - 2026-Q1",
    ],
)
def test_periods_are_read_as_fava_reads_them(period):
    days = name_period(f"{period}.statement.pdf", years=(2026,))
    fava = parse_date(period)
    assert (days.first, days.last) == (fava.begin, fava.end_inclusive)


@pytest.mark.parametrize(
    "period, quarters",
    [
        ("2026-H1", "2026-Q1 - 2026-Q2"),
        ("2026-H2", "2026-Q3 - 2026-Q4"),
        ("2025-H2 - 2026-H1", "2025-Q3 - 2026-Q2"),
        ("2025-12 - 2026-H1", "2025-12 - 2026-Q2"),
    ],
)
def test_half_years_are_two_quarters(period, quarters):
    assert name_period(f"{period}.transactions.ofx") == name_period(f"{quarters}.transactions.ofx") is not None


@pytest.mark.parametrize(
    "name",
    [
        "statement.pdf",
        "2026-03-31.statement.pdf",
        "2026-Q5.statement.pdf",
        "2026-H3.statement.pdf",
        "2026-13.statement.pdf",
        "2026-3-1.statement.pdf",
        "2026-W54.statement.pdf",
        "20260331.statement.pdf",
        "2026-02-17 - 2026-01-18.statement.pdf",
        "2026-01-18 - 2026-02-30.statement.pdf",
        "1099.form.pdf",
    ],
)
def test_names_without_a_period(name):
    assert name_period(name, years=(2026,)) is None


def test_the_date_a_name_starts_with():
    assert name_date("2026-03-31.statement.pdf") == date(2026, 3, 31)
    assert name_date("2026-02-30.statement.pdf") is None
    assert name_date("2026-01-18 - 2026-02-17.statement.pdf") is None


@pytest.mark.parametrize(
    "day, name, path",
    [
        ("2026-11-30", "statement.pdf", "2026/docs/2026-11-30.statement.pdf"),
        ("2026-11-30", "2026-11-29 statement.pdf", "2026/docs/2026-11-30.statement.pdf"),
        ("2026-11-30", "2026-11-30T120000Z.sync.json", "2026/docs/2026-11-30T120000Z.sync.json"),
        ("2026-04-01", "2026-Q1.statement.pdf", "2026/docs/2026-Q1.statement.pdf"),
        ("2026-01-02", "2025-Q4.statement.pdf", "2025/docs/2025-Q4.statement.pdf"),
        ("2026-01-17", "2025-12-18 - 2026-01-17.card.pdf", "2026/docs/2025-12-18 - 2026-01-17.card.pdf"),
        ("2026-01-31", "2025.tax.pdf", "2025/docs/2025.tax.pdf"),
        ("2026-01-31", "1099.pdf", "2026/docs/2026-01-31.1099.pdf"),
    ],
)
def test_where_a_document_belongs(day, name, path):
    assert document_path(date.fromisoformat(day), name) == path
    assert document_path(date.fromisoformat(day), path.rsplit("/", 1)[1]) == path  # and it stays there


# Files that directives point to


def test_a_file_named_for_a_period_keeps_its_name_and_its_directives_date(ledger, tmp_path_factory):
    outside = tmp_path_factory.mktemp("downloads") / "2026-Q1.statement.pdf"
    outside.write_text("q1")
    inbox(ledger, f'2026-04-02 document Assets:Checking "{outside}"\n')
    ledger.flush()
    assert '2026-04-02 document Assets:Checking "docs/2026-Q1.statement.pdf"' in ledger.read(f"{YEAR}/2026-04.bdb")
    assert ledger.exists(f"{DOCS}/2026-Q1.statement.pdf") and not outside.exists()
    assert ledger.flush().empty


def test_documents_move_from_the_layout_before(ledger):
    """Documents used to be in docs/<YYYY>/, rather than <YYYY>/docs/."""
    ledger.write("Assets/Checking/docs/2026/2026-11-30.statement.pdf", "nov")
    ledger.write(ACCOUNT_FILE, '2026-11-30 document Assets:Checking "docs/2026/2026-11-30.statement.pdf"\n')
    ledger.write("db.bdb", f'include "{ACCOUNT_FILE}"\n')
    ledger.flush()
    assert ledger.read(f"{DOCS}/2026-11-30.statement.pdf") == "nov"
    assert not ledger.exists("Assets/Checking/docs")
    assert ledger.flush().empty


def test_a_document_moves_out_of_a_folder_with_other_files(ledger):
    ledger.write("downloads/statement.pdf", "nov")
    ledger.write("downloads/other.pdf", "other")
    inbox(ledger, '2026-11-30 document Assets:Checking "downloads/statement.pdf"\n')
    ledger.flush()
    assert ledger.files_under("downloads") == ["downloads/other.pdf"]


# Files without a directive


def test_files_in_document_folders_get_directives(ledger):
    ledger.write(f"{DOCS}/2026-11-30.notice.pdf", "notice")
    ledger.write(f"{DOCS}/2026-Q1.statement.pdf", "q1")
    ledger.write("Liabilities/Card/2026/docs/2025-12-18 - 2026-01-17.statement.pdf", "card")
    plan = ledger.flush()
    assert plan.recorded == [
        (f"{DOCS}/2026-11-30.notice.pdf", date(2026, 11, 30)),
        (f"{DOCS}/2026-Q1.statement.pdf", date(2026, 3, 31)),
        ("Liabilities/Card/2026/docs/2025-12-18 - 2026-01-17.statement.pdf", date(2026, 1, 17)),
    ]
    assert plan.moves == [] and plan.unrecorded == []
    assert 'document Assets:Checking "docs/2026-11-30.notice.pdf"' in ledger.read(f"{YEAR}/2026-11.bdb")
    assert 'document Assets:Checking "docs/2026-Q1.statement.pdf"' in ledger.read(f"{YEAR}/2026-03.bdb")
    assert "2026-01-17 document Liabilities:Card" in ledger.read("Liabilities/Card/2026/2026-01.bdb")
    assert ledger.load()[1] == []
    assert ledger.flush().empty


def test_a_half_years_file_is_dated_its_last_day(ledger):
    ledger.write(f"{DOCS}/2026-H1.transactions.ofx", "h1")
    assert ledger.flush().recorded == [(f"{DOCS}/2026-H1.transactions.ofx", date(2026, 6, 30))]
    assert ledger.flush().empty


def test_a_document_goes_to_the_file_that_covers_its_date(ledger):
    ledger.write(f"{YEAR}/2026-Q1.bdb", '2026-02-01 * "Fee"\n  Assets:Checking  -1.00 USD\n  Expenses:Fees\n')
    ledger.write("db.bdb", f'include "{YEAR}/2026-Q1.bdb"\n')
    ledger.write(f"{DOCS}/2026-03.statement.pdf", "march")
    ledger.flush()
    assert '"docs/2026-03.statement.pdf"' in ledger.read(f"{YEAR}/2026-Q1.bdb")
    assert not ledger.exists(f"{YEAR}/2026-03.bdb") and ledger.flush().empty


def test_directives_in_the_account_file_move_to_the_files_for_their_dates(ledger):
    ledger.write(f"{DOCS}/2026-Q3.statement.pdf", "q3")
    account_file = "Assets/Checking/account.bdb"
    ledger.write(account_file, '2026-09-30 document Assets:Checking "2026/docs/2026-Q3.statement.pdf"\n')
    ledger.write("db.bdb", f'include "{account_file}"\n')
    ledger.flush()
    assert '"docs/2026-Q3.statement.pdf"' in ledger.read(f"{YEAR}/2026-09.bdb")
    assert not ledger.exists(account_file) and ledger.flush().empty


def test_a_file_in_the_wrong_years_folder_moves(ledger):
    ledger.write(f"{DOCS}/2025-Q4.statement.pdf", "q4")
    ledger.flush()
    assert ledger.exists("Assets/Checking/2025/docs/2025-Q4.statement.pdf")
    assert not ledger.exists(DOCS)
    assert ledger.flush().empty


def test_a_commodity_accounts_documents_stay_in_its_own_folder(ledger):
    """Its directives are in its brokerage's files, but two of these files can have one name."""
    ledger.write("Assets/Broker/VTI/2026/docs/2026-Q1.statement.pdf", "vti")
    ledger.write("Assets/Broker/MMF/2026/docs/2026-Q1.statement.pdf", "mmf")
    plan = ledger.flush()
    assert len(plan.recorded) == 2 and plan.moves == []
    text = ledger.read("Assets/Broker/2026/2026-03.bdb")
    assert 'document Assets:Broker:VTI "../VTI/2026/docs/2026-Q1.statement.pdf"' in text
    assert 'document Assets:Broker:MMF "../MMF/2026/docs/2026-Q1.statement.pdf"' in text
    assert ledger.load()[1] == [] and ledger.flush().empty


def test_files_in_place_are_never_renamed(ledger):
    names = ["2026-01-31 a.pdf", "2026-01-31-a.pdf", "2026-01-31.a.pdf", "2026-01-31.pdf", "2026-Q1 a.pdf"]
    for name in names:
        ledger.write(f"{DOCS}/{name}", name)
    plan = ledger.flush()
    assert len(plan.recorded) == len(names) and plan.moves == []
    assert ledger.files_under(DOCS) == sorted(f"{DOCS}/{name}" for name in names)
    assert ledger.load()[1] == [] and ledger.flush().empty


def test_a_file_in_place_but_reached_by_another_path_is_kept(ledger, tmp_path_factory):
    link = tmp_path_factory.mktemp("elsewhere") / "ledger"
    link.symlink_to(ledger.root)
    ledger.write(f"{DOCS}/2026-Q1.statement.pdf", "q1")
    inbox(ledger, f'2026-04-02 document Assets:Checking "{link / DOCS / "2026-Q1.statement.pdf"}"\n')
    plan = ledger.flush()
    assert plan.recorded == [] and plan.moves == [] and plan.remove_sources == []
    assert ledger.read(f"{DOCS}/2026-Q1.statement.pdf") == "q1"
    assert ledger.load()[1] == [] and ledger.flush().empty


def test_a_file_two_accounts_share_is_kept_for_both(ledger):
    ledger.write(f"{DOCS}/2026-Q1.statement.pdf", "q1")
    inbox(
        ledger,
        f'2026-03-31 document Assets:Savings "{DOCS}/2026-Q1.statement.pdf"\n'
        f'2026-03-31 document Assets:Checking "{DOCS}/2026-Q1.statement.pdf"\n',
    )
    ledger.flush()
    assert ledger.exists(f"{DOCS}/2026-Q1.statement.pdf")
    assert ledger.exists("Assets/Savings/2026/docs/2026-Q1.statement.pdf")
    assert ledger.load()[1] == [] and ledger.flush().empty


def test_files_that_cant_have_a_directive_are_reported(ledger, capsys):
    ledger.write(f"{DOCS}/statement.pdf", "undated")
    ledger.write(f"{DOCS}/more/2026-01-31.nested.pdf", "nested")
    ledger.write(f"{DOCS}/.DS_Store", "junk")
    ledger.write("Assets/Unknown/2026/docs/2026-01-31.x.pdf", "unknown")
    ledger.write("Assets/Checking/1999/docs/1999-Q4.x.pdf", "before the account")
    ledger.write("notes/2026/docs/2026-01-31.x.pdf", "not an account's")
    ledger.flush()
    plan = ledger.flush()
    assert plan.empty and plan.recorded == []
    assert plan.unrecorded == [
        ("Assets/Checking/1999/docs/1999-Q4.x.pdf", "1999-12-31 is before Assets:Checking was opened"),
        (f"{DOCS}/more", "folders inside a document folder aren't scanned"),
        (f"{DOCS}/statement.pdf", "its name doesn't start with a date or a period"),
        ("Assets/Unknown/2026/docs/2026-01-31.x.pdf", "the ledger doesn't open Assets:Unknown"),
    ]
    assert cli.main(["check", ledger.main]) == 0
    assert f"no document directive for {DOCS}/statement.pdf" in capsys.readouterr().out


def test_a_copy_of_a_recorded_document_is_reported(ledger):
    ledger.write(f"{DOCS}/2026-03-31.a.pdf", "same")
    ledger.write(f"{DOCS}/2026-Q1.b.pdf", "same")
    plan = ledger.flush()
    assert plan.recorded == [(f"{DOCS}/2026-03-31.a.pdf", date(2026, 3, 31))]
    assert plan.unrecorded == [(f"{DOCS}/2026-Q1.b.pdf", "it's a copy of 2026-03-31.a.pdf")]
    assert ledger.flush().empty


def test_a_file_recorded_outside_the_store_isnt_recorded_again(ledger):
    ledger.write(f"{DOCS}/2026-Q1.statement.pdf", "q1")
    ledger.write("main.beancount", ledger.read("main.beancount") + 'include "hand.beancount"\n')
    ledger.write("hand.beancount", f'2026-04-01 document Assets:Checking "{DOCS}/2026-Q1.statement.pdf"\n')
    assert ledger.flush().recorded == []


def test_two_files_for_one_place_fail(ledger):
    ledger.write(f"{DOCS}/2026-Q1.statement.pdf", "one")
    ledger.write("Assets/Checking/2025/docs/2026-Q1.statement.pdf", "another")
    with pytest.raises(FlushError, match="different file"):
        ledger.flush()


def test_scanning_can_be_turned_off(ledger):
    ledger.write("beancount-db.toml", "scan_documents = false\n")
    ledger.write(f"{DOCS}/2026-Q1.statement.pdf", "q1")
    ledger.flush()
    assert ledger.flush().recorded == [] and not ledger.exists(f"{YEAR}/2026-03.bdb")


def test_a_dry_run_and_check_show_a_file_to_record(ledger, capsys):
    ledger.flush()
    ledger.write(f"{DOCS}/2026-Q1.statement.pdf", "q1")
    assert cli.main(["check", ledger.main]) == 1
    assert f"record document {DOCS}/2026-Q1.statement.pdf on 2026-03-31" in capsys.readouterr().out
    assert not ledger.exists(f"{YEAR}/2026-03.bdb")


# Duplicate directives


@pytest.mark.parametrize(
    "name, dates, kept",
    [
        ("2026-Q1.statement.pdf", ("2026-04-02", "2026-03-31"), "2026-03-31"),  # the period's last day
        ("2026-04-02.statement.pdf", ("2026-03-31", "2026-04-02"), "2026-04-02"),  # the name's date
        ("2026-Q1.statement.pdf", ("2026-04-05", "2026-04-02"), "2026-04-02"),  # neither, so the earliest
        ("2026-Q1.statement.pdf", ("2026-03-31", "2026-03-31"), "2026-03-31"),
    ],
)
def test_an_account_has_one_directive_for_a_file(ledger, name, dates, kept):
    ledger.write(f"{DOCS}/{name}", "x")
    first, second = dates
    inbox(
        ledger,
        f'{first} document Assets:Checking "{DOCS}/{name}" #one\n  aa: "1"\n'
        f'{second} document Assets:Checking "{DOCS}/{name}" #two ^link\n  bb: "2"\n',
    )
    assert len(ledger.flush().dropped) == 1
    (month,) = [f for f in ledger.files_under(YEAR) if f.endswith(".bdb")]
    assert month == f"{YEAR}/{kept[:7]}.bdb"
    text = ledger.read(month)
    assert text.count(" document ") == 1 and f"{kept} document" in text
    assert all(s in text for s in ("#one", "#two", "^link", 'aa: "1"', 'bb: "2"'))
    assert ledger.files_under(DOCS) == [f"{DOCS}/{name}"]
    assert ledger.flush().empty


def test_copies_on_different_dates_are_both_kept(ledger):
    ledger.write(f"{DOCS}/2026-01-31.notice.pdf", "same")
    ledger.write(f"{DOCS}/2026-02-28.notice.pdf", "same")
    plan = ledger.flush()
    assert len(plan.recorded) == 2 and not plan.dropped
    assert ledger.flush().empty
