# Future enhancements

Ideas that fit the design but aren't planned yet. None of them is needed for a ledger to move onto beancount-db, and
none is implemented. Concerns about what *is* implemented are in the [roadmap](roadmap.md#before-10).

## Canonical-form versions

A change to a canonical-form rule in a new release of beancount-db changes how some entries are rendered. Today that
shows up as churn on the next flush, mixed in with whatever else the flush does. Until versions exist, run a flush
right after upgrading, with no other changes, and commit it on its own.

With versions, the rule change would get a commit of its own automatically:

- The store records the canonical-form version that wrote it, for example in the index header
  (`; beancount-db canonical form 1`).
- Flush refuses to run when the store's version differs from the code's, unless it's told to migrate
  (`flush --migrate`). A migration does nothing but the rewrite and the new version number.
- `check` reports a version mismatch on its own line, separately from files that aren't canonical.

Open questions:

- Whether a configuration change (turning a switch on during a migration) should count as a version change too. It
  has the same effect, a rewrite of every affected file, but the person who changed the setting already expects it.
- Whether older versions' rules need to be kept in the code, so a store can be checked against the version it claims,
  or whether a mismatch is always resolved by migrating.

## Semantic transaction types

Most transactions take one of a few shapes:

- **simple:** one balance-sheet account against one category (income, expense, or equity)
- **split:** one balance-sheet account against several categories
- **transfer:** between two balance-sheet accounts, directly or through a virtual account
- **investment:** for example a trade, with security, cash, fee, and gain legs

beangrow's transaction signatures (see [Transaction shapes](investments.md#transaction-shapes)) are a worked
example for investments: each posting gets a category, and the set of categories names the transaction's type.
A transaction *type* would let the canonical form go further than the generic rules. It could define the posting
order, elision, and routing key per type, validate that a transaction actually has its type's shape, and make the
main account explicit instead of inferred. This might be out of scope for the core package. The main-account,
posting-order, and elision rules are the first slice of the idea, so the canonical-form API should leave room for a
pluggable classifier that later rules can build on.

## Checking the signature before writing

Verify checks the rendered files before anything is written, but it doesn't run the plugins again. A signature does,
but only after the command has written its files. Rendering the new store into a scratch copy of the ledger and
signing that copy would give the plugin-aware check before the write, at the cost of one more full load. For an
unattended `flush`, an `--expect-signature` mode could do the same and refuse to write unless the signature is the
expected one.

## A flush for unattended imports

An import pipeline calls `Store.flush` on every run. Two additions would make that safer:

- a mode that refuses anything but adding new entries (no rewrites of existing files beyond the files new entries
  land in), with the full flush left to a person
- a summary in the plan of what changed in meaning, not just which files: entries added, ids assigned, duplicates
  dropped, and text cleaned
