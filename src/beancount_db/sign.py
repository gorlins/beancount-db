"""Ledger signatures: one hash of everything the loaded ledger means. See docs/signatures.md.

Two ledgers with the same signature load to the same entries, as Python sees them, wherever and however those entries
are written. The signature ignores:

- where an entry is written (``filename`` and ``lineno``), and the order of entries
- the order of postings within a transaction, and of tags and links (beancount gives them no meaning)
- how a number is written: ``1.5`` and ``1.50`` are equal Decimals
- private metadata (keys starting with ``_``, such as ``__automatic__`` on interpolated postings)
- where a document's file is, as long as its contents are the same

It's built like beancount's ``compare.hash_entry``, which sorts list fields the same way but hashes source locations
or no metadata at all, and hashes numbers as written.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from datetime import date, datetime
from decimal import Decimal

from beancount.core import data

#: Metadata keys that say where an entry was written rather than what it is.
_LOCATION_KEYS = frozenset({"filename", "lineno"})


def _number(n: Decimal) -> str:
    if not n.is_finite():
        return str(n)
    n = n.normalize()
    return "0" if n == 0 else format(n, "f")


def _file_digest(path: str) -> str:
    try:
        with open(path, "rb") as f:
            return "file:" + hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return "path:" + path


def _digest(value) -> str:
    """A stable hex digest of a value from a loaded entry."""
    h = hashlib.sha256()

    def put(tag: str, text: str):
        h.update(f"{tag}:{len(text)}:{text};".encode())

    if value is None:
        put("none", "")
    elif isinstance(value, bool):
        put("bool", str(value))
    elif isinstance(value, Decimal):
        put("dec", _number(value))
    elif isinstance(value, (int, float)):
        put("dec", _number(Decimal(str(value))))
    elif isinstance(value, str):
        put("str", value)
    elif isinstance(value, (date, datetime)):
        put("date", value.isoformat())
    elif isinstance(value, dict):
        for key in sorted(value):
            if key in _LOCATION_KEYS or str(key).startswith("_"):
                continue
            put("key", str(key))
            put("val", _digest(value[key]))
    elif isinstance(value, (list, set, frozenset)):
        for sub in sorted(_digest(v) for v in value):  # order carries no meaning, as in beancount's hash_entry
            put("item", sub)
    elif isinstance(value, data.Document):
        for name, sub in zip(value._fields, value, strict=True):
            put("field", name)
            put("val", _file_digest(sub) if name == "filename" else _digest(sub))
    elif isinstance(value, tuple) and hasattr(value, "_fields"):
        put("type", type(value).__name__)
        for name, sub in zip(value._fields, value, strict=True):
            if name == "diff_amount":  # a balance check's result, not part of the entry
                continue
            put("field", name)
            put("val", _digest(sub))
    elif isinstance(value, tuple):
        for sub in value:
            put("item", _digest(sub))
    elif isinstance(value, type):
        put("type", value.__name__)  # MISSING and similar sentinels
    else:
        put(type(value).__name__, str(value))
    return h.hexdigest()


def entry_digest(entry) -> str:
    """The signature of one entry."""
    return _digest(entry)


def signature(entries) -> str:
    """The signature of a ledger: a SHA-256 over the sorted digests of all its entries."""
    h = hashlib.sha256()
    for d in sorted(entry_digest(e) for e in entries):
        h.update(d.encode())
    return h.hexdigest()


def diff(before, after) -> tuple[list, list]:
    """Entries only in ``before``, and entries only in ``after``, matched by digest (duplicates counted)."""
    remaining = Counter(entry_digest(e) for e in after)
    gone = []
    for e in before:
        d = entry_digest(e)
        if remaining[d]:
            remaining[d] -= 1
        else:
            gone.append(e)
    left = Counter(entry_digest(e) for e in before)
    new = []
    for e in after:
        d = entry_digest(e)
        if left[d]:
            left[d] -= 1
        else:
            new.append(e)
    return gone, new
