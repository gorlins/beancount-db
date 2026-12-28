"""Importing records each source file with a document directive, and files it in the store."""

import os
from datetime import date

import pytest
from beancount.core import data

from beancount_db.errors import IngestError
from beancount_db.ingest import import_files, run_import

from .importers import Broken, CardCSV

DOCS = "Liabilities/Card/2026/docs"
ROW = "2026-11-02,-12.50,Cafe,A1"


@pytest.fixture(autouse=True)
def empty_store(ledger):
    ledger.write("db.bdb", "")


class Dated(CardCSV):
    def date(self, filepath):
        return date(2026, 11, 30)

    def filename(self, filepath):
        return "bank.card.csv"


class WritesItsOwn(CardCSV):
    def extract(self, filepath, existing):
        meta = {**data.new_metadata(filepath, 1), "period": "2026-11"}
        doc = data.Document(meta, date(2026, 12, 1), self._account, filepath, data.EMPTY_SET, data.EMPTY_SET)
        return [*super().extract(filepath, existing), doc]


def statement(ledger, rel, *rows):
    return ledger.write(rel, "date,amount,payee,fitid\n" + "".join(f"{r}\n" for r in rows))


def run(ledger, sources=("in",), importer=None, **kw):
    entries, errors, options_map = ledger.load()
    paths = [os.path.join(ledger.root, s) for s in sources] if sources else None
    return import_files(ledger.store(), entries, options_map, errors, [importer or Dated()], paths, **kw)


def stored(ledger, month):
    return ledger.read(f"Liabilities/Card/2026/2026-{month}.bdb")


def test_an_imported_file_is_recorded_and_filed(ledger):
    src = statement(ledger, "in/nov.card.csv", ROW)
    result, plan = run(ledger)
    assert len(result.new_entries) == 1 and len(result.documents) == 1 and len(result.archived) == 1
    assert not os.path.exists(src) and ledger.exists(f"{DOCS}/2026-11-30.bank.card.csv")
    text = stored(ledger, 11)
    assert '2026-11-30 document Liabilities:Card "docs/2026-11-30.bank.card.csv"' in text
    assert "__" not in text and "filename" not in text
    assert ledger.load()[1] == [] and ledger.flush().empty


def test_reimporting_reads_the_files_document_directives_point_to(ledger):
    statement(ledger, "in/nov.card.csv", ROW)
    run(ledger)
    statement(ledger, "in/unrelated.card.csv", "2026-11-03,-1.00,Cafe,A2")  # no directive points to it
    statement(ledger, "elsewhere/oct.card.csv", "2026-10-03,-2.00,Cafe,A3")  # one outside the store's files does
    ledger.write("main.beancount", ledger.read("main.beancount") + 'include "hand.beancount"\n')
    ledger.write("hand.beancount", '2026-10-31 document Liabilities:Card "elsewhere/oct.card.csv"\n')
    result, _ = run(ledger, None)
    assert [f.new for f in result.files] == [1, 0]
    assert [e.date for e in result.new_entries] == [date(2026, 10, 3)]
    assert result.documents == result.archived == result.not_archived == []
    assert run(ledger, None)[1] is None


def test_reimporting_a_year_goes_by_the_directives_date(ledger):
    statement(ledger, "in/2025-12-18 - 2026-01-17.card.csv", ROW)
    run(ledger)
    assert len(run(ledger, None, year="2026")[0].files) == 1
    assert len(run(ledger, None, year="2025")[0].files) == 0


def test_reimporting_without_documents_says_so(ledger, capsys):
    assert run_import(ledger.main, [Dated()], None) == 0
    assert "no document directives to reimport from" in capsys.readouterr().out


@pytest.mark.parametrize("period, day", [("2026-Q4", "2026-12-31"), ("2026-H1", "2026-06-30")])
def test_a_file_named_for_a_period_is_dated_by_it_and_keeps_it(ledger, period, day):
    statement(ledger, f"in/{period}.card.csv", ROW)
    run(ledger)
    assert f'{day} document Liabilities:Card "docs/{period}.bank.card.csv"' in stored(ledger, day[5:7])
    assert ledger.flush().empty


def test_without_an_importers_date_the_names_is_used_and_then_the_files(ledger):
    statement(ledger, "in/2026-11-15.a.card.csv", ROW)
    other = statement(ledger, "in/b.card.csv", "2026-11-03,-1.00,Cafe,A2")
    os.utime(other, (1795000000, 1795000000))
    run(ledger, importer=CardCSV())
    assert sorted(ledger.files_under(DOCS)) == [f"{DOCS}/2026-11-15.a.card.csv", f"{DOCS}/2026-11-18.b.card.csv"]


def test_a_file_in_an_older_archive_is_filed_when_reimported(ledger):
    src = statement(ledger, "Liabilities/Card/2026-11-30.nov.card.csv", ROW)
    result, _ = run(ledger, ["."], importer=CardCSV())
    assert not os.path.exists(src) and ledger.exists(f"{DOCS}/2026-11-30.nov.card.csv")


def test_a_file_with_nothing_new_is_still_filed(ledger):
    statement(ledger, "in/nov.card.csv", ROW)
    run(ledger)
    statement(ledger, "in/2026-Q4.card.csv", "2026-11-02,-12.50,Cafe,")
    result, plan = run(ledger)
    assert result.new_entries == [] and plan is not None
    assert ledger.exists(f"{DOCS}/2026-Q4.bank.card.csv")


def test_an_importers_own_document_is_used(ledger):
    statement(ledger, "in/nov.card.csv", ROW)
    result, _ = run(ledger, importer=WritesItsOwn())
    assert result.documents == []
    text = stored(ledger, 12)
    assert text.count(" document ") == 1
    assert '2026-12-01 document Liabilities:Card "docs/2026-12-01.nov.card.csv"\n  period: "2026-11"' in text
    statement(ledger, "in/again.card.csv", ROW)  # the same contents, downloaded again
    result, plan = run(ledger, importer=WritesItsOwn())
    assert plan is None and "already has a copy" in result.not_archived[0][1]


@pytest.mark.parametrize(
    "row, importer, reason",
    [
        ("2026-11-02,-12.50,Cafe,A1", Dated(), "already has a copy"),
        ("2026-11-05,-9.00,Bakery,A3", Dated(), "already exists"),
        ("2026-11-06,-9.00,Bakery,A4", Dated("Liabilities:Other"), "doesn't open"),
    ],
)
def test_what_cant_be_filed_stays_and_is_reported(ledger, row, importer, reason):
    statement(ledger, "in/nov.card.csv", ROW)
    run(ledger)
    src = statement(ledger, "in/more.card.csv", row)
    before = ledger.files_under(DOCS)
    if "Other" in importer.account(src):
        importer.extract = lambda path, existing: []
    result, _ = run(ledger, importer=importer)
    assert os.path.exists(src) and ledger.files_under(DOCS) == before
    assert reason in result.not_archived[0][1]
    assert ledger.load()[1] == [] and ledger.flush().empty


def test_two_new_files_for_one_place(ledger):
    statement(ledger, "in/a.card.csv", ROW)
    statement(ledger, "in/b.card.csv", "2026-11-03,-1.00,Cafe,A2")
    result, _ = run(ledger)
    assert len(result.new_entries) == 2 and len(result.documents) == 1
    assert ledger.files_under("in") == ["in/b.card.csv"]


def test_nothing_moves_in_a_dry_run_or_when_a_file_fails(ledger):
    src = statement(ledger, "in/nov.card.csv", ROW)
    result, plan = run(ledger, dry_run=True)
    assert len(result.archived) == 1 and len(plan.moves) == 1 and os.path.exists(src)
    with pytest.raises(IngestError):
        run(ledger, importer=Broken())
    assert os.path.exists(src) and ledger.files_under("Liabilities") == []


def test_unmanaged_documents_are_recorded_where_they_are(ledger):
    ledger.write("beancount-db.toml", "manage_documents = false\n")
    src = statement(ledger, "in/nov.card.csv", ROW)
    run(ledger)
    assert os.path.exists(src) and 'document Liabilities:Card "../../../in/nov.card.csv"' in stored(ledger, 11)
    with pytest.raises(IngestError, match="archiving would move"):
        run(ledger, archive=True)


def test_the_command_files_documents_once(ledger, capsys):
    statement(ledger, "in/nov.card.csv", ROW)
    assert run_import(ledger.main, [Dated()], [ledger.root]) == 0
    assert "1 document(s) recorded" in capsys.readouterr().out
    assert run_import(ledger.main, [Dated()], [ledger.root]) == 0
    assert "nothing new to import" in capsys.readouterr().out


def test_a_second_download_of_a_period_is_left_for_a_person(ledger):
    """It differs from the one that's filed, if only in when it was made."""
    statement(ledger, "in/2026-Q4.card.csv", ROW)
    run(ledger)
    src = statement(ledger, "in/2026-Q4.card.csv", ROW, "2026-12-02,-3.00,Cafe,A2")
    result, _ = run(ledger)
    assert [e.date for e in result.new_entries] == [date(2026, 12, 2)]  # what's new in it is still imported
    assert os.path.exists(src) and "already exists" in result.not_archived[0][1]


def test_reimporting_keeps_the_ledgers_own_document(ledger):
    # Its date was changed by hand, so the importer's directive for the file differs from it.
    statement(ledger, "in/2026-11.card.csv", ROW)
    run(ledger, importer=WritesItsOwn())
    december = "Liabilities/Card/2026/2026-12.bdb"
    ledger.write(december, ledger.read(december).replace("2026-12-01 document", "2026-12-05 document"))
    result, plan = run(ledger, None, WritesItsOwn())
    assert not result.new_entries and not result.documents and plan is None
    assert ledger.read(december).count(" document ") == 1 and "2026-12-05 document" in ledger.read(december)
