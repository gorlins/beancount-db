# Partitions

How entries are routed into files, and how the file layout changes over time.

## What a partition is

A partition is **one file** covering **one period** (a month, a quarter, or a year) for **one routing key**:

```
Assets/Checking/Bank/2026/2026-11.bdb     month
Assets/Checking/Bank/2024/2024-Q3.bdb     quarter
Assets/Checking/Bank/2019/2019.bdb        year
```

For most transactions the routing key is the transaction's **main account**: the balance-sheet account it belongs
to. That's the ideal layout, because everything that happened in one account sits in one place. Some transactions
don't have a single owning account, though. A transfer between two balance-sheet accounts belongs to both. Those
are stored with one of their owners (see [Transactions without a single owner](#transactions-without-a-single-owner)).

## Routing and the layout

- **The layout lives on disk.** For each routing key, the existing files *are* the partition map. There's no separate
  manifest to drift out of date.
- **Every entry goes to its route.** An entry's route is the existing partition whose period covers its date. If
  there's none, a **monthly** partition is created. Monthly is always the starting point.
- **Entries in the wrong file are moved.** Flush re-renders every file from the routed entries, so an entry someone
  added by hand to the wrong partition ends up in the right one, and the wrong file loses it.
- **Overlap is repaired, coarsest first.** If a routing key's partitions overlap (for example both `2024-Q3.bdb` and
  `2024-08.bdb`), the coarser partition wins. Flush moves the finer file's entries into it and removes the finer
  file. That's safe because no entry is dropped, it only changes files.
- **Flush never compacts or splits.** It never picks a coarser or finer period on its own. Apart from repairing
  overlap, it keeps the periods it finds and only adds new monthly ones.

## Main account

The main account decides the routing key for most transactions, and its postings go first in the
[canonical posting order](canonical-form.md#postings).

1. **Candidates** are the postings to `Assets` and `Liabilities` accounts (or whatever the ledger's `name_assets` and
   `name_liabilities` options call them), *excluding configured virtual accounts*. Equity is a category here, like
   Income and Expenses, even though beancount puts it on the balance sheet, so an opening balance against Equity
   belongs to its account.
   **Virtual accounts** (`virtual_accounts`, or `bdb-virtual: TRUE` on the account's `open`; see
   [Configuration](configuration.md#per-account-settings-in-open-metadata)) are asset and liability accounts with no
   statement of their own: a clearing account that only exists to link the two sides of a transfer, a capitalized
   purchase such as a home improvement, and the like. They're treated like categories, so a transaction is stored with its real account. A
   transaction with no real account (depreciating a capitalized purchase against an expense, say) is stored with its
   virtual account instead.
2. A trailing currency sub-account folds into its parent (`Assets:Broker:VTI` holding `VTI` counts as
   `Assets:Broker`), so the cash and security legs of a trade count as one account. So does a brokerage's **cash
   sub-account**: one whose `open` directive limits it to the ledger's operating currencies, next to a commodity
   sub-account (`Assets:Broker:Cash USD` beside `Assets:Broker:VTI VTI`). Like a commodity sub-account, it's part of
   the brokerage, so purchases, sales, and dividends all live in `Assets/Broker/`. Where that inference is wrong,
   `bdb-part-of: "Assets:Broker"` on the sub-account's `open` says so explicitly.
3. If the candidates with an **explicit amount** fold to exactly one account, that's the main account.
   - `Assets:Checking -100.00 USD` with an elided `Assets:Z:Transfers` clearing posting -> `Assets:Checking`.
   - `Liabilities:Card -5000.00 USD` with an elided `Assets:House:Improvements` posting, a virtual account ->
     `Liabilities:Card`.
4. If no candidate has an explicit amount but the candidates fold to exactly one account, that account is the main
   account.
5. Otherwise the transaction has **no single owner**.
   - `Assets:Checking -100.00 USD` and `Assets:Savings 100.00 USD` -> no single owner.

"Explicit" means explicit *in canonical form*: every posting except the one the
[elision rules](canonical-form.md#elision) elide. It never depends on which amount the input happened to leave out,
because canonical form may write that amount out, and the routing must not change when it does. So a checking
account paying a credit card directly has two explicit balance-sheet postings and no single owner, however the input
was written. This holds even with `elision = "as-written"`: routing always uses the canonical rules.

### Transactions without a single owner

A direct transfer between balance-sheet accounts (one that doesn't go through a virtual account) has more than one
owner. It's stored with the **first owner**, the one canonical posting order puts first: an account money leaves (a
negative amount), the first by name. So every transaction lives in an account's folder:

| Transaction                                  | Stored with                    |
|----------------------------------------------|--------------------------------|
| checking -> savings                           | checking                       |
| checking pays a card                         | checking (see below)           |
| a cash advance or a loan disbursement        | the card or the loan           |
| a balance transfer from one card to another  | the card the balance left      |

If no owner loses money, the first by name is used. A transaction with no balance-sheet account at all (income
against an expense) is stored the same way, with its first category.

Anyone who wants each account's folder to show its side of a transfer can book transfers through a virtual
(clearing) account instead. Each side is then its own transaction with one owner.

### Known limitations

- **A card payment is stored with the account that paid it**, not with the card, so a card's folder doesn't show
  its payments. A card's or a loan's history is the money that went into it and came out of it, so it would arguably
  be the better home, and the checking account has many other payees anyway. The current rule was chosen to
  match how existing ledgers tend to be organized, rather than being the better design, and should be revisited
  before 1.0, since changing it moves files. An earlier design stored payments with the liability, in `.repayments`
  and `.withdrawals` files of their own.

## Compaction

Monthly partitions across many accounts add up to a lot of files, and beancount slows down with thousands of
includes. Compaction is the remedy. It's an explicit command, never part of flush.

- `compact --dry-run` lists merge candidates:
  - **month -> quarter** when the quarter is closed and the merged file stays small;
  - **months or quarters -> year** likewise (see [Default thresholds](#default-thresholds)).
- `compact` and `split` only run on a canonical store (one where `flush --dry-run` has nothing to do), so they can
  only move entries between files. They also check that the ledger's [signature](signatures.md) didn't change,
  unless told `--no-sign`.
- `compact` applies the chosen merges as **one atomic changeset**: the merged file is written, the smaller files are
  removed, and the index is rewritten, all together. Entries keep their canonical order, so the result is identical
  to having routed them there from the start.
- `split` is the reverse, for a compacted partition that has grown past its threshold (for example after a
  late import of old statements).

### Default thresholds

The aim is files of roughly 100 to 200 transactions. Smaller files only add includes without making anything easier
to read, and that size keeps any one file from being awkward to read or review. A diff's size doesn't depend on the
file's size, but git stores a new copy of the whole file for every change until it packs them as deltas, so large
files that still change often are the case to avoid. Past years rarely change, which is why only they're merged.

| Merge             | When                                                                                   |
|-------------------|----------------------------------------------------------------------------------------|
| -> year            | the year is a prior calendar year, and the merged file has <= 300 transactions          |
| month -> quarter   | otherwise, the quarter is in a prior calendar year, and the merged file has <= 250      |
| split             | a quarter or year file has more than 500 transactions                                  |

The split threshold sits well above the merge thresholds, so a partition near a limit doesn't flip back and forth
between being merged and split. Only transactions count, not the `document` directives beside them. The limits are
`compact_quarter_limit`, `compact_year_limit`, and `split_limit` in [Configuration](configuration.md#compaction).

## Other directives

Transactions and `document` directives are partitioned by date. Everything else about an account goes in one file
next to its partitions, and prices get one file per currency and year:

| Directive                                   | File                                                       |
|---------------------------------------------|------------------------------------------------------------|
| Document                                    | the account's partition for its date, as a transaction     |
| Open, Close, Balance, Pad, Note             | `<Account/Path>/account.bdb` (named by `account_file`)     |
| Price                                       | `prices/<CUR>/<YYYY>.<CUR>.bdb` (implicit prices unrouted) |
| Synthetic (e.g. `P`)                        | unrouted                                                   |

A document's partition is the one that covers its date, or a new monthly one, so a month can have a file that holds
only documents. `compact` merges those like any other. With `document_directives = "account-file"`, they go in
`account.bdb` instead.

Entries whose source file isn't in the store (for example a hand-written `.beancount` file) are unrouted, so a flush
never moves or duplicates them.

The index (`db.bdb`) is one file that includes every store file, sorted by account folder. Within an account, its
account file (`account.bdb` unless `account_file` says otherwise) comes first, so its `open` directive and balances
come before its transactions, and then its partitions in **time order**, not name order: `2026-Q3.bdb` comes before
`2026-10.bdb`, because July comes before October. Partitions that start on the same day list the coarser one first.
A sub-account's files follow its parent's.

The index is one file rather than one per account folder. It's generated, and a flush only adds or removes the lines
for files it creates or removes, so its diff is already local. Per-account indexes would add a file to every account
folder (most of which hold only an `account.bdb`), and ownership would have to follow nested includes, for a smaller
diff in a file nobody edits.

### Document files

The store manages the files that `document` directives point to, the same way it manages entries: each file has one
correct location, and flush puts it there. With `manage_documents` off, files stay where they are, and each directive
points to its file with a path relative to the file that holds the directive.

```
Assets/Checking/Bank/
  account.bdb                             open, balances, and notes
  2026/2026-11.bdb                        transactions, and the directive for the notice below
  2026/docs/2026-11-30.notice.pdf         a document dated November 30
  2026/docs/2026-Q3.statement.pdf         a document for a period, dated its last day, September 30
```

- **Location.** A document's file belongs in the `docs` folder of its account's year folder, next to that year's
  transactions: `<Account/Path>/<YYYY>/docs/`. That's the directive's own account, even for a commodity or cash
  sub-account whose directives are in its parent's files. Partitioning by year keeps any one folder from growing
  without bound.
- **Name.** A file is named for a date or a period:
  - `<YYYY-MM-DD>.<name>.<ext>`, from the directive's date and the file's own name. A name that already starts with
    that date is kept as it is, and one that starts with another date gets the directive's instead. The folder is
    the date's year.
  - `<period>.<name>.<ext>`, if the file's own name starts with a [period](#periods-in-file-names). The name is kept
    as it is, and the folder is the year the period ends in. The directive keeps its date, whatever it is.
- **Flush moves files.** When a `document` directive points anywhere else (inside the store or outside it, for
  example a downloads folder), flush moves the file to its location and rewrites the directive to point there.
- **Relative paths.** Beancount resolves a relative document path against the file that holds the directive, so
  `2026/2026-11.bdb` stores `docs/2026-11-30.notice.pdf`, and the store stays valid wherever it's checked out.
- **Moves are part of the changeset.** They're journaled with the other writes (see
  [Writing safely](writing-safely.md#plan-verify-and-apply)). A file brought in from outside the store is copied
  first, and its source is removed only after the rest of the changeset is applied.
- **One file, several directives.** If directives of two accounts point to the same file, each account's folder gets a
  copy of it.
- **Never overwrite.** If the location already holds a different file, the flush fails and names both, so that a person
  decides which to rename or delete. Two downloads of one statement can differ only in when they were made, but
  nothing here can tell that from a real difference. If the location holds an identical file, the two directives are
  duplicates (see [Deduplication](deduplication.md)).
- A directive whose file doesn't exist is already a beancount load error, so the flush refuses to run.

#### Finding files

Flush also works the other way: it scans every account's `<YYYY>/docs/` folders, and adds a `document` directive for
each file that no directive points to. So filing a statement is a matter of saving it in the folder. The directive's
account is the folder's, and its date is the one the file's name starts with, or the last day of the period it starts
with: `2026-Q1.statement.pdf` is dated 2026-03-31. `check` fails while a file is waiting for its directive, and
`scan_documents` turns scanning off.

A file that can't be given a directive is listed in the plan, with the reason, and left alone. It doesn't stop the
flush. That's a file:

- whose name doesn't start with a date or a period;
- whose account the ledger doesn't open, or opens only after the file's date, since the directive would be a load
  error;
- that's a copy of a document the account already has on that date (unless `drop_duplicates` is off);
- in a folder inside a `docs` folder.

Hidden files are ignored. Removing a directive but not its file only brings the directive back; remove both. A
recorded file that's renamed or removed by hand is a load error until its directive is changed too.

Beancount's own discovery (`option "documents"`) isn't used. It only finds files in a folder named after an account,
so it can't see files in year folders, and it doesn't read periods.

#### Periods in file names

Periods are written as in [Fava](https://github.com/beancount/fava)'s time filter, plus half-years:

| Name starts with          | Example                                      | Last day   |
|---------------------------|----------------------------------------------|------------|
| a half-year               | `2026-H1.transactions.ofx`                   | 2026-06-30 |
| a quarter                 | `2026-Q1.statement.pdf`                      | 2026-03-31 |
| a month                   | `2026-02.statement.pdf`                      | 2026-02-28 |
| an ISO week               | `2026-W05.timesheet.pdf`                     | 2026-02-01 |
| a range (both ends count) | `2026-01-18 - 2026-02-17.statement.pdf`      | 2026-02-17 |
| a year                    | `2025.tax-form.pdf`                          | 2025-12-31 |

A name can start with a number that isn't a year (`1099.form.pdf`), so a year alone only counts in that year's folder,
or on a directive dated in that year or the next. Fiscal years (`FY2026`) aren't read, since when they end is a Fava
option. The code uses beancount-db's own partition periods rather than Fava's parser, because the core doesn't depend
on Fava; a test checks that the two agree on the periods Fava has.

Half-years are an addition for documents that can't be split. Fava's time filter doesn't read them (there, `2026-H1` is
`2026-Q1 - 2026-Q2`), and a transaction file's partition is still a month, a quarter, or a year.

## Tests

- New entries land in the covering partition, and a monthly one is created when none covers them.
- An entry added by hand to the wrong partition moves to its route.
- Overlapping partitions are merged into the coarser one, with no entry lost.
- Each main-account rule has a test, plus the no-single-owner cases.
- Compaction output equals routing the entries there from the start, and `split` reverses it.
- A document directive pointing outside the store has its file moved to its location and its path rewritten, and a
  collision with a different file fails the flush.
- Each kind of period in a file name gives the same days as Fava's parser, a half-year the same as its two
  quarters, and a mistyped one isn't read as a year.
- A file in a document folder without a directive gets one, once, and one that can't is reported.
