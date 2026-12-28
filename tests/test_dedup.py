"""Each rule in docs/deduplication.md, for a true duplicate (dropped) and for each look-alike (kept or an error)."""

import pytest

from beancount_db.store import FlushError

from .conftest import inbox


def flush_inbox(ledger, text, config=None):
    if config is not None:
        ledger.write("beancount-db.toml", 'virtual_accounts = ["Assets:Z"]\n' + config)
    inbox(ledger, text)
    return ledger.flush()


# Transactions


def test_identical_transactions_without_ids_are_both_kept(ledger):
    charge = '2026-11-02 * "Cafe"\n  Liabilities:Card  -4.50 USD\n  Expenses:Food\n\n'
    plan = flush_inbox(ledger, charge * 2)
    assert not plan.dropped
    assert ledger.read("Liabilities/Card/2026/2026-11.bdb").count('"Cafe"') == 2


def test_transactions_sharing_an_id_fail_even_with_duplicates_kept(ledger):
    charge = '2026-11-02 * "Cafe"\n  id: "same"\n  Liabilities:Card  -4.50 USD\n  Expenses:Food\n\n'
    with pytest.raises(FlushError, match="share id"):
        flush_inbox(ledger, charge * 2, "drop_duplicates = false\n")


# Balances


@pytest.mark.parametrize(
    "second, outcome",
    [
        ("2026-10-01 balance Assets:Checking  0.00 USD", "dropped"),  # equal Decimals
        ("2026-10-01 balance Assets:Checking  0 ~ 0.01 USD", "conflict"),  # a different tolerance
        ("2026-10-01 balance Assets:Checking  5 USD", "conflict"),
        ("2026-10-02 balance Assets:Checking  5 USD", "kept"),  # another day
        ("2026-10-01 balance Assets:Savings  5 USD", "kept"),  # another account
    ],
)
def test_balances(ledger, second, outcome):
    text = f"2026-10-01 balance Assets:Checking  0 USD\n{second}\n"
    if outcome == "conflict":
        with pytest.raises(FlushError, match="[Bb]alance"):
            flush_inbox(ledger, text)
        return
    plan = flush_inbox(ledger, text)
    assert len(plan.dropped) == (outcome == "dropped")


def test_balances_with_different_metadata_fail(ledger):
    with pytest.raises(FlushError, match="differs in metadata 'source'"):
        flush_inbox(
            ledger,
            '2026-10-01 balance Assets:Checking  0 USD\n  source: "a"\n'
            '2026-10-01 balance Assets:Checking  0 USD\n  source: "b"\n',
        )


def test_balances_differing_only_in_provenance_merge(ledger):
    # Edge case 1: provenance keys may differ; the first in canonical order wins (here the earlier time), and other
    # keys are merged in.
    plan = flush_inbox(
        ledger,
        '2026-10-01 balance Assets:Checking  0 USD\n  dtasof: "2026-10-01T09:00"\n  memo: "x"\n'
        '2026-10-01 balance Assets:Checking  0 USD\n  dtasof: "2026-10-01T08:00"\n  extra: "y"\n',
        'provenance_keys = ["dtasof"]\n',
    )
    assert len(plan.dropped) == 1
    text = ledger.read("Assets/Checking/account.bdb")
    assert text.count("balance") == 1
    assert 'dtasof: "2026-10-01T08:00:00"' in text and "09:00" not in text
    assert 'memo: "x"' in text and 'extra: "y"' in text


def test_snapshots_taken_at_different_times_with_different_amounts_fail(ledger):
    # Edge case 3: both assert the start of the day, so they can't both be true.
    with pytest.raises(FlushError, match="[Bb]alance"):
        flush_inbox(
            ledger,
            '2026-10-01 balance Assets:Checking  0 USD\n  dtasof: "2026-10-01T08:00"\n'
            '2026-10-01 balance Assets:Checking  7 USD\n  dtasof: "2026-10-01T17:00"\n',
            'provenance_keys = ["dtasof"]\n',
        )


# Notes


@pytest.mark.parametrize(
    "second, dropped",
    [
        ('2026-10-01 note Assets:Checking "Called the bank"', 1),
        ('2026-10-01 note Assets:Checking "Called the bank again"', 0),
        ('2026-10-02 note Assets:Checking "Called the bank"', 0),
    ],
)
def test_notes(ledger, second, dropped):
    plan = flush_inbox(ledger, f'2026-10-01 note Assets:Checking "Called the bank"\n{second}\n')
    assert len(plan.dropped) == dropped
    assert ledger.read("Assets/Checking/account.bdb").count(" note ") == 2 - dropped


# Documents


def test_documents_with_the_same_contents_are_one_document(ledger, tmp_path_factory):
    downloads = tmp_path_factory.mktemp("downloads")
    (downloads / "statement.pdf").write_bytes(b"same")
    (downloads / "statement-copy.pdf").write_bytes(b"same")
    plan = flush_inbox(
        ledger,
        f'2026-11-30 document Assets:Checking "{downloads / "statement.pdf"}"\n'
        f'2026-11-30 document Assets:Checking "{downloads / "statement-copy.pdf"}"\n',
    )
    assert len(plan.dropped) == 1
    text = ledger.read("Assets/Checking/2026/2026-11.bdb")
    assert text.count(" document ") == 1
    # Only the kept document's file moves into the store; the duplicate's file is left where it was.
    assert len(ledger.files_under("Assets/Checking/2026/docs")) == 1
    assert len(list(downloads.iterdir())) == 1
    assert ledger.flush().empty


def test_documents_with_different_contents_are_both_kept(ledger, tmp_path_factory):
    downloads = tmp_path_factory.mktemp("downloads")
    (downloads / "statement.pdf").write_bytes(b"one")
    (downloads / "letter.pdf").write_bytes(b"two")
    plan = flush_inbox(
        ledger,
        f'2026-11-30 document Assets:Checking "{downloads / "statement.pdf"}"\n'
        f'2026-11-30 document Assets:Checking "{downloads / "letter.pdf"}"\n',
    )
    assert not plan.dropped
    assert ledger.read("Assets/Checking/2026/2026-11.bdb").count(" document ") == 2


# Prices


@pytest.mark.parametrize(
    "second, dropped",
    [
        ("2026-10-01 price VTI  250.00 USD", 1),
        ("2026-10-01 price VTI  251.00 USD", 0),  # edge case 2: a second source or a revised close is kept
        ("2026-10-02 price VTI  250.00 USD", 0),
    ],
)
def test_prices(ledger, second, dropped):
    plan = flush_inbox(ledger, f"2026-10-01 price VTI  250.00 USD\n{second}\n")
    assert len(plan.dropped) == dropped
    assert ledger.read("prices/VTI/2026.VTI.bdb").count(" price ") == 2 - dropped


# With drop_duplicates off


def test_duplicates_are_kept_when_dropping_is_off(ledger):
    plan = flush_inbox(
        ledger,
        "2026-10-01 balance Assets:Checking  0 USD\n2026-10-01 balance Assets:Checking  0 USD\n"
        "2026-10-01 price VTI  250.00 USD\n2026-10-01 price VTI  250.00 USD\n",
        "drop_duplicates = false\n",
    )
    assert not plan.dropped
    assert ledger.read("Assets/Checking/account.bdb").count("balance") == 2
    assert ledger.flush().empty
