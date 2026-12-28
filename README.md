# beancount-db

Manage a [beancount](https://github.com/beancount/beancount) ledger like a database instead of hand-edited text.

Status: **alpha**. The design in [`docs/`](docs/) is implemented, tested, and in use on a real ledger, but canonical
form may still change before 1.0 (see [Roadmap](docs/roadmap.md#before-10)). This README is the overview, and
`docs/` holds the detailed design.

## Install

beancount-db isn't on PyPI yet. Install it from GitHub, with the `import` extra for beangulp importers:

```bash
uv add "beancount-db[import] @ git+https://github.com/gorlins/beancount-db"
```

or `pip install "beancount-db[import] @ git+https://github.com/gorlins/beancount-db"`. It needs Python 3.12 or newer
and [beancount](https://github.com/beancount/beancount) 3. It works with stock beancount, beangulp, and
[Fava](https://github.com/beancount/fava): the store is plain beancount files, so Fava, `bean-check`, and
`bean-query` read it like any ledger. Its own command is `bean-db`, named to sit beside them.

To see it work, the [example](examples/) imports two months of made-up statements into a small store.

## How it differs from bean-format

[`bean-format`](https://github.com/beancount/beancount) aligns the numbers in one file and otherwise keeps it as
written. beancount-db works on the whole ledger's meaning instead of its text: it decides which file each entry
belongs in, writes every entry in one canonical form (metadata, posting order, elided amounts, costs, and tags, each
a switch), verifies that the rewritten ledger means exactly what the old one did, and only then writes, atomically.
It can also import with beangulp importers and merge what it finds into entries the ledger already has.

## Goals

1. **Collate automatically.** Thousands of entries from many importers land in an organized store without anyone
   deciding where each one goes.
2. **Readable version control.** A diff shows real changes and nothing else. Without a real change, nothing changes.
3. **Never destroy a ledger.** Writes are verified first and applied (close to) atomically.
4. **Good for humans, AI, and git.** Interpretable file organization, partitioned by date.
5. **Canonical records.** When two ways of writing an entry mean the same thing, rules decide which one is correct,
   and only that one is ever stored.

## Core idea

**The store is a pure function of the ledger.** Given the entries and the partition layout, there is exactly one
correct set of file contents: every entry in its canonical form, in the right partition, in canonical order. A flush
computes that set and makes the disk match it.

The canonical form is **stable**. It depends only on an entry's meaning, never on where it came from, how it was
typed, or what else is in its file. So:

- The first flush after a rule is adopted moves the whole store to canonical form. That's one deliberate, reviewable
  commit.
- After that, what's on disk is already correct, so a flush only changes a file when an entry in it changed. If
  someone edits a file by hand and leaves whitespace, tag order, or posting order non-canonical, or puts an entry in
  the wrong file, the next flush puts it right.
- Flush renders and checks *every* file, so it never trusts that something is up to date. It only *writes* the files
  whose bytes differ from the correct rendering. Skipping a write is an optimization, never an assumption.
- `bean-db check` fails if any file on disk isn't exactly its canonical rendering, so CI can enforce canonical
  form.

## Scope

**In scope:** canonical form, partitioning and compaction, and verified atomic writes of a ledger's directives,
ledger signatures, and a CLI for them. Optionally, importing with beangulp importers: `import` extracts entries from
source documents, leaves out what the ledger already has, and flushes the rest (see [Importing](docs/importing.md)).

**Out of scope:** writing importers. Extracting entries from a statement is the importer's job (beangulp's or anything
else's). A consumer that imports some other way appends its entries as `new_entries` and calls flush.

beancount-db is not git-aware. It reads and writes files, and version control is the user's business. Safety comes
from refusing broken loads, verifying before writing, and applying atomically, which works with or without git.

## Concepts

| Term          | Meaning                                                                                              |
|---------------|------------------------------------------------------------------------------------------------------|
| **store**     | A directory of `.bdb` files plus an index file (`db.bdb`) that `include`s them all.                  |
| **partition** | One file holding the transactions and documents for one routing key over one period: a month, a quarter, or a year. |
| **route**     | Where an entry belongs: its routing key (usually its main account) plus the period covering its date. |
| **canonical** | The single correct rendering of an entry, defined in [Canonical form](docs/canonical-form.md).        |
| **flush**     | Render the whole ledger canonically, verify it, and write the files that differ.                     |
| **compact**   | An explicit command that merges small, old partitions into larger ones in one atomic rewrite.        |
| **signature** | One hash of everything a loaded ledger means, defined in [Signatures](docs/signatures.md).           |

## Design principles

1. **Never lose data.** Every entry that goes into a flush comes out of it, except a *provable duplicate*. If a drop
   can't be proven safe by an explicit, tested rule, the flush fails.
2. **Never flush a broken load.** If beancount couldn't load every entry, writing the ledger back would delete what's
   missing.
3. **Canonical, therefore stable.** Every rendering choice is a rule that depends only on the entry's meaning.
4. **Always correct on disk.** Flush checks every file against its canonical rendering and writes the ones that
   differ.
5. **Verify before you write.** The rendered store is re-parsed and compared with the input before the disk is
   touched.
6. **All or nothing.** A failed flush or compaction leaves the store exactly as it was.
7. **Compaction is explicit.** Flush never chooses a coarser or finer period for an account. Only `compact` and
   `split` do, each in one reviewable rewrite.
8. **Infer first, configure last.** A rule that can be inferred from the data needs no setting. Configuration is for
   what can't be inferred, such as virtual accounts and partition thresholds, and for turning opinions off while a
   ledger migrates. The core only depends on beancount, plus filelock for the store's lock.

## Design documents

| Document                                      | Covers                                                                    |
|-----------------------------------------------|---------------------------------------------------------------------------|
| [Partitions](docs/partitions.md)              | Routing, the main account, the layout, compaction, and document files     |
| [Canonical form](docs/canonical-form.md)      | The rules that pick the one correct rendering of each entry               |
| [Lots](docs/lots.md)                          | Storing lot specs as written, never as booked                             |
| [Investment examples](docs/investments.md)    | How trades, funds, and currency conversions are stored, case by case      |
| [Configuration](docs/configuration.md)        | Every setting, the two profiles, and moving a ledger over one rule at a time |
| [Signatures](docs/signatures.md)              | One hash of what a ledger means, to prove a command only changed the layout |
| [Writing safely](docs/writing-safely.md)      | Load errors, plan, verify, and apply, and the crash journal               |
| [Deduplication](docs/deduplication.md)        | Which entries count as provable duplicates, and look-alikes               |
| [Plugins](docs/plugins.md)                    | Why plugin output is persisted, private metadata, and convergence         |
| [Importing](docs/importing.md)                | Importing and reimporting with beangulp importers, and how matching works |
| [Roadmap](docs/roadmap.md)                    | Adopting it, decisions before 1.0, known issues, and testing              |
| [Future enhancements](docs/future.md)         | Ideas not planned yet: canonical-form versions, transaction types, and more |

Most documents end with their own open questions. Cross-cutting decisions and known issues are in the
[roadmap](docs/roadmap.md), and ideas for later in [Future enhancements](docs/future.md).

## Architecture

```
beancount_db/
  canonical.py  Canonical-form rules: entry, metadata, posting, number, and ordering rules
  config.py     Settings, profiles, and the generated beancount-db.toml
  format.py     Renderer for canonical entries, aligned on a fixed currency column
  route.py      Owning accounts and routing keys
  documents.py  Document files: periods in their names, where they belong, and finding unrecorded ones
  partition.py  Partition map discovered from disk; compaction and split planning
  dedup.py      Duplicate rules and look-alike detection
  errors.py     Exceptions, all subclasses of BeancountDbError
  store.py      Plan, verify, and apply; index file; journal
  sign.py       Ledger signatures
  ingest.py     Importing with beangulp importers: matching, hooks, and the `import` command (needs beangulp)
  cli.py        `bean-db flush | import | compact | split | check | sign | config`
```

The package ships its own CLI, `bean-db`, and doesn't depend on any consumer script. Every command that writes (`flush`,
`import`, `compact`, and `split`) takes `--dry-run`, or `-n` as in beangulp's `archive`, which prints the plan (files
that would change, files that would move or be removed, and duplicates dropped) and stops:

```bash
bean-db flush   ledger.beancount            # verify and apply
bean-db import  ledger.beancount --ingest import.py:INGEST   # import what's new, then flush
bean-db compact ledger.beancount            # merge small, old partitions
bean-db split   ledger.beancount            # split oversized partitions
bean-db check   ledger.beancount            # fail if any file isn't canonical; --converge N for plugins
bean-db sign    ledger.beancount            # one hash of what the ledger means; --sign on the commands above
bean-db config  ledger.beancount            # print a complete beancount-db.toml (--least-disruptive, --write)
```

The ledger argument can be left out when `BEANCOUNT_FILE` is set, as it is for fava.

Configuration lives in `beancount-db.toml` next to the index, or is passed by Python callers. Every opinion in
canonical form is a switch, so an existing ledger can adopt them one commit at a time, and `bean-db config`
prints a complete file for the standard or the least-disruptive profile (see [Configuration](docs/configuration.md)).

Consumers with their own needs, such as an import pipeline, call the Python API directly:

```python
entries, errors, options_map = beancount.loader.load_file("ledger.beancount")
plan = Store(root).flush(entries, options_map, errors, new_entries=imported)
```

`new_entries` are entries as an importer wrote them, not yet loaded. Flush books them against the ledger (without
plugins) so their lot specs and elided amounts are handled like everything else. With beangulp importers,
`beancount_db.ingest.import_files` does the extracting and matching first, and `beancount_db.ingest.StoreIngest` adds
an `import` command to a standard beangulp script.

The Python floor starts at `>=3.12`, and raising it is decided case by case.

## Works alongside

beancount-db depends on no other plugin or importer package, and they don't depend on it. It's meant to work with:

- **beangulp importers**, such as [beancount-yapp](https://github.com/gorlins/beancount-yapp)'s Plaid importers:
  `bean-db import` or `StoreIngest` runs them and merges what they find into the store.
- **Plugins and Fava extensions**, such as [beancount-sg](https://github.com/gorlins/beancount-sg): plugins run when
  the ledger loads, and a flush persists their output (see [Plugins](docs/plugins.md)). Tools that edit files in
  place, like Fava's editor, are fine too: the next flush writes their edits in canonical form.

## Development

```bash
uv sync                    # the package, the import extra's beangulp, and the dev tools
uv run pytest              # tests
uv run ruff check          # lint
uv run ruff format         # format
```

The version comes from git tags (`git tag v0.1.0`) through hatch-vcs. CI runs the checks on Python 3.12 to 3.15.
See [AGENTS.md](AGENTS.md) for conventions.

## License

GPL-2.0-only, the same as beancount. See [LICENSE](LICENSE).
