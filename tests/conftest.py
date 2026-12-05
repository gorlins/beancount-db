import os
import textwrap

import pytest
from beancount import loader

from beancount_db.store import Store

MAIN = """\
option "booking_method" "FIFO"
include "accounts.beancount"
include "db.bdb"
"""

ACCOUNTS = """\
2000-01-01 open Assets:Checking USD
2000-01-01 open Assets:Savings USD
2000-01-01 open Assets:Broker USD
2000-01-01 open Assets:Broker:VTI VTI
2000-01-01 open Assets:Broker:MMF MMF
2000-01-01 open Assets:Z:Transfers USD
2000-01-01 open Liabilities:Card USD
2000-01-01 open Expenses:Food
2000-01-01 open Expenses:Fees
2000-01-01 open Income:Salary
2000-01-01 open Income:Gains
2000-01-01 commodity VTI
"""


class Ledger:
    def __init__(self, root):
        self.root = str(root)
        self.main = os.path.join(self.root, "main.beancount")

    def write(self, rel, text):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(textwrap.dedent(text))
        return path

    def read(self, rel):
        with open(os.path.join(self.root, rel)) as f:
            return f.read()

    def exists(self, rel):
        return os.path.exists(os.path.join(self.root, rel))

    def load(self):
        return loader.load_file(self.main)

    def store(self, **kw):
        return Store(self.root, **kw)

    def flush(self, dry_run=False, new_entries=(), layout=None):
        entries, errors, options_map = self.load()
        return self.store().flush(entries, options_map, errors, new_entries, dry_run=dry_run, layout=layout)

    def files_under(self, rel):
        return [f for f in self.files() if f.startswith(rel + "/")]

    def files(self):
        out = []
        for dirpath, _, names in os.walk(self.root):
            for n in names:
                out.append(os.path.relpath(os.path.join(dirpath, n), self.root))
        return sorted(out)


@pytest.fixture
def ledger(tmp_path):
    led = Ledger(tmp_path)
    led.write("main.beancount", MAIN)
    led.write("accounts.beancount", ACCOUNTS)
    led.write("beancount-db.toml", 'virtual_accounts = ["Assets:Z"]\n')
    return led


def inbox(ledger, text):
    """Put entries in an inbox file the index includes, so the store owns them."""
    ledger.write("inbox.bdb", text)
    ledger.write("db.bdb", 'include "inbox.bdb"\n')
