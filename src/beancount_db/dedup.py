"""Provable duplicates and look-alikes. See docs/deduplication.md."""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from beancount.core import data

from .canonical import ID_KEY, CTxn
from .config import Config
from .documents import name_date, name_period
from .errors import DedupError


@dataclass
class Item:
    """An entry on its way into the store, with its rendering and (for documents) its file's hash."""

    entry: object
    rendered: str = ""
    file_hash: str | None = None
    #: For a document, what identifies its file (see :func:`.documents.file_id`).
    file_id: tuple[int, int] | None = None
    #: For a transaction, the loaded entry it came from.
    source: object = None
    #: For a document, the name to file it under, when that isn't its file's own.
    name: str | None = None


def _document_dates(items: list[Item]) -> dict[int, date]:
    """The date each document directive should have, by the item's ``id()``, where one account has several directives
    for one file: the date the file's name states if one of them has it, or else the earliest."""
    groups = defaultdict(list)
    for item in items:
        if isinstance(item.entry, data.Document) and item.file_id is not None:
            groups[(item.entry.account, item.file_id)].append(item)
    out = {}
    for group in groups.values():
        dates = {i.entry.date for i in group}
        stated = set()
        for name in {os.path.basename(i.entry.filename) for i in group}:
            period = name_period(name, years={y for d in dates for y in (d.year, d.year - 1)})
            stated.add(period.last if period else name_date(name))
        day = min(dates & stated or dates)
        out |= {id(i): day for i in group}
    return out


def _key(item: Item, document_dates: dict[int, date]):
    e = item.entry
    if isinstance(e, data.Balance):
        return ("balance", e.date, e.account, e.amount, e.tolerance)
    if isinstance(e, data.Note):
        return ("note", e.date, e.account, e.comment)
    if isinstance(e, data.Document):
        return ("document", document_dates.get(id(item), e.date), e.account, item.file_hash or e.filename)
    if isinstance(e, data.Price):
        return ("price", e.date, e.currency, e.amount)
    return None


def _meta(item: Item) -> dict:
    e = item.entry
    return e.meta if isinstance(e, CTxn) else (e.meta or {})


def dedup(items: list[Item], config: Config) -> tuple[list[Item], list[Item]]:
    """Drop provable duplicates. Returns (kept, dropped). Raises DedupError for look-alikes."""
    problems = []

    ids = defaultdict(list)
    for item in items:
        if isinstance(item.entry, CTxn) and ID_KEY in item.entry.meta:
            ids[str(item.entry.meta[ID_KEY])].append(item)
    for txn_id, group in ids.items():
        if len(group) > 1:
            problems.append(f"{len(group)} transactions share id {txn_id!r} ({group[0].entry.date})")

    if not config.drop_duplicates:
        if problems:
            raise DedupError(problems)
        return list(items), []

    balances = defaultdict(set)
    for item in items:
        e = item.entry
        if isinstance(e, data.Balance):
            balances[(e.date, e.account, e.amount.currency)].add((e.amount.number, e.tolerance))
    for (d, account, currency), amounts in balances.items():
        if len(amounts) > 1:
            shown = ", ".join(sorted(str(n) for n, _ in amounts))
            problems.append(f"conflicting balances for {account} on {d}: {shown} {currency}")

    document_dates = _document_dates(items)
    groups = defaultdict(list)
    kept, dropped = [], []
    for item in items:
        key = _key(item, document_dates)
        if key is None:
            kept.append(item)
        else:
            groups[key].append(item)
    for key, group in groups.items():
        group.sort(key=lambda i: (i.entry.date != key[1], i.rendered))
        first, rest = group[0], group[1:]
        merged = dict(_meta(first))
        for other in rest:
            for k, v in _meta(other).items():
                if k in merged and merged[k] != v and k not in config.provenance_keys:
                    problems.append(f"duplicate {key[0]} on {key[1]} differs in metadata {k!r}: {merged[k]!r} vs {v!r}")
                merged.setdefault(k, v)
        if rest:
            changes = {"meta": dict(sorted(merged.items()))}
            for name in ("tags", "links"):
                if any(getattr(i.entry, name, None) for i in group):
                    changes[name] = frozenset().union(*(getattr(i.entry, name) or () for i in group))
            first.entry = first.entry._replace(**changes)
            dropped.extend(rest)
        kept.append(first)

    if problems:
        raise DedupError(problems)
    return kept, dropped
