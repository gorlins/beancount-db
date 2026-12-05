from beancount.parser import parser

from beancount_db import cli
from beancount_db.sign import diff, signature

from .conftest import inbox

BASE = """\
2026-01-01 * "Shop" "Groceries" #food ^r1
  memo: "weekly"
  Liabilities:Card   -1.50 USD
  Expenses:Food       1.50 USD

2026-01-02 balance Liabilities:Card  -1.50 USD
"""


def sig(text):
    entries, errors, _ = parser.parse_string(text)
    assert not errors
    return signature(entries)


def test_ignores_where_and_how_entries_are_written():
    moved = """\


2026-01-02 balance Liabilities:Card  -1.5 USD

2026-01-01 * "Shop" "Groceries" ^r1 #food
  memo: "weekly"
  Expenses:Food                 1.5 USD
  Liabilities:Card             -1.5000 USD
"""
    assert sig(BASE) == sig(moved)


def test_notices_changes_in_meaning():
    for old, new in [
        ('memo: "weekly"', 'memo: "monthly"'),
        ('"Groceries"', '"Grocery"'),
        ("#food", "#food #extra"),
        ("-1.50 USD\n  Expenses", "-1.51 USD\n  Expenses"),
        ("2026-01-02 balance", "2026-01-03 balance"),
    ]:
        changed = BASE.replace(old, new, 1)
        if "-1.51" in changed:
            changed = changed.replace("Expenses:Food       1.50", "Expenses:Food       1.51")
        assert sig(BASE) != sig(changed), (old, new)
    assert sig(BASE) != sig(BASE + '\n2026-01-03 note Liabilities:Card "hi"\n')


def test_diff_names_the_changed_entries():
    a, _, _ = parser.parse_string(BASE)
    b, _, _ = parser.parse_string(BASE.replace('"weekly"', '"monthly"'))
    gone, new = diff(a, b)
    assert [type(e).__name__ for e in gone] == ["Transaction"] and gone[0].meta["memo"] == "weekly"
    assert new[0].meta["memo"] == "monthly"


def test_compact_keeps_the_signature_and_flush_reports_ids(ledger, capsys):
    months = "".join(
        f"""
2019-{m:02d}-01 * "Fee"
  Liabilities:Card   -1 USD
  Expenses:Fees
"""
        for m in range(1, 13)
    )
    inbox(ledger, months)
    # The first flush assigns ids, which is a real change.
    assert cli.main(["flush", ledger.main, "--sign"]) == 0
    assert "signature changed" in capsys.readouterr().out
    assert cli.main(["compact", ledger.main, "--as-of", "2026-11-22", "--sign"]) == 0
    out = capsys.readouterr().out
    assert "→ 2019" in out and "signature unchanged" in out
    assert ledger.exists("Liabilities/Card/2019/2019.bdb")


def test_compact_on_a_non_canonical_store_exits_with_an_error(ledger, capsys):
    inbox(ledger, '2019-01-01 * "Fee"\n  Liabilities:Card   -1 USD\n  Expenses:Fees\n')
    assert cli.main(["compact", ledger.main, "--as-of", "2026-11-22"]) == 2
    assert "run flush first" in capsys.readouterr().err


def test_documents_are_signed_by_their_contents(tmp_path):
    for name, body in [("a.pdf", b"one"), ("b.pdf", b"one"), ("c.pdf", b"two")]:
        (tmp_path / name).write_bytes(body)

    def doc(name):
        return sig(f'2026-01-01 open Assets:Cash\n2026-01-02 document Assets:Cash "{tmp_path / name}"\n')

    assert doc("a.pdf") == doc("b.pdf") != doc("c.pdf")


def test_only_compact_and_split_sign_by_default(ledger, capsys):
    inbox(ledger, "".join(f'2019-{m:02d}-01 * "Fee"\n  Liabilities:Card   -1 USD\n  Expenses:Fees\n\n' for m in (1, 2)))
    assert cli.main(["flush", ledger.main]) == 0
    assert "signature" not in capsys.readouterr().out
    assert cli.main(["compact", ledger.main, "--as-of", "2026-11-22"]) == 0
    assert "signature unchanged" in capsys.readouterr().out
    assert cli.main(["split", ledger.main, "--no-sign"]) == 0
    assert "signature" not in capsys.readouterr().out
