# Writing safely

How a flush (or a compaction) avoids ever leaving the store damaged or incomplete.

## Load errors

Flush fails if loading the ledger produced any error, with one default exception:

- **Balance assertion failures (`BalanceError`) are ignored.** A failing assertion is a fact about the data, not a
  sign that anything went missing, and the assertion itself is still loaded and written back.
- **Everything else aborts.** Above all, a parse error means the parser skipped that entry. It isn't in the loaded
  ledger, so a flush would silently delete it from disk. Errors from booking, plugins, or validation abort too,
  because they can mean an entry was dropped or altered.
- The ignorable set is configurable, but an error type should only be added once it's known never to drop or change
  an entry.

## Entries that didn't come back

Before planning anything, flush parses every store file on its own and checks that each entry in it came back from
the loader and was routed (or is one beancount synthesizes, such as padding). If any didn't, because a plugin dropped
it, the flush fails instead of deleting it.

## A ledger loaded from another copy's cache

beancount keeps a loader cache (`.<file>.picklecache`) next to the root file and decides whether it's current from
the files the cache itself lists. A copied ledger with a copied cache can therefore load the original's entries,
from the original's files. Two checks stop that from ever reaching the disk:

- The CLI checks that the ledger it loaded is the file it was given. If it isn't, it removes the copied cache, which
  belongs to another ledger, and loads again.
- `Store.plan` refuses a loaded ledger that doesn't include the store's own index, so Python callers that load the
  ledger themselves are covered too.

## Plan, verify, and apply

```
load -> check load errors -> route -> dedup -> canonicalize + sort -> render every file
                                                                            |
                                         plan: files whose bytes differ, files to remove, duplicates
                                                                            |
                                    verify: re-parse rendered store, compare with input entry by entry
                                                                            |
                              apply: check hashes, write temps, journal, rename, write index last
```

- **Plan** renders *every* file and compares it with the bytes on disk. The plan is the set of files that differ,
  the files to remove, the document files to move, the duplicates dropped, and the folders that will be empty
  afterwards. `--dry-run` prints it and stops.
- **Verify** checks beancount-db's own work: the files it's about to write must read back as exactly the entries it
  was given. It parses the full rendered store, without running the plugins again, because their output is already
  in the files. It must parse with **zero errors of any kind**. Then,
  entry by entry, type, date, accounts, units, cost, price, flags, payee, narration, tags, links, and public metadata
  must match the input (a moved document's file is compared by contents, not path). Transactions are matched by
  `id`, or by their rendering when they have none (`assign_ids` off). The input count must equal the output count
  plus the proven duplicates. Rendering the re-parsed entries again must give the same bytes (canonical
  idempotency).
- **Apply:**
  1. Re-check the hash of every file the plan touches, and refuse if one changed since it was read (for example an
     edit in an editor meanwhile).
  2. Write each new version to a sibling temp file and fsync it.
  3. Write a journal listing the pending renames and removals.
  4. Rename the temp files into place, move document files, remove the files the plan removes, and write the index
     last.
  5. Delete the journal.
  6. Unless `remove_empty_folders` is off, remove every folder under the root that now holds no files, deepest
     first. A `.DS_Store` file doesn't count as a file, and hidden folders (such as `.git`) are left alone and keep
     their parent.

  If a crash interrupts it, the next run finds the journal and either finishes the remaining steps or rolls them
  back, so the store is never left half-written. Before the journal exists, rolling back means deleting the temp
  files and the folders that held only them. A folder created for a temp file that was never written can remain
  until the next flush removes it as an empty folder.
- Removals are limited to store files (the files the index includes, partitions, `account.bdb` files, and price
  files) and to the source of a document file the flush moved into the store, never every `**/*.bdb` under the root.
- **Nothing is left behind.** If a flush would move every store file out of a folder that still holds other files
  (notes, statements, or anything else the store doesn't manage), the plan fails and names those files, instead of
  leaving them on their own. Move or remove them, and flush again. A folder that already held only unmanaged files is
  left alone.

What matters in the end is the ledger as loaded with plugins. Verify proves that the files say what the loaded ledger
said, before anything is written. A [signature](signatures.md) proves that the ledger, loaded with plugins again,
still means the same, after the command. `compact` and `split` sign by default, and `flush --sign` reports what a
flush changed in meaning.

## Locking

Every command that writes holds a lock on the store (`.beancount-db.lock` next to the index, via the `filelock`
package) from loading the ledger to its last write. A second command on the same store fails at once instead of
waiting. The lock file is removed when the command ends, while the lock is still held, so no other process can
lock it in between (filelock notices when the file it locked was removed, and locks a new one). The lock itself is
held by the operating system, not by the file, so a crash never leaves a stale lock: the file it leaves behind
locks for the next command as usual, and is removed when that command ends. Add it to `.gitignore` anyway, for the
moments a command is running.

## Tests

- An entry missing from the loaded ledger blocks the flush.
- A ledger with a parse error refuses to flush, and one with only failing balances flushes.
- Verify catches a deliberately corrupted render.
- A copy that loads the original's cache is refused by the store, and the CLI reloads it without the cache.
- A second command on a locked store is refused.
- A hash mismatch refuses to apply, and a crash injected at each apply step is recovered from the journal.
