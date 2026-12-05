"""Canonical form: turn a loaded entry into the one correct way to write it.

See docs/canonical-form.md and docs/lots.md.

Transactions become :class:`CTxn` objects, which carry the form choices (elided amounts, total or per-unit costs and
prices) that beancount's own data structures don't. Other directives stay beancount entries with canonical metadata.
"""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal

from beancount.core import data
from beancount.core.amount import Amount
from beancount.core.interpolate import AUTOMATIC_META
from beancount.core.number import MISSING, ZERO

from .config import Config
from .errors import CanonicalError
from .route import account_type, can_own, fold, is_category, owners, routing_key

ID_KEY = "id"
_SKIP_META = {"filename", "lineno"}
_DATETIME_KEYS = ("datetime", "dt", "dttrade", "dtsettle")


# ---------------------------------------------------------------------------------------------------------------------
# Data


@dataclass(frozen=True)
class CCost:
    """A cost spec as it will be written. ``per`` and ``total`` are both None for ``{}``."""

    per: Decimal | None
    total: Decimal | None
    currency: str | None
    date: date | None
    label: str | None
    #: Written as ``{# total}`` rather than ``{{total}}``. In ``{# total}`` the per-unit part is left for beancount to
    #: interpolate, while ``{{total}}`` fixes it at zero. Verify checks that canonical form books the same either way.
    compound: bool = False


@dataclass(frozen=True)
class CPrice:
    number: Decimal
    currency: str
    total: bool


@dataclass
class CPosting:
    account: str
    units: Amount | None  # None when elided
    cost: CCost | None = None
    price: CPrice | None = None
    flag: str | None = None
    meta: dict = field(default_factory=dict)
    # Full units even when elided, for ordering and elision decisions.
    full_units: Amount | None = None
    # True when beancount interpolated the amount, that is, the input left it out.
    interpolated: bool = False


@dataclass
class CTxn:
    date: date
    flag: str
    payee: str | None
    narration: str
    tags: list[str]
    links: list[str]
    meta: dict
    postings: list[CPosting]
    main_account: str | None
    #: The account the transaction is stored with (see :func:`beancount_db.route.routing_key`).
    key: str = ""


# ---------------------------------------------------------------------------------------------------------------------
# Metadata


def conform_value(value):
    """Canonical type for a metadata value."""
    if isinstance(value, datetime):
        return value.isoformat()  # beancount doesn't parse datetime literals
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            try:
                return date.fromisoformat(value)
            except ValueError:
                return value
        if re.match(r"\d{4}-\d{2}-\d{2}[T ]\d", value):
            try:
                return datetime.fromisoformat(value).isoformat()
            except ValueError:
                return value
    return value


def canonical_meta(meta: dict | None, sort: bool = True) -> dict:
    """Drop source location and private keys, coerce values, and (unless ``sort`` is off) sort keys."""
    if not meta:
        return {}
    out = {}
    for key in sorted(meta) if sort else meta:
        if key in _SKIP_META or key.startswith("_"):
            continue
        value = meta[key]
        if isinstance(value, dict):
            continue
        out[key] = conform_value(value)
    return out


def clean_text(text: str | None) -> str | None:
    if text is None:
        return None
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------------------------------------------------
# Numbers


def round_derived(number: Decimal) -> Decimal:
    """Round a number derived by multiplication or division, to undo division noise."""
    return number.quantize(Decimal("1e-12")).normalize()


#: A per-unit number with more decimals than this is treated as the inexact result of a division.
_MAX_PER_UNIT_DECIMALS = 12


def _is_exact(per: Decimal) -> bool:
    return per.as_tuple().exponent >= -_MAX_PER_UNIT_DECIMALS


def per_unit(total: Decimal, units: Decimal) -> Decimal | None:
    """The exact per-unit number for ``total`` spread over ``units``, or None when division can't give one."""
    units = abs(units)
    if units == 0:
        return None
    per = total / units
    if not _is_exact(per) or per * units != total:
        return None
    return per


# ---------------------------------------------------------------------------------------------------------------------
# Postings


def _missing(x) -> bool:
    return x is None or x is MISSING


#: Private posting metadata that ties a booked posting to the posting it was booked from, for new entries that have
#: no source line.
SOURCE_META = "__bdb_source__"


def _source_key(posting: data.Posting, txn_file: str | None):
    meta = posting.meta or {}
    if SOURCE_META in meta:
        return ("src", meta[SOURCE_META])
    if meta.get("filename") == txn_file and "lineno" in meta:
        return ("line", meta["lineno"])
    return None


#: A per-unit number that stays per unit: a fund pegged to one unit of its currency, such as a money market fund.
PEGGED = Decimal(1)


def _pegged(currency: str | None, digits_of: Decimal | None, config: Config) -> Decimal:
    """The pegged number written with its currency's precision, so that it reads ``1.00 USD``.

    Beancount stores a price per unit, dividing a written total by the units, and ``1000.00 / 1000.000000`` is a bare
    ``1``. That ``1`` was never written, so it gets the currency's precision, or else the digits of ``digits_of``.
    """
    places = config.known_precision(currency) if currency else None
    if places is not None:
        return PEGGED.quantize(Decimal(1).scaleb(-places))
    if digits_of is not None and digits_of.as_tuple().exponent < 0:
        return PEGGED.quantize(digits_of)
    return PEGGED


def _cost_from_spec(spec: data.CostSpec, units: Decimal, config: Config) -> CCost:
    """A cost as it will be written.

    With ``cost_form = "total"``, a purchase's cost is its total, the amount a statement shows (``{{1000.00 USD}}``),
    unless it's exactly 1 per unit (``{1.00 USD}``, a pegged fund). A reduction's lot spec selects lots rather than
    stating an amount, so it stays as written (see docs/lots.md).
    """
    per = None if _missing(spec.number_per) else spec.number_per
    total = None if _missing(spec.number_total) else spec.number_total
    currency = None if _missing(spec.currency) else spec.currency
    compound = total is not None and _missing(spec.number_per)  # {# x}; {{x}} parses with a zero per-unit number
    if total is not None and per == 0:
        per = None
    if config.cost_form == "total" and units > 0:
        if per is not None and total is None and per != PEGGED:
            per, total = None, per * units
        elif total is not None and per is None and per_unit(total, units) == PEGGED:
            per, total = _pegged(currency, total, config), None
    if per == PEGGED and total is None:
        per = _pegged(currency, per, config)
    keep_compound = compound and per is None and config.cost_form == "as-written"
    return CCost(per, total, currency, spec.date, spec.label, keep_compound)


def _cost_from_booked(cost: data.Cost, units: Decimal, txn_date: date, config: Config) -> CCost:
    lot_date = None if cost.date == txn_date else cost.date
    if cost.number == PEGGED:
        return CCost(_pegged(cost.currency, cost.number, config), None, cost.currency, lot_date, cost.label)
    if config.cost_form != "total" and _is_exact(cost.number):
        return CCost(cost.number, None, cost.currency, lot_date, cost.label)
    return CCost(None, round_derived(abs(cost.number * units)), cost.currency, lot_date, cost.label)


def _price(price: Amount | None, units: Decimal, config: Config) -> CPrice | None:
    """A price as it will be written.

    With ``cost_form = "total"``, a price is its total (``@@``), the amount that changed hands, unless it's exactly 1
    per unit. Otherwise it's per unit when the per-unit number is exact. Beancount stores every price per unit,
    dividing an ``@@`` total by the units, so an inexact quotient means the price was written as a total.
    """
    if price is None or _missing(price.number):
        return None
    if price.number == PEGGED:
        return CPrice(_pegged(price.currency, price.number, config), price.currency, False)
    if config.cost_form != "total" and _is_exact(price.number):
        return CPrice(price.number, price.currency, False)
    return CPrice(round_derived(abs(price.number * units)), price.currency, True)


def _merge_meta(postings: list[data.Posting]) -> dict:
    merged: dict = {}
    for p in postings:
        for k, v in (p.meta or {}).items():
            if k in merged and merged[k] != v and not (k in _SKIP_META or k.startswith("_")):
                raise CanonicalError(f"conflicting posting metadata {k!r} across booked lots: {merged[k]!r} vs {v!r}")
            merged.setdefault(k, v)
    return merged


def _postings(txn: data.Transaction, raw: data.Transaction | None, config: Config) -> list[CPosting]:
    """Collapse booked postings back to their source postings, restoring lot specs as written."""
    txn_file = (txn.meta or {}).get("filename")
    raw_by_source = {}
    if raw is not None:
        raw_file = (raw.meta or {}).get("filename")
        for p in raw.postings:
            k = _source_key(p, raw_file)
            if k is not None:
                raw_by_source[k] = p

    groups: dict[object, list[data.Posting]] = defaultdict(list)
    order: list[object] = []
    for i, p in enumerate(txn.postings):
        key = _source_key(p, txn_file) or ("pos", i)
        if key not in groups:
            order.append(key)
        groups[key].append(p)

    result = []
    for key in order:
        group = groups[key]
        first = group[0]
        if _missing(first.units):
            raise CanonicalError(f"posting to {first.account} has no amount; entries must be booked before a flush")
        with_cost = [p for p in group if p.cost is not None]
        if with_cost:
            if len(with_cost) != len(group) or len({(p.account, p.units.currency) for p in group}) != 1:
                raise CanonicalError(f"booked postings for {first.account} don't share one account and commodity")
            total_units = sum((p.units.number for p in group), ZERO)
            prices = {p.price for p in group}
            if len(prices) != 1:
                raise CanonicalError(f"booked lots of {first.account} have different prices")
            raw_p = raw_by_source.get(key)
            if isinstance(first.cost, data.CostSpec):
                cost = _cost_from_spec(first.cost, total_units, config)
            elif raw_p is not None and isinstance(raw_p.cost, data.CostSpec):
                raw_units = raw_p.units
                if (
                    raw_p.account != first.account
                    and fold(raw_p.account, first.units.currency, config)
                    != fold(first.account, first.units.currency, config)
                ) or (not _missing(raw_units) and not _missing(raw_units.number) and raw_units.number != total_units):
                    raise CanonicalError(
                        f"a plugin changed the booked postings of {first.account}; the lot spec can't be restored"
                    )
                cost = _cost_from_spec(raw_p.cost, total_units, config)
            elif len(group) == 1:
                cost = _cost_from_booked(first.cost, total_units, txn.date, config)
            else:
                raise CanonicalError(f"can't recover the lot spec for {first.account}: source line not found")
            meta = _merge_meta(group)
            result.append(
                CPosting(
                    account=first.account,
                    units=Amount(total_units, first.units.currency),
                    cost=cost,
                    price=_price(first.price, total_units, config),
                    flag=first.flag,
                    meta=canonical_meta(meta, config.sort_metadata),
                )
            )
        else:
            for p in group:
                units = p.units
                if (p.meta or {}).get(AUTOMATIC_META):
                    # Beancount filled this amount in; undo division noise from inexact per-unit costs.
                    units = Amount(round_derived(units.number), units.currency)
                result.append(
                    CPosting(
                        account=p.account,
                        units=units,
                        price=_price(p.price, p.units.number, config),
                        flag=p.flag,
                        meta=canonical_meta(p.meta, config.sort_metadata),
                        interpolated=bool((p.meta or {}).get(AUTOMATIC_META)),
                    )
                )
    for p in result:
        p.full_units = p.units
    return result


def _weight(p: CPosting) -> Amount | None:
    """Weight of a posting, or None when it's held at a cost with no number written out."""
    units = p.full_units
    if p.cost is not None:
        if p.cost.total is not None:
            sign = 1 if units.number >= 0 else -1
            return Amount(sign * p.cost.total, p.cost.currency)
        if p.cost.per is not None:
            return Amount(units.number * p.cost.per, p.cost.currency)
        return None
    if p.price is not None:
        number = p.price.number if p.price.total else units.number * p.price.number
        if p.price.total:
            number = number if units.number >= 0 else -number
        return Amount(number, p.price.currency)
    return units


def _residual_matches(postings: list[CPosting], elided: CPosting) -> bool:
    """True if the other postings' weights leave exactly the elided posting's amount in one currency."""
    totals: dict[str, Decimal] = defaultdict(Decimal)
    for p in postings:
        if p is elided:
            continue
        w = _weight(p)
        if w is None:
            return False
        totals[w.currency] += w.number
    nonzero = {c: n for c, n in totals.items() if n != 0}
    units = elided.full_units
    return set(nonzero) <= {units.currency} and -nonzero.get(units.currency, ZERO) == units.number


def _choose_elided(postings: list[CPosting], config: Config) -> CPosting | None:
    has_cost_or_price = any(p.cost is not None or p.price is not None for p in postings)
    plain = [p for p in postings if p.cost is None and p.price is None]

    # 1. Gains on a sale: the one income posting of a transaction that reduces a lot. Cash is always written out.
    reductions = [p for p in postings if p.cost is not None and p.full_units.number < 0]
    if reductions:
        income = [p for p in plain if account_type(p.account, config) == "income"]
        unspecified = any(p.cost.per is None and p.cost.total is None for p in reductions)
        if len(income) == 1 and (unspecified or _residual_matches(postings, income[0])):
            return income[0]
    if has_cost_or_price:
        return None
    # 2. The category.
    categories = [p for p in postings if is_category(p.account, config)]
    if len(categories) == 1 and _residual_matches(postings, categories[0]):
        return categories[0]
    # 3. The virtual account.
    virtual = [p for p in postings if config.is_virtual(p.account)]
    if len(virtual) == 1 and _residual_matches(postings, virtual[0]):
        return virtual[0]
    return None


def _sort_key(p: CPosting):
    units = p.full_units
    return (p.account, units.currency, units.number)


def _order(postings: list[CPosting], main: str | None, elided: CPosting | None, config: Config) -> list[CPosting]:
    if config.posting_order == "as-written":
        return list(postings)
    rest = [p for p in postings if p is not elided]

    def is_main(p):
        return main is not None and fold(p.account, p.full_units.currency, config) == main

    mains = [p for p in rest if is_main(p)]
    others = [p for p in rest if not is_main(p)]
    has_cost = any(p.cost is not None for p in rest) or (elided is not None and elided.cost is not None)

    if main is not None and has_cost:
        # Trade: position at cost, cash, fees, gains, then anything else as written.
        at_cost = sorted((p for p in mains if p.cost is not None), key=_sort_key)
        cash = sorted((p for p in mains if p.cost is None), key=_sort_key)
        kind = {id(p): account_type(p.account, config) for p in others}
        fees = sorted((p for p in others if kind[id(p)] == "expenses"), key=_sort_key)
        gains = sorted((p for p in others if kind[id(p)] == "income"), key=_sort_key)
        leftover = [p for p in others if kind[id(p)] not in ("expenses", "income")]
        ordered = at_cost + cash + fees + gains + leftover
    elif main is not None and all(is_category(p.account, config) or config.is_virtual(p.account) for p in others):
        # Simple or split: the main account, then categories (virtual accounts count as categories).
        ordered = sorted(mains, key=_sort_key) + sorted(others, key=_sort_key)
    elif main is None and all(can_own(p.account, config) for p in postings):
        # Transfer: outflows first, then by account. Routing stores it with the first one.
        ordered = sorted(rest, key=lambda p: (p.full_units.number >= 0, _sort_key(p)))
    else:
        ordered = rest
    if elided is not None:
        ordered.append(elided)
    return ordered


# ---------------------------------------------------------------------------------------------------------------------
# Entries


def canonical_txn(txn: data.Transaction, raw: data.Transaction | None, config: Config, new_id=None) -> CTxn:
    meta = canonical_meta(txn.meta, config.sort_metadata)
    if ID_KEY not in meta and config.assign_ids:
        meta[ID_KEY] = new_id() if new_id else str(uuid.uuid4())
        if config.sort_metadata:
            meta = dict(sorted(meta.items()))
    postings = _postings(txn, raw, config)
    # Routing always follows the canonical elision rules, so where a transaction is stored never depends on how its
    # input was written.
    canonical_elided = _choose_elided(postings, config)
    if config.elision == "canonical":
        elided = canonical_elided
    else:
        interpolated = [p for p in postings if p.interpolated]
        elided = interpolated[0] if len(interpolated) == 1 else None
    found = owners([(p.account, p.full_units.currency, p is not canonical_elided) for p in postings], config)
    main = found[0] if len(found) == 1 else None
    if not found:
        # Only categories (income against expenses, say): stored with the first account money leaves.
        found = sorted({fold(p.account, p.full_units.currency, config) for p in postings})
    net = {name: ZERO for name in found}
    for p in postings:
        owner = fold(p.account, p.full_units.currency, config)
        if owner in net and p.cost is None:
            net[owner] += p.full_units.number
    if elided is not None:
        elided.units = None
    key = routing_key(net)
    if config.clean_text:
        payee, narration = clean_text(txn.payee) or None, clean_text(txn.narration) or ""
    else:
        payee, narration = txn.payee, txn.narration or ""
    return CTxn(
        date=txn.date,
        flag=txn.flag,
        payee=payee,
        narration=narration,
        tags=sorted(txn.tags or ()),
        links=sorted(txn.links or ()),
        meta=meta,
        postings=_order(postings, main, elided, config),
        main_account=main,
        key=key,
    )


def canonical_directive(entry, config: Config):
    """Canonical form of a non-transaction directive: canonical metadata, cleaned text."""
    entry = entry._replace(meta=canonical_meta(entry.meta, config.sort_metadata))
    if isinstance(entry, data.Note) and config.clean_text:
        entry = entry._replace(comment=clean_text(entry.comment))
    if hasattr(entry, "tags") and entry.tags is not None:
        entry = entry._replace(tags=frozenset(entry.tags))
    return entry


def datetime_key(meta: dict) -> str:
    for key in _DATETIME_KEYS:
        if key in meta:
            v = meta[key]
            return v.isoformat() if isinstance(v, (date, datetime)) else str(v)
    return ""


#: Metadata with another date for the entry, such as when a card charge was authorized before it posted.
DATE_KEY = "date"


def within_day_key(meta: dict, day: date) -> tuple[str, str]:
    """Order among entries of one day: the ``date`` metadata (the entry's own date when it has none), then the time
    of day from datetime metadata."""
    other = meta.get(DATE_KEY)
    if other is None:
        other = day
    return (other.isoformat() if isinstance(other, (date, datetime)) else str(other), datetime_key(meta))


_TYPE_ORDER = {data.Open: -2, data.Balance: -1, data.Document: 1, data.Close: 2}


def sort_key(entry, rendered: str):
    """Canonical order within a file. Never depends on source position."""
    if isinstance(entry, CTxn):
        # The id (a guid) is the last resort. Only a transaction without one (assign_ids off) falls back to its text.
        when = within_day_key(entry.meta, entry.date)
        return (entry.date, 0, when, "", str(entry.meta.get(ID_KEY, "")), rendered)
    type_order = _TYPE_ORDER.get(type(entry), 0)
    if isinstance(entry, data.Price):
        sub = entry.currency
    elif isinstance(entry, data.Note):
        sub = (entry.account, entry.comment)
    else:
        sub = getattr(entry, "account", "")
    return (entry.date, type_order, within_day_key(entry.meta or {}, entry.date), str(sub), "", rendered)
