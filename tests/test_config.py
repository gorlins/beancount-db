import os

import pytest

from beancount_db import cli
from beancount_db.config import Config, settings
from beancount_db.errors import ConfigError

from .conftest import inbox

BASE = 'virtual_accounts = ["Assets:Z"]\n'


def configure(ledger, text):
    ledger.write("beancount-db.toml", BASE + text)


def flushed(ledger, text, rel):
    inbox(ledger, text)
    ledger.flush()
    out = ledger.read(rel)
    assert ledger.flush().empty  # every switch setting is stable
    return out


# ---------------------------------------------------------------------------------------------------------------------
# Loading and profiles


def test_invalid_values_are_rejected(tmp_path):
    path = tmp_path / "beancount-db.toml"
    for text, message in [
        ('elision = "sometimes"\n', "elision must be one of"),
        ('assign_ids = "no"\n', "must be true or false"),
        ("currency_column = true\n", "whole number"),
        ("colour = 1\n", "unknown settings"),
        ("elision = \n", "Invalid"),
    ]:
        path.write_text(text)
        with pytest.raises(ConfigError, match=message):
            Config.load(path)


def test_profiles_round_trip_and_keep_ledger_settings(tmp_path):
    base = Config(virtual_accounts=("Assets:Z",), precision={"USD": 2}, posting_order="as-written")
    for config in (Config.standard(base), Config.least_disruptive(base)):
        path = tmp_path / "beancount-db.toml"
        path.write_text(config.to_toml("test"))
        assert Config.load(path) == config
        assert config.virtual_accounts == ("Assets:Z",) and config.precision == {"USD": 2}
    assert Config.standard(base).posting_order == "canonical"
    gentle = Config.least_disruptive(base)
    assert gentle.tags_and_links == "header" and not gentle.assign_ids and gentle.elision == "as-written"


def test_every_setting_is_documented():
    for f in settings():
        assert f.metadata.get("doc"), f.name
    text = Config().to_toml("test")
    for f in settings():
        assert f"\n{f.name} = " in text
    with open(os.path.join(os.path.dirname(__file__), "..", "docs", "configuration.md")) as doc:
        documented = doc.read()
    for f in settings():
        assert f"`{f.name}`" in documented, f"{f.name} is missing from docs/configuration.md"


def test_cli_prints_and_writes_profiles(ledger, capsys):
    configure(ledger, 'provenance_keys = ["dtasof"]\n')
    assert cli.main(["config", "--least-disruptive", "--root", ledger.root]) == 0
    printed = capsys.readouterr().out
    assert 'tags_and_links = "header"' in printed and 'provenance_keys = ["dtasof"]' in printed
    assert cli.main(["config", "--standard", "--root", ledger.root, "--write"]) == 0
    config = Config.load(os.path.join(ledger.root, "beancount-db.toml"))
    assert config == Config.standard(Config(virtual_accounts=("Assets:Z",), provenance_keys=("dtasof",)))


# ---------------------------------------------------------------------------------------------------------------------
# Each switch

TAGGED = """\
2026-11-02 * "Grocer   Inc" "Weekly    shop" #vacation ^receipt-4411
  zeta: "last"
  alpha: "first"
  Expenses:Food                 84.12 USD
  Liabilities:Card
"""


def test_tags_and_links_on_the_header(ledger):
    configure(ledger, 'tags_and_links = "header"\n')
    text = flushed(ledger, TAGGED, "Liabilities/Card/2026/2026-11.bdb")
    assert '"Weekly shop" #vacation ^receipt-4411\n' in text
    assert "\n  #vacation" not in text


def test_text_metadata_order_and_ids_as_written(ledger):
    configure(ledger, "assign_ids = false\nclean_text = false\nsort_metadata = false\n")
    text = flushed(ledger, TAGGED, "Liabilities/Card/2026/2026-11.bdb")
    assert '"Grocer   Inc" "Weekly    shop"' in text
    assert text.index("zeta:") < text.index("alpha:")
    assert "id:" not in text


def test_posting_order_and_elision_as_written(ledger):
    configure(ledger, 'posting_order = "as-written"\nelision = "as-written"\n')
    text = flushed(ledger, TAGGED, "Liabilities/Card/2026/2026-11.bdb")
    lines = text.rstrip().splitlines()
    assert lines[-2].startswith("  Expenses:Food") and lines[-2].endswith("84.12 USD")
    assert lines[-1] == "  Liabilities:Card"  # still left out, as written


def test_cost_form_and_padding_as_written(ledger):
    configure(ledger, 'cost_form = "as-written"\npad_precision = false\n')
    text = flushed(
        ledger,
        """\
2026-01-06 * "Buy"
  Assets:Broker:VTI   10 VTI {{1000 USD}}
  Assets:Broker      -1000 USD

2026-01-07 * "Coffee"
  Assets:Checking   -4.50 USD
  Expenses:Food
""",
        "Assets/Broker/2026/2026-01.bdb",
    )
    assert "10 VTI {{1000 USD}}" in text and "-1000 USD" in text


@pytest.mark.parametrize("cost_form", ["total", "as-written"])
def test_pegged_numbers_get_the_currency_precision_without_padding(ledger, cost_form):
    # Beancount divides a price's total by the units, and 1000.00 / 1000.000000 is a bare 1. The 1 was never written,
    # so it takes the currency's precision even with padding off.
    configure(ledger, f'cost_form = "{cost_form}"\npad_precision = false\n')
    text = flushed(
        ledger,
        """\
2026-01-05 * "Sweep in"
  Assets:Broker:MMF   1000.000000 MMF {1 USD}
  Assets:Broker      -1000.00 USD

2026-01-06 * "Sweep out"
  Assets:Broker:MMF   -1000.000000 MMF {} @@ 1000.00 USD
  Assets:Broker        1000.00 USD
""",
        "Assets/Broker/2026/2026-01.bdb",
    )
    assert "1000.000000 MMF {1.00 USD}" in text
    assert "-1000.000000 MMF {} @ 1.00 USD" in text
    assert " 1 USD" not in text
    assert ledger.flush().empty


def test_documents_left_in_place(ledger, tmp_path_factory):
    outside = tmp_path_factory.mktemp("downloads") / "statement.pdf"
    outside.write_bytes(b"%PDF")
    configure(ledger, "manage_documents = false\n")
    text = flushed(ledger, f'2026-11-30 document Assets:Checking "{outside}"\n', "Assets/Checking/2026/2026-11.bdb")
    assert outside.exists()
    assert f'"{os.path.relpath(outside, os.path.join(ledger.root, "Assets/Checking/2026"))}"' in text


def test_document_directives_in_the_account_file(ledger):
    configure(ledger, 'document_directives = "account-file"\n')
    ledger.write("Assets/Checking/2026/docs/2026-Q3.statement.pdf", "q3")
    ledger.write("db.bdb", "")
    ledger.flush()
    assert '"2026/docs/2026-Q3.statement.pdf"' in ledger.read("Assets/Checking/account.bdb")
    assert not ledger.exists("Assets/Checking/2026/2026-09.bdb")
    configure(ledger, "")  # and turning it back moves them
    ledger.flush()
    assert '"docs/2026-Q3.statement.pdf"' in ledger.read("Assets/Checking/2026/2026-09.bdb")
    assert not ledger.exists("Assets/Checking/account.bdb") and ledger.flush().empty


def test_duplicates_kept(ledger):
    configure(ledger, "drop_duplicates = false\n")
    text = flushed(
        ledger,
        """\
2026-11-01 price VTI  100.00 USD
2026-11-01 price VTI  100.00 USD
""",
        "prices/VTI/2026.VTI.bdb",
    )
    assert text.count("price VTI") == 2


def test_empty_folders_kept(ledger):
    configure(ledger, "remove_empty_folders = false\n")
    os.makedirs(os.path.join(ledger.root, "Bare"))
    flushed(ledger, TAGGED, "Liabilities/Card/2026/2026-11.bdb")
    assert ledger.exists("Bare")


def test_least_disruptive_profile_flushes_stably(ledger):
    ledger.write("beancount-db.toml", Config.least_disruptive(Config(virtual_accounts=("Assets:Z",))).to_toml("t"))
    text = flushed(ledger, TAGGED, "Liabilities/Card/2026/2026-11.bdb")
    assert '"Grocer   Inc" "Weekly    shop" #vacation ^receipt-4411' in text


def test_compound_cost_and_bare_header_as_written(ledger):
    configure(ledger, 'cost_form = "as-written"\n')
    text = flushed(
        ledger,
        """\
2026-01-06 *
  Assets:Broker:VTI   10 VTI {# 1000.00 USD}
  Assets:Broker       -1000.00 USD
""",
        "Assets/Broker/2026/2026-01.bdb",
    )
    assert "10 VTI {# 1000.00 USD}" in text
    assert "\n2026-01-06 *\n" in text


def test_account_file_name(ledger):
    inbox(ledger, "2026-10-01 balance Assets:Checking  0 USD\n")
    configure(ledger, 'account_file = "open.bdb"\n')
    ledger.flush()
    assert "balance Assets:Checking" in ledger.read("Assets/Checking/open.bdb")
    assert 'include "Assets/Checking/open.bdb"' in ledger.read("db.bdb")
    # Moving to another name moves every account file, and removes the old ones.
    configure(ledger, 'account_file = "account.bdb"\n')
    ledger.flush()
    assert "balance Assets:Checking" in ledger.read("Assets/Checking/account.bdb")
    assert not ledger.exists("Assets/Checking/open.bdb")
    assert ledger.flush().empty


@pytest.mark.parametrize("name", ["open.beancount", "Accounts/open.bdb", ".open.bdb", "2026.bdb"])
def test_account_file_name_must_be_a_plain_bdb_name(name):
    with pytest.raises(ConfigError, match="account_file"):
        Config(account_file=name)
