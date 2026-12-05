# Signatures

A **signature** is one SHA-256 hash of everything a loaded ledger means. Two ledgers with the same signature load to
the same entries, as Python sees them, however and wherever those entries are written. That makes it a strong check
that a command only changed the layout:

```bash
beancount-db sign ledger.beancount                      # print the signature
beancount-db sign ledger.beancount --expect 51fe...       # fail unless it matches
beancount-db compact ledger.beancount                   # signs before and after, and fails if it changed
beancount-db flush ledger.beancount --sign              # report what a flush changed in meaning
```

The signature is computed from the ledger as `beancount.loader` returns it, so it includes everything plugins add,
and it doesn't depend on beancount-db's own canonical form.

## What it ignores

| Ignored                                           | Why                                                                                  |
|---------------------------------------------------|--------------------------------------------------------------------------------------|
| which file an entry is in, and its line number    | `filename` and `lineno` say where an entry was written, not what it is               |
| the order of entries                              | each entry is hashed on its own, and the hashes are sorted before they're combined   |
| the order of postings, tags, and links            | beancount gives it no meaning; beancount's own `hash_entry` sorts them the same way   |
| how a number is written                           | `1.5` and `1.50` are equal `Decimal`s, so padding and trailing zeros don't count      |
| private metadata (keys starting with `_`)         | for example `__automatic__`, which marks the posting beancount interpolated           |
| where a document's file is                        | a `document` directive is hashed by its file's contents                              |
| a balance check's result (`diff_amount`)          | it's computed when the ledger loads, not written                                     |

Everything else counts: dates, flags, payees, narrations, tags, links, accounts, amounts, costs, prices, and every
other metadata value. The number of each kind of entry counts too, so a dropped duplicate changes the signature.

### Why not beancount's `hash_entry`?

Beancount's `compare.hash_entry` sorts list fields the same way, but it can only hash all metadata (including
`filename` and `lineno`, so any move changes it) or none (so a changed `id` or `memo` goes unnoticed), and it hashes
numbers as written. The signature keeps its approach and fixes those three things.

## What changes it

| Command                              | Signature                                                                         |
|--------------------------------------|-----------------------------------------------------------------------------------|
| `compact`, `split`                   | never changes; they sign by default and fail if it did (`--no-sign` skips it)     |
| `flush` with the least-disruptive profile | doesn't change                                                               |
| `flush` with other switches on       | changes where the switch changes meaning: `assign_ids` adds metadata, `drop_duplicates` removes entries, and `clean_text` changes payees and narrations |
| everything else in a flush           | doesn't change: routing, alignment, posting order, elision, cost form, padding, and moving document files |

`compact` and `split` refuse to run until the store is canonical (`flush --dry-run` has nothing to do), so they can
only ever move entries between files.

When the signature changes, `--sign` lists the entries that differ, by file and line: `-` for the version before the
command and `+` for the version after. An entry whose metadata changed shows up as one of each.

## Limits

- It's a check of meaning as Python sees the entries, not of file contents. Use git for that.
- Options (`option "..."` lines) and plugin configuration aren't part of it; they're in the root file, which
  beancount-db doesn't manage.
- A document whose file is missing is hashed by its path.
