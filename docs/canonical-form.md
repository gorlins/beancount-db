# Canonical form

**Goal:** when two ways of writing an entry mean the same thing to beancount, exactly one of them is correct, and
only that one is stored. Every rule is a pure function of the entry's meaning, so applying it twice changes nothing.

## Entries

- **Identity:** every transaction has a stable `id` (UUID) in its metadata, assigned the first time it's flushed and
  kept from then on.
- **Flag:** written as it is. The one exception is the `txn` keyword, which beancount reads as the `*` flag. Both
  load identically, so `*` is the canonical one.
- **Payee and narration:** whitespace runs collapsed and ends trimmed. An empty payee is omitted rather than written
  as `""`, and so is an empty narration when there's no payee (`2026-11-02 *`).
- **Tags and links:** never on the header line. Each tag and each link gets its own indented line right after the
  header, tags first and then links, each group sorted. Adding or removing a tag then shows up in a diff as one added
  or removed line, and the header line doesn't change.

```beancount
2026-11-02 * "Grocer" "Weekly shop"
  #vacation
  ^receipt-4411
  id: "3f0c2a1e-8d4b-4c6e-9a7f-1b2c3d4e5f60"
  Liabilities:CC:Card                                               -84.12 USD
  Expenses:Food:Groceries
```

Beancount 3 accepts tag and link lines anywhere between the header and the first posting. Some third-party tools,
such as syntax highlighters and other formatters, may not.

### Metadata

These rules apply to transaction and posting metadata alike.

- Keys beginning with an underscore are assumed to be private, and dropped (see
  [Plugins](plugins.md#private-metadata)).
- Keys are sorted, one per line, after any tag and link lines.
- Values have canonical types and forms: dates as `date`, datetimes as ISO-8601 strings (beancount doesn't parse
  datetime literals), numbers as numbers, and strings that look like dates are coerced strictly. Strings use one
  escaping style.

### What isn't preserved

Some beancount syntax is dropped on purpose, because keeping it would make an entry's meaning depend on where it sits:

- **`pushtag` / `poptag`** (and `pushmeta` / `popmeta`). The loader applies them as usual, and each entry is then
  written with the tags and metadata it ended up with. The push and pop directives themselves aren't kept, because
  they make an entry's interpretation depend on which file it's in and where. Every entry has to stand on its own.
- **Comments.** They're ignored. A note about a transaction belongs in metadata on the transaction or posting (for
  example `memo: "..."`), so it's treated as data, survives a flush, and moves with the entry.

## Postings

### Order

Posting order has no meaning to beancount, but people have preferred orders, and those differ by kind of
transaction. So the order is fixed for the shapes beancount-db recognizes, and left as written for everything else:

| Shape                                                             | Order                                                                       |
|-------------------------------------------------------------------|-----------------------------------------------------------------------------|
| **Simple or split:** one main account against categories          | the main account, then categories sorted by account                        |
| **Trade:** a position at cost, cash, and optional fees and gains  | the position at cost, then cash, then fees (Expenses), then gains (Income) |
| **Transfer:** only asset and liability accounts                   | outflows (negative amounts) first, then inflows, each by account            |
| anything else                                                     | as written                                                                  |

Categories are Income, Expenses, and Equity accounts, and virtual accounts count as categories (see
[Main account](partitions.md#main-account)). In every shape the elided posting, if any, goes last.

"As written" is still stable: flush never reorders it, so it never churns. It just isn't unique, because two
transactions with the same meaning can keep different orders. New shapes can be added as they're recognized (see
[semantic transaction types](future.md#semantic-transaction-types)).

### Elision

Whether a posting's amount is written out is a rule, not left to whoever wrote it. At most one posting is elided,
chosen by the first rule that applies:

1. **Gains on a sale.** If the transaction reduces a lot and has exactly one Income posting, the gains posting is
   elided. Each lot's cost and the sale price already say what the gains are, and when a lot isn't fully specified
   (for example a sale at `{}`), the gains depend on which lots the booking picks, so writing them out would pin that
   booking (see [Lots](lots.md)). The cash posting of a trade is always written out: it's the total of the trade,
   the amount reconciled against a statement, and with several lots or several purchases in one transaction it's
   the one number they all add up to.
2. **The category.** If there's exactly one category posting (Income, Expenses, or Equity) and no costs or prices,
   that posting is elided. This covers the usual "account against one category" shape, including an opening balance
   against Equity.
3. **The virtual account.** If there's exactly one posting to a virtual account (an Assets or Liabilities account
   with no statement of its own, such as a clearing account that only links the two sides of a transfer, or a
   capitalized purchase) and no costs or prices, that posting is elided.
4. **Otherwise,** every amount is written out.

An amount beancount interpolated is never persisted unless these rules say to write it.

### Posting flags

Posting flags are kept as data and written before the account, separated by one space. The currency column doesn't
move, so adding or removing a flag never moves the amount.

## Numbers, costs, and prices

- **Precision:** a number keeps the digits it was written with, trailing zeros included, because beancount infers
  balance tolerances from them. Dropping them would change what the ledger means. Each commodity is padded up to its
  most common number of decimals in the ledger, as beancount's display context reports it (2 for `USD` in most
  ledgers), so banks that drop trailing zeros don't cause churn. A `precision` table in the configuration overrides
  this for any commodity. Numbers beancount-db derives itself, such as a total cost multiplied out from a per-unit
  cost, or an amount beancount interpolated, are written with the fewest digits that are exact, and then padded.
- **Cost and price form:** a total (`{{...}}` and `@@`), because the total is what changed hands and what a statement
  shows, and the per-unit number is derived from it. The one exception is a fund pegged to exactly 1.00 of its
  currency (a money market fund), whose cost and price are per unit (`{1.00 USD}`, `@ 1.00 USD`). The pegged 1 is
  written with its currency's precision even when padding is off, because beancount keeps a price only as a quotient
  (`1000.00 / 1000.000000` is a bare `1`), so its digits were never written. A sale's lot spec
  selects lots rather than stating an amount, so it stays as written. [Investment examples](investments.md) shows
  each case.
- **Cost date:** a lot's date is omitted when it equals the transaction date, since beancount fills that in. A date
  written in a lot spec is kept as written, like the rest of the spec.
- Lot specs on reductions follow [Lots](lots.md): they're written as they were specified, never as booked.

## Layout

- Two-space indent for tag, link, metadata, and posting lines.
- **Amounts align on the currency**, following beancount's convention: the commodity starts at a fixed column
  (`currency_column`, default 76, store-wide), and the number ends one space before it. An account too long for the
  column gets exactly two spaces before the number. The layout of an entry never depends on other entries in its
  file, unlike per-file aligners such as bean-format's `align_beancount`. Running bean-format on a store file is
  harmless to the ledger, but `check` then reports the file and the next flush puts the fixed alignment back.
- The cost follows the currency, then the price. Balances and prices align their currency on the same column.
- Directives without amounts (`open`, `close`, `pad`, `note`, `document`, `commodity`) and every metadata line are
  rendered by beancount's own printer.
- One blank line between entries, and the standard two-line header at the top of each file.

## Order within a file

Entries sort by date, then directive type, then their `date` metadata when present (another date for the entry, such
as when a card charge was authorized before it posted; an entry without one counts as its own date), then the time
of day from datetime metadata (`datetime`, `dt`, `dttrade`, or `dtsettle`), then a type-specific key:
transactions by `id`, their guid, as a last resort (by their text if they have none); balances by account; prices
by currency; notes by account and comment. The key never includes source position, so order is canonical, not
inherited.

## Changing the rules

Every rule that has a choice can be switched off in the configuration, so an existing ledger can adopt them one at a
time (see [Configuration](configuration.md)). This document describes the standard profile, with every rule on.

A change to a rule itself, in a new release of beancount-db, rewrites the entries it affects on the next flush. Run
that flush right after upgrading, with no other changes, so the rule change gets a commit of its own. Versioning the
canonical form so this happens automatically is a [future enhancement](future.md#canonical-form-versions).

## Tests

- Every rule has tests for each equivalent way of writing an entry, all rendering to the same bytes.
- Canonical idempotency: `render(parse(render(E))) == render(E)` on fixture ledgers.
- An entry's rendering doesn't change when other entries are added to its file.
- Each recognized shape has a posting-order test, and an unrecognized shape keeps its order.
- `pushtag` blocks and comments flush to entries with the tags applied and the comments gone.

## Open questions

1. **Posting order.** Confirm the per-shape orders, and keeping the written order for unrecognized shapes rather
   than a generic sort.
2. **Elision.** Confirm the four rules. (Decided: a trade's cash is always written out, and a sale's gains are
   elided.)
