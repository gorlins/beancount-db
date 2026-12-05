# Plugins

How beancount-db treats what plugins add to a ledger.

## Plugin output is persisted on purpose

Flush writes entries *as loaded with plugins applied*. This is intended:

- Everything a plugin derives (flags, links, tags, and metadata) is captured in the files and reviewed in version
  control.
- If a plugin's output is wrong, the diff shows it, and the plugin can be fixed or reworked.
- A plugin written to move old entries onto a new convention works like a source-code migration: load, flush, review
  the diff, and commit. Once every entry follows the convention, the plugin has nothing left to do.
- An expensive plugin can save its work. Its output from an earlier flush is in the files, so it can accept a value
  that's already there instead of computing it again.

A side benefit, and a reasonable end state to aim for: a ledger whose files already hold everything the plugins
would add loads correctly **natively**. The plugins then keep the stored data current rather than being needed to
read it.

## Private metadata

Metadata keys starting with `_` are private and transient, and they are never persisted. Any leading underscore
counts. Plugins that follow this common convention need no knowledge of beancount-db. Beancount's own printer only
drops `__`-prefixed keys (and `filename` and `lineno`), so beancount-db enforces the single-underscore rule itself.

## Convergence, not single-flush idempotency

Plugins run in a fixed order, and the output of a later plugin isn't seen by an earlier one in the same load. Once it
has been persisted, the earlier plugin does see it on the next load, and may change it again. So one flush isn't
necessarily a fixed point:

- **Flush is idempotent on its own output (strict):** flushing what a flush wrote, with nothing else changed,
  writes nothing. This is a guarantee, and verify checks the part of it that matters before every write (see
  [Writing safely](writing-safely.md#plan-verify-and-apply)).
- **Plugin convergence (eventual):** with plugins, repeated flushes should reach a fixed point. Well-designed plugins
  do. If a set of plugins never settles and keeps cycling between states, that's a bug in the plugins.
- `beancount-db check --converge N` flushes a temporary copy of the ledger up to N times and reports whether the
  output stabilizes. If it doesn't, it prints the last flush's plan, which names the files that keep changing. It
  runs even when the store isn't canonical yet, since plugin output that hasn't been persisted makes it so, and the
  command fails if either check does.

## Tests

- A fixture with two order-dependent plugins settles within N flushes.
- `check --converge` reports a deliberately cycling plugin.
- Private metadata never reaches disk.
