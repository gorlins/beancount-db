# Importing

`import` runs [beangulp](https://github.com/beancount/beangulp) importers over source documents and flushes what's
new into the store. Importing again is the same command: anything the ledger already has is left out, so a reimport
of a year, an account, or the whole archive adds only what's missing, plus any metadata the importer now produces that
the ledger's transactions don't have yet (see [Scope](#scope-what-an-import-may-change)).

It needs beangulp, which the rest of beancount-db doesn't: `pip install beancount-db[import]`.

## Using it

Importers are configured the way beangulp configures them, as a list of importers and a list of hooks, in a Python
script. There are three ways to run them.

**A beangulp script.** `beancount_db.ingest.StoreIngest` is `beangulp.Ingest` with one more command, so a standard
import script keeps `identify`, `extract`, and `archive` and gains `import`:

```python
from beancount_db.ingest import StoreIngest

INGEST = StoreIngest(importers, hooks, ledger="ledger.beancount", archive_root="documents")  # both optional

if __name__ == "__main__":
    INGEST()
```

```bash
python import.py import                             # every file in the archive
python import.py import downloads/ --archive        # import new downloads, then file them in the archive
python import.py import downloads/ --dry-run        # print what would be added, and the flush plan
python import.py import --year 2025 --account Assets:Checking
```

**The `bean-db` command**, naming the script's `StoreIngest` (or any `beangulp.Ingest`, or a list of importers):

```bash
bean-db import ledger.beancount --ingest import.py:INGEST --source downloads/ --archive
```

**Python**, for a pipeline that fetches files first:

```python
from beancount_db.ingest import import_files

result, plan = import_files(store, entries, options_map, errors, INGEST, ["new/"], archive=True)
print(result.summary())
```

`ledger`, `--root`, and `$BEANCOUNT_FILE` work as they do for every other command.

## What it does

The pipeline is beangulp's `extract` command, with the store in place of the printed output:

1. **Find files.** Every file under the sources, in a stable order. The default source is the archive root (see
   [Archiving](#archiving)). Which files to import is the importers' call: any file an importer's `identify` claims
   is imported, as with beangulp, and only files beangulp considers too large are left out. `--year` keeps files
   whose name starts with the year, the way `archive` names them, and `--account` keeps files whose importer's
   account is that account or under it. Both are checked before anything is extracted.
2. **Identify and extract** with beangulp's own `identify` and `extract_from_file`, passing the ledger's entries as
   `existing`. A file two importers claim is an error, as it is in beangulp.
3. **Leave out what the ledger has.** Each entry the ledger already has is marked `__duplicate__`, the marker
   beangulp uses. See [Matching](#matching).
4. **Run the hooks**, with the duplicates marked, as beangulp does. See [Hooks](#hooks).
5. **Flush.** The unmarked entries go to `Store.flush` as `new_entries`, which books them against the ledger, routes
   them, verifies everything, and writes atomically, like any flush. A new transaction that doesn't balance is an
   error, since it would leave a ledger that no longer loads.
6. **Archive** (with `--archive`). Once the flush has succeeded, each imported file moves to where beangulp's
   `archive` would file it.
7. **Settle** (CLI only). New entries are flushed as importers wrote them, before the ledger's plugins have seen
   them, so the command flushes the reloaded ledger once more to persist what the plugins add (see
   [Plugins](plugins.md)). The store ends up canonical.
8. **Report** every file with its counts and new entries, and warn about load errors the ledger didn't have before,
   such as a balance assertion that fails now. An error counts as before when the ledger had one with the same type,
   date, account, and message, matched one to one, so a second failure on the same day and account is reported too.
   An existing failure whose message changed, because an import changed the amounts in it, is reported again: the
   message is what the user reads, so a changed one is news. Flush lets `ignorable_errors` through, so a reimport that
   adds a transaction twice would otherwise pass quietly.

If any file fails, because its importer raised or because its ids disagree with the ledger's (see [Ids](#ids)),
nothing is written and nothing is archived; `--keep-going` flushes the files that worked. `--dry-run` stops after
printing the import report, the flush plan, and where files would be archived.

## Matching

An importer that overrides `deduplicate` decides for itself, as beangulp lets it, and none of the rest of this
section applies to its files: there's no id-conflict check, and ids match only where that importer looks for them (see
[Open questions](#open-questions)). Every other importer uses
beancount-db's matcher instead of beangulp's default, which compares amounts within a few days and can count two
identical charges as one: the second of two $3.00 coffees on the same day is lost.

The matcher works on **lines**: what a statement says about one transaction in its own account. A new transaction's
lines are its postings in the statement's account and its sub-accounts. Postings held at cost in one account and
commodity count as one line, adding up, because booking splits a sale across lots. Matching pairs each line with a
posting of an existing transaction, so:

- One transaction can match a line on each of several statements, such as the two sides of a transfer.
- One statement can list several lines of one transaction: a loan payment's principal, interest, and escrow, or a
  401(k) contribution and its employer match, each match their own posting of the ledger's one transaction.

A new transaction is an existing one when:

- **A line shares an id** with a posting of the existing one, in the statement's account (see [Ids](#ids)), whatever
  the date or amount. Its other lines pair with the existing transaction's postings by id or amount where they can.
- **Otherwise, same date, and every line pairs** with a posting of the existing one with the same account and amount.
  Other legs (categories, fees, income) are the importer's guesses, which people edit, so they don't take part.

And:

- **One to one within a file.** Each posting of the ledger pairs with at most one line of a file, so a statement with
  two identical charges adds the second unless the ledger has two. Every id match in a file is made before any match
  by amount, so a look-alike can't take the posting an id points to, and a look-alike with another id is the last
  one tried, since pairing with it is an error.
- **Each file on its own.** Overlapping statements (a monthly OFX and a sync covering the same days) each match the
  ledger's copy. Entries one file adds are matched by the files after it, so overlapping new files add them once.
- **Other directives** match on what they're about: a balance by date, account, and currency; a price by date and
  pair; a note by date, account, and text; a document by date, account, and file name; `open`, `close`, and
  `commodity` by account or currency. The ledger's copy wins, and a balance whose amount differs (at the ledger's
  precision, so float noise from an importer doesn't count) is reported.

## Ids

[`import_id_keys`](configuration.md#importing) lists the metadata keys importers set to a source's own id for a
line, such as OFX's `fitid` or Plaid's `plaid_id`. An id belongs to a posting rather than a transaction, since a
transfer has a line, and an id, on each side:

```beancount
2025-05-30 * "Card payment"
  Assets:Checking     -500.00 USD
    fitid: "K-1029"
  Liabilities:Card     500.00 USD
    plaid_id: "pl-7Hq2"
```

Importers commonly put the id on the transaction, which works the same: a transaction-level id counts as the id of
the transaction's one posting in a real account (in a new transaction, its one line in the statement's account). On a
transaction with more than one, such as a transfer, a transaction-level id is ambiguous and doesn't count.

Ids from different sources use different keys, so a posting can have one of each, and each matches on its own: a
`fitid` from the monthly statement and a `plaid_id` from a sync. A line that pairs with a posting that has **another
value for the same key** is an error that fails the file: one source has given the same line two ids, and which one
is right isn't something to guess. Some banks reissue ids with every download, so their files can fail on reimport.
An importer like that should leave its ids out of `import_id_keys`, or use a key of its own.

## Filling in metadata

A matched transaction gains the metadata the import has and it doesn't: supplemental data the importer reads from the
source, such as ids, a merchant's name or category, or a card's rewards category. Each key goes where the importer
put it: on the transaction, or on the posting of the line it paired with. The one exception is an id the importer put
on the transaction when the ledger's transaction has more than one posting in a real account, such as a transfer: it
goes on the paired posting, where it isn't ambiguous.

Values already in the ledger are never changed, a key the transaction already has isn't added to a posting (or the
other way around), and `filename`, `lineno`, and private keys are never copied. `--no-fill-metadata` turns it off.

A plugin that removes a key on load makes the key look missing on every import; the settling flush removes it again,
so the files end up as a plain flush leaves them.

## Archiving

`--archive` moves each imported file to where beangulp's `archive` command files it: under the archive root, in the
folder of the importer's account, named with the document's date and the importer's file name. Files already in their
place stay there, and a file whose place is taken is left where it is and reported. Archiving happens only after a
successful flush, and a dry run only reports where files would go.

The archive root is `--archive-root`, else the `archive_root` given to `StoreIngest`, else the store root. It's also
the default source, so `import` with no sources reimports the whole archive. beangulp's `archive` command is still
there for filing documents without importing them.

Two consequences of these defaults:

- **With the archive root equal to the store root**, every `.bdb` file and document in the store goes through every
  importer's `identify` on a reimport. That takes seconds with typical importers, but an importer whose `identify` is
  expensive pays for it every time. A separate archive folder avoids it.
- **`--year` matches the archived name**, and beangulp dates an archived file with the importer's `date()`, or with the
  file's modification time when the importer returns none. An importer without `date()` can archive a December
  statement under the next year, and `--year` then misses it. Give importers a `date()`, or select files by folder.

## Scope: what an import may change

beancount-db decides *whether* an entry from a source is one the ledger already has, and *merges* them. The importer
decides what an entry says. So an import:

- adds entries the ledger doesn't have;
- adds metadata a matched transaction doesn't have yet (see above). Merging metadata onto existing transactions is in
  scope on purpose: a common reason to reimport is that the importer was improved, or that a second source knows
  more about the same transactions, and reimporting converges what's known onto each transaction;
- never changes a value the ledger already has, or a transaction's date, payee, narration, postings, tags, or links.
  Those may have been edited by hand, and the ledger wins. Replacing the ledger's values with the source's is a
  different operation, an import that overwrites (see [Open questions](#open-questions)).

## Hooks

Hooks are beangulp hooks, `hook(extracted, existing) -> extracted`, with two differences:

- **Called once per file.** smart_importer retrains its model for each file of a call, and predicting with a model
  fit on another account's data fails, so calling it with every file at once only works for a single account.
- **Skipped for files with nothing new**, since everything they could change is dropped. This makes a reimport of
  hundreds of files take seconds instead of minutes.

`existing` is the ledger's entries plus the new entries of the files before.

## Reimporting history

Nothing already in the ledger changes except for added metadata. But a source file only matches what the ledger
still says, so history that was edited by hand can come back: a payment split into principal and interest no longer
matches the statement's single line, and a statement balance the ledger never asserted is new. Such an entry is true
to the source, just not how the ledger represents it, and no importer knows about the edit. So reimporting a ledger
with hand edits isn't expected to add nothing. Run `--dry-run` first and read the new entries; the warning about new
load errors catches the cases that break a balance.

## Alternatives considered

**Consume an importer's output file.** An importer (or `beangulp extract`) writes a plain beancount file, which may
need cleanup by hand, and a separate command moves the file into the store as a temporary `.bdb`, adds it to the
index, then loads and flushes. That command is worth having on its own, to bring an existing ledger's files into the
store. As the way to import, it's simpler, but it can't merge: by the time the file is loaded, an entry the ledger
already has is just a second entry, so a duplicate could only be deleted, and the metadata it brings would be lost
with it. Converging metadata from an improved importer, or from a second source, onto existing transactions is one of
the main reasons to reimport, so `import` matches entries before they're loaded. A `consume` command could still use
the same `Matcher` to merge a file's duplicates instead of keeping them.

## Open questions

1. **Importing to overwrite.** Sometimes the source should win: an importer bug is fixed, or an account's history
   should be rebuilt from its statements. A proposal, as two flags of `import` that apply in the same flush:
   - `--overwrite` replaces what a matched transaction says in the statement's account with what the source says:
     the date, the amount of each paired posting, and metadata values that differ. Payee, narration, categories,
     tags, and links stay, since those are where hand edits usually are. A transaction whose postings no longer
     balance gets its category leg adjusted, or the file fails if that's ambiguous.
   - `--prune` drops the ledger's transactions in the statement's account, over the period the imported files cover,
     that no line matched. Together with `--overwrite`, that's rebuilding an account's history from its statements,
     with matched transactions keeping their categories and hand-written text.

   Both throw away hand edits, so both only make sense with `--account` and `--year`, after a `--dry-run`, and with
   the diff reviewed as its own commit.
2. **Ids that change with every download.** Treating another id for the same key as an error is the safe default.
   If an importer needs it, a per-importer setting could treat its ids as unstable: match by amount only, and keep
   the ledger's id.
3. **Putting ids on postings when importing.** New entries keep ids where the importer writes them, usually on the
   transaction. Moving them onto the statement's posting would make every id unambiguous, but tools that read them
   from the transaction (such as a plugin that looks up `plaid_id`) would need to change first.
4. **Lines from two sources on different dates.** Matching by amount needs the same date. Two sources with different
   id keys can date one charge differently (a sync's pending date and a statement's posted date), and then the second
   source adds it again. A setting such as `import_date_window = 3` could let matching by amount look a few days
   either side, trying the nearest date first, so identical charges on nearby days still pair one to one.
5. **Choosing whose matching wins.** An importer's own `deduplicate` replaces beancount-db's matcher entirely. Plaid
   importers often override it to match on their own ids, because they must also work with plain beangulp. A setting
   such as `import_matching = "beancount-db"`, globally or per importer, could run beancount-db's matcher instead, so
   those files get posting-level ids and id-conflict checks too, without changing the importer.
