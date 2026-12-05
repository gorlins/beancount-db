"""A small beangulp importer for the import tests. No relative imports, so an ingest script can import it too."""

import csv
from datetime import date
from decimal import Decimal

import beangulp
from beancount.core import data


class CardCSV(beangulp.Importer):
    """date,amount,payee[,fitid] rows for one account, from files named like ``*.<suffix>.csv``."""

    #: The other leg of every transaction, left for beancount to fill in, as importers commonly do.
    category = "Expenses:Food"

    def __init__(self, account="Liabilities:Card", suffix="card"):
        self._account = account
        self.suffix = suffix

    def identify(self, filepath):
        return filepath.endswith(f".{self.suffix}.csv")

    def account(self, filepath):
        return self._account

    def extract(self, filepath, existing):
        out = []
        with open(filepath) as f:
            for i, row in enumerate(csv.DictReader(f)):
                meta = data.new_metadata(filepath, i + 2)
                if row.get("fitid"):
                    meta["fitid"] = row["fitid"]
                if row.get("plaid_id"):
                    meta["plaid_id"] = row["plaid_id"]
                if row.get("balance"):
                    out.append(
                        data.Balance(
                            meta,
                            date.fromisoformat(row["date"]),
                            self._account,
                            data.Amount(Decimal(row["balance"]), "USD"),
                            None,
                            None,
                        )
                    )
                    continue
                posting = data.Posting(
                    self._account, data.Amount(Decimal(row["amount"]), "USD"), None, None, None, None
                )
                out.append(
                    data.Transaction(
                        meta,
                        date.fromisoformat(row["date"]),
                        "*",
                        row["payee"],
                        "",
                        frozenset(),
                        frozenset(),
                        [posting, data.Posting(self.category, None, None, None, None, None)],
                    )
                )
        return out


class Broken(CardCSV):
    def extract(self, filepath, existing):
        raise ValueError("bad statement")
