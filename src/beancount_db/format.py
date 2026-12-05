"""Renderer for canonical entries.

Transactions, balances, and prices are rendered here, because their amounts align on a fixed currency column and costs
and prices take a canonical form. Everything else, metadata included, goes through beancount's own printer.
"""

from __future__ import annotations

import io
from decimal import Decimal

from beancount.core import data
from beancount.parser import printer
from beancount.utils.misc_utils import escape_string

from .canonical import CCost, CPosting, CPrice, CTxn
from .config import Config

HEADER = ";; -*- mode: beancount -*-\n; beancount database file\n"


def fmt_number(number: Decimal, currency: str | None, config: Config) -> str:
    """Write ``number`` with the digits it was written with, padded to the currency's precision if it has one.

    Trailing zeros are kept because beancount infers balance tolerances from them, so dropping them would change the
    ledger's meaning. Derived numbers (totals computed from per-unit costs) arrive already reduced to minimal digits.
    """
    if number == 0:
        number = abs(number)
    text = format(number, "f")
    decimals = len(text.split(".")[1]) if "." in text else 0
    precision = config.currency_precision(currency) if currency else None
    if precision is not None and decimals < precision:
        text = format(number.quantize(Decimal(1).scaleb(-precision)), "f")
    return text


def _quote(text: str) -> str:
    return f'"{escape_string(text)}"'


_PRINTER = printer.EntryPrinter()


def _meta_lines(meta: dict, indent: str) -> list[str]:
    """Metadata lines, rendered by beancount's own printer. ``meta`` is already canonical (sorted, private keys
    gone)."""
    oss = io.StringIO()
    _PRINTER.write_metadata(meta, oss, indent)
    return [line.rstrip() for line in oss.getvalue().splitlines()]


def _aligned(prefix: str, number_text: str, currency: str, rest: str, config: Config) -> str:
    """``prefix``, then ``number_text``, then ``currency`` starting at the configured column, then ``rest``."""
    pad = max(2, (config.currency_column - 1) - len(prefix) - len(number_text) - 1)
    return f"{prefix}{' ' * pad}{number_text} {currency}{rest}"


def _cost(cost: CCost, config: Config) -> str:
    parts = []
    if cost.per is not None and cost.total is not None:
        parts.append(f"{fmt_number(cost.per, cost.currency, config)} # {fmt_number(cost.total, cost.currency, config)}")
    elif cost.per is not None:
        parts.append(fmt_number(cost.per, cost.currency, config))
    elif cost.total is not None:
        parts.append(fmt_number(cost.total, cost.currency, config))
    if cost.currency:
        if parts:
            parts[0] = f"{parts[0]} {cost.currency}"
        else:
            parts.append(cost.currency)
    if cost.date is not None:
        parts.append(cost.date.isoformat())
    if cost.label is not None:
        parts.append(_quote(cost.label))
    inner = ", ".join(parts)
    if cost.total is not None and cost.per is None:
        return "{# " + inner + "}" if cost.compound else "{{" + inner + "}}"
    return "{" + inner + "}"


def _price(price: CPrice, config: Config) -> str:
    op = "@@" if price.total else "@"
    return f"{op} {fmt_number(price.number, price.currency, config)} {price.currency}"


def render_posting(p: CPosting, config: Config) -> list[str]:
    prefix = f"  {p.flag} {p.account}" if p.flag else f"  {p.account}"
    if p.units is None:
        line = prefix
    else:
        rest = ""
        if p.cost is not None:
            rest += " " + _cost(p.cost, config)
        if p.price is not None:
            rest += " " + _price(p.price, config)
        number = fmt_number(p.units.number, p.units.currency, config)
        line = _aligned(prefix, number, p.units.currency, rest, config)
    return [line] + _meta_lines(p.meta, "    ")


def render_txn(t: CTxn, config: Config) -> str:
    header = f"{t.date.isoformat()} {t.flag}"
    if t.payee is not None:
        header += " " + _quote(t.payee) + " " + _quote(t.narration)
    elif t.narration:
        header += " " + _quote(t.narration)  # an empty narration with no payee is written as nothing
    marks = [f"#{tag}" for tag in t.tags] + [f"^{link}" for link in t.links]
    if config.tags_and_links == "header":
        header += "".join(f" {m}" for m in marks)
        lines = [header]
    else:
        lines = [header] + [f"  {m}" for m in marks]
    lines += _meta_lines(t.meta, "  ")
    for p in t.postings:
        lines += render_posting(p, config)
    return "\n".join(lines)


def render_directive(entry, config: Config, document_path: str | None = None) -> str:
    """A non-transaction directive. Directives with amounts align them like postings; the rest use beancount's
    printer."""
    d = entry.date.isoformat()
    if isinstance(entry, data.Balance):
        number = fmt_number(entry.amount.number, entry.amount.currency, config)
        if entry.tolerance is not None:
            number += f" ~ {fmt_number(entry.tolerance, None, config)}"
        line = _aligned(f"{d} balance {entry.account}", number, entry.amount.currency, "", config)
    elif isinstance(entry, data.Price):
        number = fmt_number(entry.amount.number, entry.amount.currency, config)
        line = _aligned(f"{d} price {entry.currency}", number, entry.amount.currency, "", config)
    else:
        # The printer doesn't escape these two strings, so escape them first.
        if isinstance(entry, data.Note):
            entry = entry._replace(comment=escape_string(entry.comment))
        elif isinstance(entry, data.Document):
            entry = entry._replace(filename=escape_string(document_path or entry.filename))
        return "\n".join(line.rstrip() for line in printer.format_entry(entry).rstrip("\n").splitlines())
    return "\n".join([line] + _meta_lines(entry.meta, "  "))


def render_file(blocks: list[str], config: Config) -> str:
    body = "\n\n".join(blocks)
    text = HEADER + ("\n" + body + "\n" if body else "")
    return text
