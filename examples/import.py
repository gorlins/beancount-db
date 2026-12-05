"""The example's import script: a standard beangulp script, plus beancount-db's ``import`` command.

python import.py import            # import every statement under statements/ into ledger/
python import.py import --dry-run  # show what would be imported
python import.py identify statements/
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from importers import StatementCSV  # noqa: E402

from beancount_db.ingest import StoreIngest  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))

INGEST = StoreIngest(
    [
        StatementCSV("Assets:Bank:Checking", "checking"),
        StatementCSV("Liabilities:Card", "card"),
    ],
    ledger=os.path.join(HERE, "ledger", "main.beancount"),
    archive_root=os.path.join(HERE, "statements"),
)

if __name__ == "__main__":
    INGEST()
