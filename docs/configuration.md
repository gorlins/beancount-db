# Configuration

beancount-db reads `beancount-db.toml` from the store root (the folder that holds the index, `db.bdb`). Every
setting is optional, and the defaults are the **standard** profile: every opinion on.

## Generating the file

```bash
bean-db config                       # print the standard profile
bean-db config --least-disruptive    # print the least disruptive profile
bean-db config --least-disruptive --write   # replace beancount-db.toml with it
```

The generated file lists every setting with its description and both profiles' values, so it doubles as a reference.
Settings that describe the ledger rather than an opinion (virtual accounts, provenance keys, precision, the currency
column, the index, compaction, and safety) are carried over from the existing file. Use `--write` rather than
redirecting into `beancount-db.toml`, because a shell redirect empties the file before beancount-db can read it.

Like every command, `config` takes the ledger file (or `$BEANCOUNT_FILE`) or `--root` to find the store.

## Two profiles

- **Standard** turns on every rule in [Canonical form](canonical-form.md) and every layout feature. It's what the
  store converges to, and what a new ledger should use.
- **Least disruptive** turns every opinion off. Flush still routes entries into partitions, sorts them within each
  file, and verifies everything, but otherwise writes entries as close to how they were written as beancount allows.
  It's the starting point for moving an existing ledger onto beancount-db.

## Moving an existing ledger, one rule at a time

Each opinion is a switch, so a migration can be a series of small commits, each one reviewable on its own:

1. Commit the ledger as it is.
2. `bean-db config --least-disruptive --write`, then fill in `virtual_accounts` and anything else in
   [About this ledger](#about-this-ledger).
3. `bean-db flush --dry-run` to see the plan, then `bean-db flush`. This first flush is the big one: it
   moves entries into their partitions and aligns amounts on the currency column. Review it with `git diff -w`,
   check it with `bean-check`, compare balances before and after, and commit it on its own.
4. Turn on one switch in `beancount-db.toml`, flush, check, and commit the setting and the files it changed together.
   Repeat for each switch.
5. When every switch is on, `bean-db config --standard --write` should leave `flush --dry-run` with nothing to
   do.

Any order works, since every switch is independent. One that keeps each commit small and easy to review:

| Step | Switch | What the diff looks like |
|---|---|---|
| 1 | `remove_empty_folders` | folders disappear, no file content changes |
| 2 | `drop_duplicates` | duplicate balances and prices removed |
| 3 | `assign_ids` | an `id:` line added to transactions that lack one |
| 4 | `clean_text` | whitespace in payees and narrations |
| 5 | `pad_precision` | trailing zeros added to amounts |
| 6 | `cost_form` | purchase costs and prices become totals (`{{...}}`, `@@`), except funds pegged to 1.00 |
| 7 | `elision` | which amount is left out, mostly categories and virtual accounts |
| 8 | `posting_order` | postings reordered within transactions |
| 9 | `sort_metadata` | metadata lines reordered |
| 10 | `tags_and_links` | tags and links move off the header line |
| 11 | `manage_documents` | document files move into `<YYYY>/docs/` folders, and their directives change paths |
| 12 | `document_directives` | `document` directives move from `account.bdb` into the files for their dates |
| 13 | `scan_documents` | a `document` directive added for each file in those folders without one |
| 14 | `import_documents` | none until the next import, which files its source files and adds their directives |

A switch can be turned back off at any time, and the next flush rewrites what it affects.

## Settings

### Canonical form

Each switch turns one rule of [Canonical form](canonical-form.md) on or off.

| Setting | Standard | Least disruptive | What it does |
|---|---|---|---|
| `tags_and_links` | `"lines"` | `"header"` | Where tags and links go: `lines` puts each on its own line after the header, so adding one is a one-line diff; `header` keeps them on the header line, as beancount's printer does. |
| `assign_ids` | `true` | `false` | Give every transaction without an `id` a new UUID in its metadata. |
| `clean_text` | `true` | `false` | Collapse runs of whitespace in payees, narrations, and note comments, and omit an empty payee. |
| `sort_metadata` | `true` | `false` | Sort metadata keys. When off, keys keep the order they were written in. |
| `posting_order` | `"canonical"` | `"as-written"` | Posting order: `canonical` orders postings by the transaction`s shape (main account first, then categories; position, cash, fees, then gains for a trade; outflow first for a transfer); `as-written` keeps the input`s order. |
| `elision` | `"canonical"` | `"as-written"` | Which posting`s amount is left out: `canonical` picks it by rule (gains on a sale, else the only category, else the only virtual-account posting); `as-written' leaves out the one the input left out. |
| `cost_form` | `"total"` | `"as-written"` | Cost and price form: `total` writes a purchase's cost and every price as the total that changed hands (`{{...}}` and @@), the amount a statement shows, except a per-unit amount of exactly 1 (a money market fund pegged to 1.00), which stays per unit; a sale's lot spec stays as written. `as-written` keeps the form of a cost as written, including `{# ...}`, and writes a price per unit when it's exact, since beancount doesn't keep the written form of a price. |
| `pad_precision` | `true` | `false` | Pad each number with zeros to its commodity's precision (see `precision`). Written digits are never removed either way. |

### Layout and housekeeping

These switches change where things are stored, or what flush cleans up. See [Partitions](partitions.md) and
[Deduplication](deduplication.md).

| Setting | Standard | Least disruptive | What it does |
|---|---|---|---|
| `manage_documents` | `true` | `false` | Move the files `document` directives point to into the store, at `<account>/<YYYY>/docs/`. When off, files stay where they are and directives point to them with a relative path. |
| `document_directives` | `"partition"` | `"account-file"` | Where `document` directives go: `partition` puts each in the file that holds its account's transactions for its date; `account-file` puts them with the account's other directives (see `account_file`). |
| `scan_documents` | `true` | `false` | Add a `document` directive for each file in an account's `<YYYY>/docs/` folders that has none, dated by the date its name starts with, or the last day of the period it starts with (`2026-Q1.statement.pdf`). See [Finding files](partitions.md#finding-files). |
| `drop_duplicates` | `true` | `false` | Drop provable duplicates (identical balances, prices, notes, and documents) and fail on look-alikes. When off, duplicates are kept and look-alikes aren't checked. |
| `remove_empty_folders` | `true` | `false` | Remove folders under the store root that a flush leaves with no files. |

### About this ledger

These describe the ledger rather than an opinion, so both profiles keep whatever the file already says.

| Setting | Default | What it does |
|---|---|---|
| `virtual_accounts` | `[]` | Asset and liability accounts, and their sub-accounts, with no statement of their own: clearing accounts that link the two sides of a transfer, capitalized purchases, and the like. They're treated like categories: a transaction is stored with its real account, and a virtual account's posting can be the one left out. A transaction with no real account is stored with its virtual one. |
| `provenance_keys` | `[]` | Metadata keys that record where an entry came from rather than what it says. Duplicates may differ in these keys; the first in canonical order is kept. |
| `precision` | `{}` | Decimal places per commodity, for example `{ USD = 2 }`. Overrides the precision inferred from the ledger (the most common number of decimals for each commodity). |
| `currency_column` | `76` | The column (counting from 1) where the currency of every amount starts. |
| `index` | `"db.bdb"` | The index file that includes every store file, relative to the store root. |
| `account_file` | `"account.bdb"` | The file in each account's folder that holds the account's own directives: open, close, balance, pad, and note, and document too if `document_directives` says so. Changing it moves them to files of the new name on the next flush. |

### Compaction

Used by `compact` and `split`, never by `flush` (see [Compaction](partitions.md#compaction)).

| Setting | Default | What it does |
|---|---|---|
| `compact_quarter_limit` | `250` | Merge a past year's months into a quarter when the quarter has at most this many transactions. |
| `compact_year_limit` | `300` | Merge a past year's partitions into the year when the year has at most this many transactions. |
| `split_limit` | `500` | `split` splits a quarter or year file with more than this many transactions. Well above the merge limits, so a partition near one doesn't flip between being merged and split. |

### Safety

| Setting | Default | What it does |
|---|---|---|
| `ignorable_errors` | `["BalanceError"]` | Load errors, by class name, that don't stop a flush. |

### Importing

Used by `import` (see [Importing](importing.md)).

| Setting | Default | What it does |
|---|---|---|
| `import_id_keys` | `[]` | Metadata keys importers set to a source's own id for a statement line, such as OFX's `fitid` or Plaid's `plaid_id`, on a posting or on the transaction. When importing, a line with the same id as a posting in the ledger, in the statement's account, is that posting, whatever its date or amount. A line that matches a posting with another value for the same key is an error (see [Ids](importing.md#ids)). |
| `import_documents` | `true` | When importing, record each source file with a `document` directive, unless it has one. With `manage_documents` on, that also files it at `<account>/<YYYY>/docs/`, so `--archive` isn't needed. `false` in the least disruptive profile. See [Source files](importing.md#source-files). |

## Per-account settings in `open` metadata

Two settings are about single accounts rather than the store, so they can also live on the account's `open`
directive, which beancount already parses and keeps with the account:

```beancount
2019-06-28 open Assets:House
  bdb-virtual: TRUE

2020-01-01 open Assets:Broker:Sweep USD
  bdb-part-of: "Assets:Broker"
```

- **`bdb-virtual: TRUE`** marks the account and its sub-accounts as virtual, exactly like listing it in
  `virtual_accounts`. Either way works, and both can be used at once.
- **`bdb-part-of: "<parent>"`** makes the account count as one of its parent accounts when deciding who owns a
  transaction, and puts its `open`, balances, and notes in that account's `account.bdb`. It overrides the inference
  for brokerage cash (see [Main account](partitions.md#main-account)), so it's only needed where that gets it wrong,
  such as a cash sub-account opened without a currency constraint. Naming anything but a parent is an error.

Metadata sits next to the account it describes, moves with it if the account is renamed, shows up in fava, and can't
drift out of step with the account list. The `bdb-` prefix keeps the keys apart from other tools' metadata.
Everything about the store as a whole stays in `beancount-db.toml`: the opinions, the layout switches, compaction
limits, precision, provenance keys, and ignorable errors.

## What can't be switched off

Some of canonical form isn't a switch, either because it's how the store works or because beancount doesn't keep
the written form, so there's nothing to preserve:

- **Routing.** Every entry goes to its partition, and the index is rewritten to include each store file.
- **Layout.** Entries are sorted within each file, one blank line apart, and every file starts with the standard
  header. Indentation and spacing inside an entry are fixed, and amounts align on `currency_column`.
- **What beancount doesn't keep.** The `txn` keyword is written as `*`, `pushtag` and `poptag` blocks are written as
  the tags they applied, comments are dropped, a price's form (`@` or `@@`) is set by `cost_form` rather than kept
  (the parser has already divided an `@@` total by the units), and an empty narration with no payee is
  written as nothing rather than `""`. Spacing within an entry isn't kept either.
- **Private metadata.** Keys starting with `_` are never written (see [Plugins](plugins.md)).
- **Safety.** The load-error gate, the lost-entry guard, verification, the journal, the lock, the check for paths
  that differ only in case, and the check for files left behind in emptied folders always run (see
  [Writing safely](writing-safely.md)).
