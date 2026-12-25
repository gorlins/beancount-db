"""Importing with beangulp importers: identify, extract, match with the ledger, hooks, and flush."""

import os
from datetime import date
from decimal import Decimal

import pytest
from beancount.core import data
from beancount.core.number import MISSING
from click.testing import CliRunner

from beancount_db import cli
from beancount_db.errors import FlushError, IngestError
from beancount_db.ingest import DUPLICATE, Matcher, StoreIngest, extract_new, import_files

from .conftest import inbox
from .importers import Broken, CardCSV


@pytest.fixture(autouse=True)
def empty_store(ledger):
    ledger.write("db.bdb", "")


def statement(ledger, rel, rows, header="date,amount,payee,fitid"):
    return ledger.write(rel, header + "\n" + "".join(r + "\n" for r in rows))


def run(ledger, sources=None, importers=None, hooks=(), **kw):
    entries, errors, options_map = ledger.load()
    return import_files(
        ledger.store(), entries, options_map, errors, importers or [CardCSV()], sources or [ledger.root], hooks, **kw
    )


def stored(ledger, rel="Liabilities/Card/2026/2026-11.bdb"):
    return ledger.read(rel) if ledger.exists(rel) else ""


def test_import_writes_new_entries_into_the_store(ledger):
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,A1", "2026-11-03,-40.00,Grocer,A2"])
    result, plan = run(ledger)
    assert len(result.new_entries) == 2
    assert plan is not None and "Liabilities/Card/2026/2026-11.bdb" in plan.writes
    text = stored(ledger)
    assert '2026-11-02 * "Cafe"' in text and 'fitid: "A2"' in text
    assert "filename" not in text and "__" not in text
    assert ledger.exists("in/nov.card.csv")  # the source isn't moved or removed


def test_reimporting_is_a_no_op(ledger):
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,A1", "2026-11-03,-40.00,Grocer,A2"])
    run(ledger)
    before = stored(ledger)
    result, plan = run(ledger)
    assert plan is None and result.new_entries == []
    assert result.files[0].duplicates == 2
    assert stored(ledger) == before


def test_every_file_is_offered_to_the_importers(ledger):
    """Which files to import is up to the importers' identify: hidden files and files in the store aren't skipped."""
    statement(ledger, "in/.nov.card.csv", ["2026-11-02,-12.50,Cafe,A1"])
    result, _ = run(ledger)
    assert [e.payee for e in result.new_entries] == ["Cafe"]
    assert any(p.endswith(".bdb") for p in run(ledger)[0].unidentified)


def test_identical_charges_match_one_to_one(ledger):
    """Two identical charges on one day are two transactions; the ledger's one copy matches only one of them."""
    inbox(ledger, '2026-11-02 * "Cafe"\n  Liabilities:Card  -3.00 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-3.00,Cafe,", "2026-11-02,-3.00,Cafe,"])
    result, _ = run(ledger)
    assert len(result.new_entries) == 1
    assert stored(ledger).count('"Cafe"') == 2


def test_a_categorized_transaction_matches_its_bank_side(ledger):
    inbox(ledger, '2026-11-02 * "Cafe"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,"])
    result, plan = run(ledger, fill=False)
    assert result.new_entries == [] and plan is None


def test_only_the_statements_own_account_has_to_match(ledger):
    """The importer's guess for the other leg (here a fee) was edited out of the ledger; it's still the same."""

    class WithFee(CardCSV):
        def extract(self, filepath, existing):
            fee = data.Posting("Expenses:Fees", data.Amount(Decimal("1.00"), "USD"), None, None, None, None)
            return [
                e._replace(postings=[e.postings[0], fee, e.postings[1]]) for e in super().extract(filepath, existing)
            ]

    inbox(ledger, '2026-11-02 * "Cafe"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,", "2026-11-02,-12.60,Cafe,"])
    result, _ = run(ledger, importers=[WithFee()], fill=False)
    assert [e.postings[0].units.number for e in result.new_entries] == [Decimal("-12.60")]


def test_a_self_transfer_still_matches_its_statement_leg(ledger):
    """A predicted other leg in the statement's own account nets to zero, but the statement's leg is still there."""
    inbox(ledger, '2026-11-02 * "Escrow"\n  Liabilities:Card  -12.50 USD\n  Liabilities:Card  12.50 USD\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,12.50,Escrow,"])
    result, plan = run(ledger, fill=False)
    assert result.new_entries == [] and plan is None


def test_float_noise_in_a_balance_isnt_a_conflict(ledger):
    inbox(ledger, "2026-11-10 balance Liabilities:Card  -50.00 USD\n")
    ledger.flush()
    statement(ledger, "in/b.card.csv", ["2026-11-10,,,,-50.000000000000003"], header="date,amount,payee,fitid,balance")
    result, _ = run(ledger)
    assert result.conflicts == []


def ids_on(ledger):
    ledger.write("beancount-db.toml", 'virtual_accounts = ["Assets:Z"]\nimport_id_keys = ["fitid", "plaid_id"]\n')


def test_id_keys_match_across_dates_and_amounts(ledger):
    ids_on(ledger)
    inbox(ledger, '2026-11-01 * "Cafe"\n  fitid: "A1"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n')
    ledger.flush()
    # The bank posted it a day later than the ledger has it, with the tip added.
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-14.50,Cafe,A1"])
    result, plan = run(ledger)
    assert result.new_entries == [] and plan is None


def test_a_different_id_for_the_same_line_is_an_error(ledger):
    """Same date and amount but another id of the same key: which one is right isn't something to guess."""
    ids_on(ledger)
    inbox(ledger, '2026-11-05 * "Cafe"\n  fitid: "B7"\n  Liabilities:Card  -9.00 USD\n  Expenses:Food\n')
    ledger.flush()
    before = stored(ledger)
    statement(ledger, "in/nov.card.csv", ["2026-11-05,-9.00,Cafe,B8", "2026-11-06,-1.00,Deli,D1"])
    with pytest.raises(IngestError, match="failed"):
        run(ledger)
    assert stored(ledger) == before
    result, _ = run(ledger, keep_going=True)
    assert result.new_entries == [] and "fitid B8 from the source, B7 in the ledger" in result.failed[0][1]


def test_ids_from_another_source_are_added_beside_the_ledgers(ledger):
    """A second source with its own kind of id (here a sync's plaid_id) adds it; the ledger's fitid stays."""
    ids_on(ledger)
    inbox(ledger, '2026-11-05 * "Cafe"\n  fitid: "B7"\n  Liabilities:Card  -9.00 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/sync.card.csv", ["2026-11-05,-9.00,Cafe,,p-1"], header="date,amount,payee,fitid,plaid_id")
    run(ledger)
    text = stored(ledger)
    assert 'fitid: "B7"' in text and 'plaid_id: "p-1"' in text
    # Each id now matches on its own, whatever the date.
    statement(ledger, "in/sync.card.csv", ["2026-11-07,-9.00,Cafe,,p-1"], header="date,amount,payee,fitid,plaid_id")
    result, plan = run(ledger)
    assert result.new_entries == [] and plan is None


def test_ids_on_postings_match_each_side_of_a_transfer(ledger):
    """A transfer has a line on two statements; each line's id is on its own posting."""
    ids_on(ledger)
    inbox(
        ledger,
        '2026-11-05 * "Payment"\n  Assets:Checking  -100.00 USD\n    fitid: "K1"\n'
        '  Liabilities:Card  100.00 USD\n    fitid: "C1"\n',
    )
    ledger.flush()
    statement(ledger, "in/a.card.csv", ["2026-11-06,100.00,Payment,C1"])
    statement(ledger, "in/a.chk.csv", ["2026-11-04,-100.00,Payment,K1"])
    result, plan = run(ledger, importers=[CardCSV(), CardCSV("Assets:Checking", "chk")])
    assert result.new_entries == [] and plan is None


def test_a_transfer_imported_from_both_sides_in_one_run_is_added_once(ledger):
    """The first statement's new transfer isn't booked yet, so its other leg has no amount; matching fills it in."""

    class Payments(CardCSV):
        category = "Liabilities:Card"

    statement(ledger, "in/a.chk.csv", ["2026-11-05,-100.00,Payment,"])
    statement(ledger, "in/a.card.csv", ["2026-11-05,100.00,Payment,"])
    card = CardCSV()
    card.category = "Assets:Checking"
    result, _ = run(ledger, importers=[card, Payments("Assets:Checking", "chk")])
    assert len(result.new_entries) == 1
    assert sorted(f.duplicates for f in result.files) == [0, 1]
    assert not ledger.load()[1]


def test_ids_filled_into_a_transfer_go_on_its_postings(ledger):
    """On a transfer a transaction-level id would be ambiguous, so each statement's id goes on its own posting."""
    ids_on(ledger)
    inbox(ledger, '2026-11-05 * "Payment"\n  id: "t"\n  Assets:Checking  -100.00 USD\n  Liabilities:Card  100.00 USD\n')
    ledger.flush()
    statement(ledger, "in/a.card.csv", ["2026-11-05,100.00,Payment,C1"])
    statement(ledger, "in/a.chk.csv", ["2026-11-05,-100.00,Payment,K1"])
    importers = [CardCSV(), CardCSV("Assets:Checking", "chk")]
    run(ledger, importers=importers)
    entries, _, _ = ledger.load()
    (txn,) = [e for e in entries if isinstance(e, data.Transaction)]
    assert "fitid" not in txn.meta
    assert {p.account: p.meta.get("fitid") for p in txn.postings} == {"Assets:Checking": "K1", "Liabilities:Card": "C1"}
    result, plan = run(ledger, importers=importers)
    assert result.new_entries == [] and plan is None


def test_several_statement_lines_match_one_transaction(ledger):
    """A loan statement lists principal and escrow as two lines of one payment; the ledger has one transaction."""
    inbox(
        ledger,
        '2026-11-05 * "Loan payment"\n  Liabilities:Card  -800.00 USD\n  Liabilities:Card  -200.00 USD\n'
        "  Expenses:Food  1000.00 USD\n",
    )
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-05,-800.00,Principal,", "2026-11-05,-200.00,Escrow,"])
    result, plan = run(ledger)
    assert result.new_entries == [] and plan is None
    # A third line the ledger's transaction doesn't have is new.
    statement(ledger, "in/nov.card.csv", ["2026-11-05,-800.00,P,", "2026-11-05,-200.00,E,", "2026-11-05,-200.00,X,"])
    result, _ = run(ledger)
    assert [e.payee for e in result.new_entries] == ["X"]


def test_id_matches_come_before_matches_by_postings(ledger):
    """Two look-alike charges in a statement: the one whose id the ledger has is the old one, whatever the order."""
    ids_on(ledger)
    inbox(ledger, '2026-11-05 * "Cafe"\n  fitid: "B7"\n  Liabilities:Card  -9.00 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-05,-9.00,Cafe,B8", "2026-11-05,-9.00,Cafe,B7"])
    result, _ = run(ledger)
    assert [e.meta["fitid"] for e in result.new_entries] == ["B8"]


def test_an_id_only_counts_within_the_statements_account(ledger):
    ids_on(ledger)
    inbox(ledger, '2026-11-01 * "Rent"\n  fitid: "7"\n  Assets:Checking  -900.00 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,7"])
    result, _ = run(ledger)
    assert [e.payee for e in result.new_entries] == ["Cafe"]


def test_matched_entries_gain_missing_metadata_but_keep_their_own(ledger):
    inbox(ledger, '2026-11-02 * "Cafe"\n  id: "t1"\n  fitid: "A1"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,ZZ,p-123"], header="date,amount,payee,fitid,plaid_id")
    result, _ = run(ledger)
    assert result.new_entries == [] and len(result.replacements) == 1
    text = stored(ledger)
    assert 'plaid_id: "p-123"' in text and 'fitid: "A1"' in text and "ZZ" not in text
    assert result.files[0].filled == 1


def test_a_hand_edited_transaction_comes_back_as_the_statement_has_it(ledger):
    """The ledger splits the statement's one line in two; the statement's line is true to the source, so it's new,
    and the ledger's own transactions are left exactly as they are."""
    inbox(
        ledger,
        '2026-11-02 * "Loan" "principal"\n  id: "p"\n  Liabilities:Card  -80.00 USD\n  Expenses:Food\n\n'
        '2026-11-02 * "Loan" "interest"\n  id: "i"\n  Liabilities:Card  -20.00 USD\n  Expenses:Fees\n',
    )
    ledger.flush()
    before = stored(ledger)
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-100.00,Loan,"])
    result, _ = run(ledger)
    assert [e.postings[0].units.number for e in result.new_entries] == [Decimal("-100.00")]
    after = stored(ledger)
    for block in before.split("\n\n")[1:]:
        assert block.strip() in after


def test_a_new_metadata_key_converges_onto_a_matched_transaction(ledger):
    """An improved importer adds a key; reimporting puts it on the existing transaction and changes nothing else."""
    inbox(ledger, '2026-11-02 * "Cafe" "as typed"\n  id: "t1"\n  Liabilities:Card  -12.50 USD\n  Expenses:Fees\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,A1"])
    run(ledger)
    text = stored(ledger)
    assert 'fitid: "A1"' in text and '"as typed"' in text and "Expenses:Fees" in text and "Expenses:Food" not in text


def test_fill_metadata_can_be_turned_off(ledger):
    inbox(ledger, '2026-11-02 * "Cafe"\n  id: "t1"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,A1"])
    _, plan = run(ledger, fill=False)
    assert plan is None and "fitid" not in stored(ledger)


def test_overlapping_statements_import_each_transaction_once(ledger):
    statement(ledger, "in/a.card.csv", ["2026-11-02,-12.50,Cafe,", "2026-11-03,-40.00,Grocer,"])
    statement(ledger, "in/b.card.csv", ["2026-11-03,-40.00,Grocer,", "2026-11-04,-7.00,Deli,"])
    result, _ = run(ledger)
    assert sorted(e.payee for e in result.new_entries) == ["Cafe", "Deli", "Grocer"]


def test_overlapping_statements_each_match_the_ledgers_copy(ledger):
    """A monthly statement and a sync file that both have a charge the ledger has once add nothing."""
    inbox(ledger, '2026-11-03 * "Grocer"\n  Liabilities:Card  -40.00 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/a.card.csv", ["2026-11-03,-40.00,Grocer,"])
    statement(ledger, "in/b.card.csv", ["2026-11-03,-40.00,Grocer,"])
    result, plan = run(ledger)
    assert result.new_entries == [] and plan is None


def test_the_ledgers_balance_wins_and_a_conflict_is_reported(ledger):
    inbox(ledger, "2026-11-10 balance Liabilities:Card  -50.00 USD\n")
    ledger.flush()
    statement(ledger, "in/b.card.csv", ["2026-11-10,,,,-52.00"], header="date,amount,payee,fitid,balance")
    result, plan = run(ledger)
    assert plan is None and result.new_entries == []
    assert result.conflicts and "-50.00 USD" in result.conflicts[0]


def test_hooks_see_marked_duplicates_and_only_new_entries_are_stored(ledger):
    inbox(ledger, '2026-11-02 * "Cafe"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,", "2026-11-03,-40.00,Grocer,"])
    seen = []

    def categorize(extracted, existing):
        out = []
        for path, entries, account, importer in extracted:
            new = []
            for e in entries:
                seen.append((e.payee, bool(e.meta.get(DUPLICATE))))
                if isinstance(e, data.Transaction) and not e.meta.get(DUPLICATE):
                    e = e._replace(
                        postings=e.postings[:1] + [data.Posting("Expenses:Fees", None, None, None, None, None)]
                    )
                new.append(e)
            out.append((path, new, account, importer))
        return out

    run(ledger, hooks=[categorize])
    assert sorted(seen) == [("Cafe", True), ("Grocer", False)]
    text = stored(ledger)
    grocer = text[text.index('"Grocer"') :]
    assert "Expenses:Fees" in grocer and "Expenses:Fees" not in text[: text.index('"Grocer"')]


def test_a_failing_file_stops_the_import(ledger):
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,"])
    statement(ledger, "in/bad.chk.csv", ["2026-11-02,-1.00,X,"])
    importers = [CardCSV(), Broken("Assets:Checking", "chk")]
    with pytest.raises(IngestError, match="nothing was written"):
        run(ledger, importers=importers)
    assert stored(ledger) == ""
    result, _ = run(ledger, importers=importers, keep_going=True)
    assert len(result.failed) == 1 and len(result.new_entries) == 1 and stored(ledger)


def test_account_and_year_filters(ledger):
    statement(ledger, "in/2026-11.card.csv", ["2026-11-02,-12.50,Cafe,"])
    statement(ledger, "in/2025-11.card.csv", ["2025-11-02,-1.00,Old,"])
    statement(ledger, "in/2026-11.chk.csv", ["2026-11-02,-2.00,Rent,"])
    importers = [CardCSV(), CardCSV("Assets:Checking", "chk")]
    result, _ = run(ledger, importers=importers, year="2026", account="Liabilities")
    assert [e.payee for e in result.new_entries] == ["Cafe"]
    reasons = {os.path.basename(p): why for p, why in result.skipped}
    assert reasons == {"2026-11.chk.csv": "Assets:Checking isn't under Liabilities"}


def test_an_importers_own_deduplicate_is_used(ledger):
    class Everything(CardCSV):
        def deduplicate(self, entries, existing):
            for e in entries:
                e.meta[DUPLICATE] = True

    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,"])
    result, plan = run(ledger, importers=[Everything()])
    assert result.new_entries == [] and plan is None


def test_new_entries_that_dont_balance_are_refused(ledger):
    class OneLeg(CardCSV):
        def extract(self, filepath, existing):
            return [e._replace(postings=e.postings[:1]) for e in super().extract(filepath, existing)]

    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,"])
    with pytest.raises(FlushError, match="don't balance"):
        run(ledger, importers=[OneLeg()])
    assert stored(ledger) == ""


def test_dry_run_writes_nothing(ledger):
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,"])
    _, plan = run(ledger, dry_run=True)
    assert plan.writes and stored(ledger) == ""


def test_extract_changes_no_existing_entry(ledger):
    inbox(ledger, '2026-11-02 * "Cafe"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n')
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,A1"])
    entries, _, _ = ledger.load()
    metas = [dict(e.meta) for e in entries]
    extract_new([CardCSV()], [ledger.root], entries)
    assert [dict(e.meta) for e in entries] == metas


def test_matcher_matches_lots_by_net_units():
    """Booking splits a sale across lots; the statement's one posting still matches their sum."""
    meta = data.new_metadata("x", 1)

    def lot(n, cost):
        return data.Posting("Assets:Broker:VTI", data.Amount(Decimal(n), "VTI"), cost, None, None, None)

    booked = data.Transaction(
        meta,
        date(2026, 1, 2),
        "*",
        None,
        "Sell",
        frozenset(),
        frozenset(),
        [
            lot("-2", data.Cost(Decimal(10), "USD", date(2024, 1, 2), None)),
            lot("-3", data.Cost(Decimal(12), "USD", date(2025, 1, 2), None)),
        ],
    )
    spec = data.CostSpec(MISSING, None, "USD", None, None, False)
    new = booked._replace(meta=dict(meta), postings=[lot("-5", spec)])
    assert Matcher([booked]).match(new, "Assets:Broker") is booked
    assert Matcher([booked]).match(new._replace(postings=[lot("-4", spec)]), "Assets:Broker") is None


SCRIPT = """\
import sys
sys.path.insert(0, {tests!r})
from importers import CardCSV
from beancount_db.ingest import StoreIngest

INGEST = StoreIngest([CardCSV()])

if __name__ == "__main__":
    INGEST()
"""


def test_cli_import_with_an_ingest_script(ledger, capsys):
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,"])
    script = ledger.write("import.py", SCRIPT.format(tests=os.path.dirname(__file__)))
    status = cli.main(
        ["import", ledger.main, "--ingest", f"{script}:INGEST", "--source", os.path.join(ledger.root, "in")]
    )
    assert status == 0
    assert '"Cafe"' in stored(ledger)
    assert "1 new entries" in capsys.readouterr().out


def test_cli_warns_about_balances_the_import_breaks(ledger, capsys):
    inbox(
        ledger,
        '2026-11-02 * "Cafe"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n\n'
        "2026-11-10 balance Liabilities:Card  -12.50 USD\n",
    )
    ledger.flush()
    assert not ledger.load()[1]
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,", "2026-11-03,-1.00,Deli,"])
    script = ledger.write("import.py", SCRIPT.format(tests=os.path.dirname(__file__)))
    status = cli.main(
        ["import", ledger.main, "--ingest", f"{script}:INGEST", "--source", os.path.join(ledger.root, "in")]
    )
    assert status == 0
    out = capsys.readouterr().out
    assert "1 load error(s) it didn't have before" in out and "BalanceError" in out


def test_import_reports_a_second_balance_failure_on_the_same_day(ledger, capsys):
    inbox(
        ledger,
        '2026-11-02 * "Cafe"\n  Liabilities:Card  -12.50 USD\n  Expenses:Food\n\n'
        "2026-11-10 balance Liabilities:Card  -20.00 USD\n"
        "2026-11-10 balance Liabilities:Card  -12.50 USD\n",
    )
    ledger.flush()
    assert len(ledger.load()[1]) == 1  # the -20.00 balance already fails
    statement(ledger, "in/nov.card.csv", ["2026-11-03,-1.00,Deli,"])
    script = ledger.write("import.py", SCRIPT.format(tests=os.path.dirname(__file__)))
    status = cli.main(
        ["import", ledger.main, "--ingest", f"{script}:INGEST", "--source", os.path.join(ledger.root, "in")]
    )
    assert status == 0
    out = capsys.readouterr().out
    # The -12.50 balance passed before and fails now, on the same day and account as the failure that was there.
    # The -20.00 balance's message changes with the new computed amount, so it's reported too.
    assert "2 load error(s) it didn't have before" in out


def test_ingest_subclass_adds_an_import_command(ledger):
    statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,"])
    ingest = StoreIngest([CardCSV()])
    runner = CliRunner()
    result = runner.invoke(ingest.cli, ["import", "--ledger", ledger.main, os.path.join(ledger.root, "in")])
    assert result.exit_code == 0, result.output
    assert '"Cafe"' in stored(ledger)
    statement(ledger, "in/dec.card.csv", ["2026-12-02,-3.00,Deli,"])
    result = runner.invoke(
        StoreIngest([CardCSV()], ledger=ledger.main).cli, ["import", os.path.join(ledger.root, "in")]
    )
    assert result.exit_code == 0, result.output
    assert '"Deli"' in ledger.read("Liabilities/Card/2026/2026-12.bdb")
    # beangulp's own commands are still there.
    assert {"extract", "identify", "archive", "import"} <= set(ingest.cli.commands)


def test_archive_moves_imported_files_and_reimports_from_the_archive(ledger):
    src = statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,A1"])
    archive = os.path.join(ledger.root, "archive")
    result, _ = run(ledger, sources=[os.path.join(ledger.root, "in")], archive=True, archive_root=archive)
    ((_, dest),) = result.archived
    assert not os.path.exists(src)
    assert os.path.dirname(os.path.join(os.getcwd(), dest)) == os.path.join(archive, "Liabilities", "Card")
    # The archive root is the default source, and a file already in place stays there.
    entries, errors, options_map = ledger.load()
    result, plan = import_files(
        ledger.store(), entries, options_map, errors, [CardCSV()], archive=True, archive_root=archive
    )
    assert plan is None and result.files[0].duplicates == 1 and result.archived == [] and result.not_archived == []


def test_archive_does_nothing_in_a_dry_run_or_when_a_file_fails(ledger):
    src = statement(ledger, "in/nov.card.csv", ["2026-11-02,-12.50,Cafe,A1"])
    archive = os.path.join(ledger.root, "archive")
    result, _ = run(ledger, archive=True, archive_root=archive, dry_run=True)
    assert len(result.archived) == 1 and os.path.exists(src)
    statement(ledger, "in/bad.chk.csv", ["2026-11-02,-1.00,X,"])
    with pytest.raises(IngestError):
        run(ledger, importers=[CardCSV(), Broken("Assets:Checking", "chk")], archive=True, archive_root=archive)
    assert os.path.exists(src)


def test_a_look_alike_without_an_id_is_preferred_to_one_with_another_id(ledger):
    """Two identical charges in the ledger, one with an id from an earlier download and one without: a new line with
    a third id is the one without, not an id conflict."""
    ids_on(ledger)
    inbox(
        ledger,
        '2026-11-05 * "Cafe"\n  fitid: "X1"\n  Liabilities:Card  -3.00 USD\n  Expenses:Food\n\n'
        '2026-11-05 * "Cafe"\n  Liabilities:Card  -3.00 USD\n  Expenses:Food\n',
    )
    ledger.flush()
    statement(ledger, "in/nov.card.csv", ["2026-11-05,-3.00,Cafe,Y2"])
    result, _ = run(ledger)
    assert result.new_entries == [] and result.failed == []
    assert 'fitid: "X1"' in stored(ledger) and 'fitid: "Y2"' in stored(ledger)
