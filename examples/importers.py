"""A minimal beangulp importer for the example's made-up CSV statements.

Each statement is ``<account-slug>-<YYYY-MM>.csv`` with ``date,amount,payee,fitid`` rows; a row with a ``balance``
instead of an amount is the statement's closing balance. Real importers are their own packages; this one only shows
the shape beancount-db expects: identify, account, extract, and a source id (``fitid``) on each transaction.
"""

import csv
import os
from datetime import date, timedelta
from decimal import Decimal

import beangulp
from beancount.core import data

#: A made-up categorizer: payee to expense or income account. Real pipelines use rules or smart_importer.
CATEGORIES = {
    "Corner Cafe": "Expenses:Food:Coffee",
    "Green Grocer": "Expenses:Food:Groceries",
    "Example Property Co": "Expenses:Home:Rent",
    "Acme Payroll": "Income:Salary",
    "Opening deposit": "Equity:Opening-Balances",
    "Card payment": "Liabilities:Card",
    "Payment received": "Assets:Bank:Checking",
}


class StatementCSV(beangulp.Importer):
    def __init__(self, account: str, slug: str):
        self._account = account
        self.slug = slug

    def identify(self, filepath):
        name = os.path.basename(filepath)
        return name.startswith(self.slug + "-") and name.endswith(".csv")

    def account(self, filepath):
        return self._account

    def date(self, filepath):
        # Statements are named by month; the archive files them by their first day.
        return date.fromisoformat(os.path.basename(filepath)[len(self.slug) + 1 : -4] + "-01")

    def extract(self, filepath, existing):
        out = []
        with open(filepath, newline="") as f:
            for lineno, row in enumerate(csv.DictReader(f), start=2):
                meta = data.new_metadata(filepath, lineno)
                when = date.fromisoformat(row["date"])
                if row.get("balance"):
                    # A balance assertion applies at the start of its day, so a closing balance goes on the next day.
                    amount = data.Amount(Decimal(row["balance"]), "USD")
                    out.append(data.Balance(meta, when + timedelta(days=1), self._account, amount, None, None))
                    continue
                meta["fitid"] = row["fitid"]
                own = data.Posting(self._account, data.Amount(Decimal(row["amount"]), "USD"), None, None, None, None)
                other = data.Posting(
                    CATEGORIES.get(row["payee"], "Expenses:Uncategorized"), None, None, None, None, None
                )
                out.append(data.Transaction(meta, when, "*", row["payee"], "", frozenset(), frozenset(), [own, other]))
        return out
