# Deduplication

Dropping an entry is only allowed when it's a **provable duplicate**: another entry carries exactly the same
information, so nothing is lost. Each directive type has an explicit rule. An entry that resembles another but isn't
a provable duplicate (a *look-alike*) is either kept or treated as an error, as the rules below say. It's never
dropped.

| Directive                                  | Duplicate when equal                                   | Look-alike -> error                      |
|--------------------------------------------|--------------------------------------------------------|-----------------------------------------|
| Transaction                                | never deduplicated                                     | two transactions with the same `id`     |
| Balance                                    | date, account, amount (number and currency), tolerance | same date and account, different amount |
| Note                                       | date, account, comment                                 | none                                    |
| Document                                   | account, and the same file, or date and file contents  | different file at the same location     |
| Price                                      | date, base, quote, number                              | see edge case 2                         |
| Open, Close, Commodity, Pad, Event, Custom | not deduplicated by beancount-db                       | duplicates are beancount load errors    |

- **Transactions** are never duplicates of each other by content. Two identical charges on the same day are two real
  events. Identity is the `id`, and two transactions sharing one is an error.
- **Balances** are duplicates when they assert the same thing: same account, same day, and the same amount and
  tolerance. Two *different* amounts for the same account and day contradict each other. Beancount would report one
  as a `BalanceError`, which flush ignores (see [Load errors](writing-safely.md#load-errors)), so dedup has to catch
  it as an error.
- **Metadata, tags, and links on duplicates** are merged into the entry that's kept, so a duplicate's extra ones
  aren't lost.
- **Documents** need one directive per file. Two directives of one account that point to the same file are duplicates
  even when their dates differ. The one kept has the date the file's name states (the last day, for a period), or the
  earliest date if none of them has that one. Separate files with the same contents are only duplicates on the same
  date, because the same document can be sent twice. An importer's directive for a file that the account already has
  one for is dropped, whatever the dates.
- Documents are deduplicated before their files are placed, so only the kept directive's file moves into the
  store. A dropped duplicate's file is left where it was, and a copy in a document folder isn't given a directive.
- With `drop_duplicates` off, duplicates are kept and look-alikes aren't checked. Two transactions with the same `id`
  are still an error, because verify matches transactions by `id`.

## Edge cases

1. **Conflicting metadata on otherwise identical entries.** The same balance arrives from two downloads with
   different provenance metadata (download time, source file, or `dtasof`). Strictly, merging would lose one value.
   Decided: error by default, plus a configurable list of *provenance keys* whose values may differ (the first in
   canonical order wins), because they describe where the entry came from rather than what it asserts.
2. **Same-day prices with different numbers.** Two price sources, or a re-fetch after a close was revised, give two
   prices for the same pair and day. Beancount allows several prices per day. Recommendation: keep both, because
   they're not duplicates and this case is legitimate. Cleaning up stale prices is the price fetcher's job.
3. **Balances with a time of day.** An importer can record when a balance was taken (`dtasof`). Two snapshots taken
   at different times on the same day can legitimately differ, but a beancount `balance` asserts the start of the
   day, so they can't both be true. Recommendation: error, and let the importer decide which snapshot to emit for
   that date.

## Tests

Every rule has tests for both a true duplicate (dropped) and each look-alike (kept or error).

## Open questions

1. **Edge cases.** Confirm the recommendations for edge cases 2 and 3 above.
