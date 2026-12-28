# Roadmap

## Status

Implemented, with tests on fixture ledgers, and in use on a real ledger:

- canonical form, including lot specs as written, with a switch for every opinion and two profiles
- routing, the layout read from disk, overlap repair, and routing for transactions without a single owner
- the load-error gate, the lost-entry guard, plan, verify, apply, the journal, crash recovery, empty-folder cleanup,
  and the checks for case clashes and files left behind
- provable duplicates and look-alike errors
- managed document files, and directives for files saved in the document folders
- ledger signatures
- `flush`, `compact`, `split`, `check` (with `--converge`), `sign`, and `config`; each writing command takes
  `--dry-run` and `--sign`
- `import` with beangulp importers and hooks, as a `bean-db` command and as a command added to a beangulp
  script, which files each source file as a document (see [Importing](importing.md))

## Adopting beancount-db in an existing ledger

An existing ledger moves onto beancount-db one reviewable step at a time:

1. **Dry run on a copy.** Flush a scratch copy of the ledger and confirm that verify passes, the
   [signature](signatures.md) is unchanged with the least-disruptive profile, and a second flush with plugins
   changes nothing.
2. **Configure.** Virtual accounts, and provenance keys for duplicates that differ only in where they came from. See
   [Configuration](configuration.md), and the [example ledger](../examples/ledger/) for a small complete setup.
3. **Switch the import pipeline.** Use `bean-db import` (or `StoreIngest`) with beangulp importers, or pass an
   existing pipeline's entries to `Store.flush` as `new_entries`.
4. **Migrate one rule at a time.** Flush with the least-disruptive profile and commit that on its own, then turn
   rules on one at a time, a commit each (see
   [Configuration](configuration.md#moving-an-existing-ledger-one-rule-at-a-time)). Or turn everything on and
   migrate in one commit.
5. **CI.** Run `bean-db check` on every push.

## Before 1.0

Decisions that change canonical form or where files go, so they're worth settling before more ledgers adopt the
package and a change means a second rewrite:

- **Where card payments are stored.** A payment between an asset and a liability goes with the account the money
  left, so a card's folder doesn't show its payments. A liability's history is arguably the better home (see
  [Known limitations](partitions.md#known-limitations)).
- **Empty lot specs on purchases**, whether `{}` should be written out ([Lots](lots.md), issue 4).
- **Document name collisions**, whether to fail or add a suffix ([Partitions](partitions.md)).
- **The two remaining dedup edge cases** ([Deduplication](deduplication.md)).

## Known issues

Concerns about what is implemented, from review, that the code doesn't settle yet:

- **Importers that override `deduplicate` skip beancount-db's matching.** `import` defers to an importer's own
  `deduplicate`, so files from such an importer get no id-conflict check, match ids only where that importer looks
  for them (often on the transaction), and match balances by the importer's rules. Plaid importers commonly do this,
  since they must also work with plain beangulp. A setting that chooses whose matching wins, per importer, would let
  them keep their override for plain beangulp use. See [Importing](importing.md#open-questions).
- **Other writers don't take the store's lock.** Tools that edit ledger files in place, such as Fava's editor or a
  batch-edit extension, don't know about beancount-db's lock file, so they can race with a flush. The next flush
  puts their edits in canonical form, so nothing is lost unless both write at once. A tool can opt in by holding the
  same `filelock` lock (the store's lock file is documented in [Writing safely](writing-safely.md)).
- **New load errors after an import are grouped coarsely.** `import` warns about load errors it introduced by
  comparing error type, date, and account with the errors from before, so a new failing balance on the same day and
  account as an existing failure isn't reported.

## Publishing

- Tagged releases (`git tag v0.1.0`) set the version, through hatch-vcs.
- Not on PyPI yet; install from GitHub (see the [README](../README.md#install)).

## Testing

Each design document lists its own tests. Across all of them:

- Fixture ledgers cover every directive type and the edge cases each document names.
- A golden test (`tests/golden.py`) generates a synthetic ledger of several years, written in several importers'
  styles, with transfers, trades, balances, prices, a `pushtag` block, and a plugin. It flushes, compacts, and
  splits it, and checks that the ledger's meaning never changes. Before migrating a real ledger, run the same steps
  on a copy of it.

## Future work

Ideas beyond this plan, such as canonical-form versions and semantic transaction types, are in
[Future enhancements](future.md).
