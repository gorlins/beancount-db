# Example

A small ledger built entirely by `bean-db import`, from two months of made-up statements for a checking account
and a credit card.

| Path | What it is |
|---|---|
| `statements/` | The source documents: one CSV per account and month. |
| `importers.py` | A minimal beangulp importer for those CSVs, with a made-up payee-to-category map. |
| `import.py` | The import script: `beancount_db.ingest.StoreIngest`, which is `beangulp.Ingest` plus an `import` command. |
| `ledger/main.beancount` | The ledger's root file. It includes the hand-written `accounts.beancount` and the store's index, `db.bdb`. |
| `ledger/beancount-db.toml` | The standard configuration from `bean-db config`, with `import_id_keys = ["fitid"]`, and `import_documents = false` so the statements stay in `statements/` to import again. |
| `ledger/Assets/`, `ledger/Liabilities/` | The store: one file per account and month, written by beancount-db. |

From this folder, with beancount-db installed with its `import` extra:

```bash
python import.py import --dry-run   # what would be imported: nothing, since the ledger already has it all
bean-db check ledger/main.beancount
bean-check ledger/main.beancount
fava ledger/main.beancount
```

To watch the import itself, empty the store and import again:

```bash
rm -r ledger/Assets ledger/Liabilities && : > ledger/db.bdb
python import.py import
```

Things to notice in the result:

- **Routing.** Each entry is in the folder of the account its statement came from. The card payments are in the
  checking account's folder, with the account the money left.
- **Two identical charges stay two.** The card has two $4.50 charges at the same cafe on the same day, and both are
  kept, while reimporting either statement adds nothing.
- **A transfer is imported once.** Both statements list the card payment, and the second one matches the
  transaction the first one created, even within one run.
- **Balances.** Each statement's closing balance becomes a `balance` assertion, in the account's `account.bdb`.
