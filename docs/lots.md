# Lots

How beancount-db writes postings held at cost, so that a lot selection is stored the way it was specified rather than
the way beancount happened to book it.

## The problem

Beancount *books* reductions when it loads a ledger. A sale written with an empty cost spec comes back as one posting
per lot it drew from, each with a full cost and date:

```beancount
; as written
2021-01-02 * "Sell"
  Assets:Broker:VTI                                         -15 VTI {} @ 150.00 USD
  Assets:Broker:Cash                                    2250.00 USD
  Income:Gains

; as loaded with FIFO booking
2021-01-02 * "Sell"
  Assets:Broker:VTI         -10 VTI {100.00 USD, 2020-01-02} @ 150.00 USD
  Assets:Broker:VTI          -5 VTI {120.00 USD, 2020-02-02} @ 150.00 USD
  Assets:Broker:Cash                                    2250.00 USD
  Income:Gains                                          -650.00 USD
```

Writing the loaded form back would turn an unspecified sale into a hand-specified one. The booking method's choice
gets frozen into the file, and if earlier history later changes (a late import of an older purchase, say), the
frozen lots no longer follow the booking method and may not even exist.

One workaround is a post-processing step: for a transaction carrying an importer's "lots not selected yet" marker
in its metadata, merge the booked reduction postings for each account and commodity back into a single `{}` posting.
That works for an importer that sets such a marker, but:

- It depends on a marker string from one importer.
- A lot someone *did* specify is either frozen as booked (no marker) or erased back to `{}` (marker present).
- It merges all reductions of a commodity in an account, even when they came from separate source postings.
- It assumes every merged posting has the same price, and picks one flag and merges metadata arbitrarily.

## Design: store the lot spec, never the booking

The cost spec is input. The booking is a result, recomputed on every load. So beancount-db writes each posting's cost
spec exactly as it was specified:

- `{}` stays `{}`, and a partly specified spec (for example only a date) stays partly specified.
- A fully specified lot, whether a person wrote it or an importer built it in code, is kept as it is.
- New entries from an importer haven't been loaded yet, so they still carry their cost spec, and it's written as is.
- A reduction's spec keeps the form it was written in, per unit or total, since it selects lots. Its components are
  in a fixed order, and its date is omitted when it equals the transaction date. A purchase's cost, which states an
  amount, is written as a total (see [Numbers, costs, and prices](canonical-form.md#numbers-costs-and-prices)). [Investment examples](investments.md) shows purchases and sales side
  by side.

**How the spec is recovered.** Every booked posting keeps its source posting's filename and line number in its
metadata. Flush parses the store without booking, which gives the cost specs as written, and maps each group of booked
postings back to the source posting it came from. That replaces the merge-by-commodity heuristic, and it works for any
importer and any booking method. (Checked against beancount 3.2.3.)

**What it means for other rules:**

- The gains posting of a sale is elided, which matters most when a reduction's cost isn't fully specified, because
  then its amount depends on booking (see [Elision](canonical-form.md#elision)).
- Verify books the rendered store again and requires the same booked positions as the input. Within one flush the
  history doesn't change, so the written spec must book to exactly the same lots.

## Issues to decide

1. **Plugins that change booked postings.** If a plugin modifies a posting that has a cost (its account, units, or
   cost), restoring the spec as written would undo the plugin's change. Implemented: the spec is restored only when
   the booked postings still have the source posting's account and add up to its units, and the flush fails
   otherwise. A plugin that changes only a lot's cost isn't detected by that check, but verify catches it, because the
   re-booked store then has different lots than the input.
2. **Pinning lots in closed periods.** With unspecified lots, a past sale's gains can change when older history is
   edited or imported late, even after a tax return used them. Proposal: an explicit `pin-lots --before DATE`
   command that writes out the booked lots for closed periods, as one reviewable change like compaction. Flush never
   pins on its own.
3. **Importers' "lots not selected yet" markers.** With this design flush doesn't need such metadata. An importer
   that emits one could stop, and existing copies could be removed in a one-time cleanup, or kept as a reminder to
   select lots by hand.
4. **Empty specs on purchases.** A purchase written `{}` gets its cost by interpolation from the transaction's other
   postings. Should the canonical form keep `{}` there too, or write out the cost? Writing it out matches how
   purchases are usually recorded, and it depends only on the transaction itself, not on other history. For now the
   implementation keeps every spec as written, `{}` included.

## Tests

- A `{}` sale booked across several lots flushes back to one `{}` posting with the gains elided.
- A fully specified sale, and one specified only by date, flush unchanged.
- Two separate reductions of the same commodity in one transaction stay separate.
- A plugin that changes a booked posting makes the flush fail.
- The rendered store books to the same positions as the input.
