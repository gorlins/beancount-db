"""Main-account resolution and routing keys. See docs/partitions.md."""

from __future__ import annotations

from decimal import Decimal

from beancount.core import account, account_types, data, flags
from beancount.core.interpolate import AUTOMATIC_META
from beancount.core.number import MISSING
from beancount.plugins.implicit_prices import METADATA_FIELD as IMPLICIT_PRICE_META

from .config import Config

__all__ = ["IMPLICIT_PRICE_META", "SYNTHETIC_FLAGS"]

#: Flags beancount itself puts on transactions it synthesizes (padding, summarization, and so on).
SYNTHETIC_FLAGS = frozenset(
    {
        flags.FLAG_PADDING,
        flags.FLAG_SUMMARIZE,
        flags.FLAG_TRANSFER,
        flags.FLAG_CONVERSIONS,
        flags.FLAG_MERGING,
        "U",  # unrealized gains plugin
        "R",  # returns
    }
)


def account_type(name: str, config: Config) -> str | None:
    """``assets``, ``liabilities``, ``equity``, ``income``, or ``expenses``, using the ledger's root names."""
    root = account_types.get_account_type(name)
    for kind, value in config.account_types._asdict().items():
        if value == root:
            return kind
    return None


#: Account types that can own a transaction: where money is held or owed.
OWNER_TYPES = ("assets", "liabilities")
#: Account types a transaction is categorized by. Equity counts, so an opening balance belongs to its account.
CATEGORY_TYPES = ("income", "expenses", "equity")


def can_own(name: str, config: Config) -> bool:
    """True for assets and liabilities. Beancount's balance sheet also includes equity, which is a category here."""
    return account_type(name, config) in OWNER_TYPES


def is_category(name: str, config: Config) -> bool:
    return account_type(name, config) in CATEGORY_TYPES


def fold(name: str, currency: str | None, config: Config | None = None) -> str:
    """The account a posting counts toward when deciding who owns a transaction.

    A trailing currency sub-account folds into its parent (``Assets:Broker:VTI`` holding VTI → ``Assets:Broker``),
    and so does a brokerage's cash sub-account (see :func:`cash_folds`).
    """
    if config is not None and name in config.folds:
        return config.folds[name]
    if currency and len(account.split(name)) > 2 and account.leaf(name) == currency:
        return account.parent(name)
    return name


#: ``open`` metadata that marks an account, and its sub-accounts, as virtual (like ``virtual_accounts``).
VIRTUAL_META = "bdb-virtual"
#: ``open`` metadata naming the ancestor an account counts as, overriding the cash sub-account inference.
PART_OF_META = "bdb-part-of"


def open_settings(entries) -> tuple[frozenset[str], dict[str, str], list[str]]:
    """Per-account settings from ``open`` metadata: virtual accounts, ``part-of`` folds, and problems found."""
    virtual, part_of, problems = set(), {}, []
    for e in entries:
        if not isinstance(e, data.Open) or not e.meta:
            continue
        flag = e.meta.get(VIRTUAL_META)
        if flag is not None:
            if not isinstance(flag, bool):
                problems.append(f"{e.account}: {VIRTUAL_META} must be TRUE or FALSE, not {flag!r}")
            elif flag:
                virtual.add(e.account)
        target = e.meta.get(PART_OF_META)
        if target is not None:
            if not isinstance(target, str) or not e.account.startswith(target + ":"):
                problems.append(f"{e.account}: {PART_OF_META} must name one of its parent accounts, not {target!r}")
            else:
                part_of[e.account] = target
    return frozenset(virtual), part_of, problems


def cash_folds(entries, options_map) -> dict[str, str]:
    """Cash sub-accounts of brokerages, each mapped to its brokerage account.

    A sub-account is a brokerage's cash when its ``open`` directive limits it to operating currencies, and a sibling
    is a commodity sub-account (``Assets:Broker:Cash USD`` next to ``Assets:Broker:VTI VTI``). Like the commodity
    sub-accounts, it then counts as its parent, so trades and their cash live in one folder.
    """
    operating = set(options_map.get("operating_currency") or ())
    if not operating:
        return {}
    opens = {e.account: set(e.currencies or ()) for e in entries if isinstance(e, data.Open)}
    nested = {a: c for a, c in opens.items() if len(account.split(a)) > 2}
    brokerages = {account.parent(a) for a, currencies in nested.items() if account.leaf(a) in currencies}
    return {
        a: account.parent(a)
        for a, currencies in nested.items()
        if currencies and currencies <= operating and account.parent(a) in brokerages
    }


def is_explicit(posting: data.Posting) -> bool:
    """True if the posting's amount was written out rather than interpolated."""
    if posting.units is None or posting.units is MISSING or posting.units.number is MISSING:
        return False
    return not (posting.meta and posting.meta.get(AUTOMATIC_META))


def posting_currency(posting: data.Posting) -> str | None:
    units = posting.units
    if units is None or units is MISSING or units.currency is MISSING:
        return None
    return units.currency


def is_real(name: str, config: Config) -> bool:
    """An asset or liability account that isn't virtual: one with statements of its own."""
    return can_own(name, config) and not config.is_virtual(name)


def owners(postings, config: Config) -> list[str]:
    """Owning accounts from ``(account, currency, explicit)`` triples, sorted.

    The candidates are real asset and liability accounts, folded. Those with an explicit amount win; if none has one,
    all candidates count. Canonical form passes ``explicit=False`` only for the posting it elides, so the result never
    depends on how the input happened to be written. A transaction with no real account is owned by its virtual
    accounts instead (a depreciation of a capitalized purchase belongs to the asset it reduces).
    """
    for eligible in (is_real, can_own):
        candidates = [(a, c, x) for a, c, x in postings if eligible(a, config)]
        if candidates:
            explicit = {fold(a, c, config) for a, c, x in candidates if x}
            return sorted(explicit or {fold(a, c, config) for a, c, _ in candidates})
    return []


def main_account(txn: data.Transaction, config: Config) -> str | None:
    """The balance-sheet account a transaction belongs to, or None when it has no single owner."""
    found = owners([(p.account, posting_currency(p), is_explicit(p)) for p in txn.postings], config)
    return found[0] if len(found) == 1 else None


def routing_key(net: dict[str, Decimal]) -> str:
    """The account a transaction is stored with, from its owning accounts and each one's net cash amount.

    One owner owns it. With several, the first in canonical posting order does: an account money leaves (a negative
    net amount), the first by name. A transfer is stored with the account it came from, and so is a card payment,
    with the checking account that paid it (see "Known limitations" in docs/partitions.md).
    """
    return first_owner(net)


def first_owner(net: dict[str, Decimal]) -> str:
    """The owner money leaves first: the same account canonical posting order puts first."""
    return min(net, key=lambda name: (net[name] >= 0, name))


def account_key(name: str, commodities: set[str], config: Config | None = None) -> str:
    """Routing key for an account directive, folding a commodity or cash sub-account into its parent."""
    if config is not None and name in config.folds:
        return config.folds[name]
    if len(account.split(name)) > 2 and account.leaf(name) in commodities:
        return account.parent(name)
    return name


def key_to_path(key: str) -> str:
    """``Assets:Checking:Bank`` → ``Assets/Checking/Bank``."""
    return "/".join(account.split(key))
