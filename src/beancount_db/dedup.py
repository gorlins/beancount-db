"""Provable duplicates and look-alikes. See docs/deduplication.md."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from beancount.core import data

from .canonical import ID_KEY, CTxn
from .config import Config
from .errors import DedupError


@dataclass
class Item:
    """An entry on its way into the store, with its rendering and (for documents) its file's hash."""

    entry: object
    rendered: str = ""
    file_hash: str | None = None
    #: For a transaction, the loaded entry it came from.
    source: object = None
    #: For a document, the name to file it under, when that isn't its file's own.
    name: str | None = None


def _key(item: Item):
    e = item.entry
    if isinstance(e, data.Balance):
        return ("balance", e.date, e.account, e.amount, e.tolerance)
    if isinstance(e, data.Note):
        return ("note", e.date, e.account, e.comment)
    if isinstance(e, data.Document):
        return ("document", e.date, e.account, item.file_hash or e.filename)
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

    groups = defaultdict(list)
    kept, dropped = [], []
    for item in items:
        key = _key(item)
        if key is None:
            kept.append(item)
        else:
            groups[key].append(item)
    for key, group in groups.items():
        group.sort(key=lambda i: i.rendered)
        first, rest = group[0], group[1:]
        merged = dict(_meta(first))
        for other in rest:
            for k, v in _meta(other).items():
                if k in merged and merged[k] != v and k not in config.provenance_keys:
                    problems.append(f"duplicate {key[0]} on {key[1]} differs in metadata {k!r}: {merged[k]!r} vs {v!r}")
                merged.setdefault(k, v)
        if rest:
            first.entry = first.entry._replace(meta=dict(sorted(merged.items())))
            dropped.extend(rest)
        kept.append(first)

    if problems:
        raise DedupError(problems)
    return kept, dropped
