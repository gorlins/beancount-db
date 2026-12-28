"""Store configuration, read from ``beancount-db.toml`` next to the index file. See docs/configuration.md."""

from __future__ import annotations

import re
import textwrap
import tomllib
from dataclasses import MISSING, dataclass, field, fields, replace
from pathlib import Path

from beancount.core.account_types import DEFAULT_ACCOUNT_TYPES, AccountTypes
from beancount.core.display_context import Precision
from beancount.parser import options

from .errors import ConfigError

CONFIG_NAME = "beancount-db.toml"

#: Setting groups, in the order the docs and generated files list them.
OPINIONS = "Canonical form"
LAYOUT = "Layout and housekeeping"
LEDGER = "About this ledger"
COMPACTION = "Compaction"
SAFETY = "Safety"
IMPORT = "Importing"
GROUPS = (OPINIONS, LAYOUT, LEDGER, COMPACTION, SAFETY, IMPORT)

#: Settings that take one of a few strings, and the values they allow. The first value is the default.
CHOICES = {
    "tags_and_links": ("lines", "header"),
    "posting_order": ("canonical", "as-written"),
    "elision": ("canonical", "as-written"),
    "cost_form": ("total", "as-written"),
    "document_directives": ("partition", "account-file"),
}


def _setting(default, doc: str, group: str, gentle=MISSING, factory=None):
    """A configuration field. ``gentle`` is its value in the least-disruptive profile, for settings that are
    opinions."""
    meta = {"doc": doc, "group": group}
    if gentle is not MISSING:
        meta["gentle"] = gentle
    if factory is not None:
        return field(default_factory=factory, metadata=meta)
    return field(default=default, metadata=meta)


@dataclass(frozen=True)
class Config:
    """Every setting, with its default. The defaults are the standard (most opinionated) profile."""

    # Canonical form. Each switch turns one rule off, so a ledger can adopt the rules one at a time.
    tags_and_links: str = _setting(
        "lines",
        "Where tags and links go: 'lines' puts each on its own line after the header, so adding one is a one-line "
        "diff; 'header' keeps them on the header line, as beancount's printer does.",
        OPINIONS,
        gentle="header",
    )
    assign_ids: bool = _setting(
        True, "Give every transaction without an `id` a new UUID in its metadata.", OPINIONS, gentle=False
    )
    clean_text: bool = _setting(
        True,
        "Collapse runs of whitespace in payees, narrations, and note comments, and omit an empty payee.",
        OPINIONS,
        gentle=False,
    )
    sort_metadata: bool = _setting(
        True, "Sort metadata keys. When off, keys keep the order they were written in.", OPINIONS, gentle=False
    )
    posting_order: str = _setting(
        "canonical",
        "Posting order: 'canonical' orders postings by the transaction's shape (main account first, then categories; "
        "position, cash, fees, then gains for a trade; outflow first for a transfer); 'as-written' keeps the input's "
        "order.",
        OPINIONS,
        gentle="as-written",
    )
    elision: str = _setting(
        "canonical",
        "Which posting's amount is left out: 'canonical' picks it by rule (gains on a sale, else the "
        "only category, else the only virtual-account posting); 'as-written' leaves out the one the input left out.",
        OPINIONS,
        gentle="as-written",
    )
    cost_form: str = _setting(
        "total",
        "Cost and price form: 'total' writes a purchase's cost and every price as the total that changed hands "
        "({{...}} and @@), the amount a statement shows, except a per-unit amount of exactly 1 (a money market fund "
        "pegged to 1.00), which stays per unit; a sale's lot spec stays as written. 'as-written' keeps the form of "
        "a cost as written, including {# ...}, and writes a price per unit when it's exact, since beancount doesn't "
        "keep the written form of a price.",
        OPINIONS,
        gentle="as-written",
    )
    pad_precision: bool = _setting(
        True,
        "Pad each number with zeros to its commodity's precision (see `precision`). Written digits are never "
        "removed either way.",
        OPINIONS,
        gentle=False,
    )
    manage_documents: bool = _setting(
        True,
        "Move the files `document` directives point to into the store, at `<account>/<YYYY>/docs/`. When off, files "
        "stay where they are and directives point to them with a relative path.",
        LAYOUT,
        gentle=False,
    )
    document_directives: str = _setting(
        "partition",
        "Where `document` directives go: 'partition' puts each in the file that holds its account's transactions for "
        "its date; 'account-file' puts them with the account's other directives (see `account_file`).",
        LAYOUT,
        gentle="account-file",
    )
    scan_documents: bool = _setting(
        True,
        "Add a `document` directive for each file in an account's `<YYYY>/docs/` folders that has none, dated by the "
        "date its name starts with, or the last day of the period it starts with (`2026-Q1.statement.pdf`).",
        LAYOUT,
        gentle=False,
    )
    drop_duplicates: bool = _setting(
        True,
        "Drop provable duplicates (identical balances, prices, notes, and documents) and fail on look-alikes. When "
        "off, duplicates are kept and look-alikes aren't checked.",
        LAYOUT,
        gentle=False,
    )
    remove_empty_folders: bool = _setting(
        True, "Remove folders under the store root that a flush leaves with no files.", LAYOUT, gentle=False
    )

    # About this ledger.
    virtual_accounts: tuple[str, ...] = _setting(
        (),
        "Asset and liability accounts, and their sub-accounts, with no statement of their own: clearing accounts "
        "that link the two sides of a transfer, capitalized purchases, and the like. They're treated like "
        "categories: a transaction is stored with its real account, and a virtual account's posting can be the one "
        "left out. A transaction with no real account is stored with its virtual one.",
        LEDGER,
    )
    provenance_keys: tuple[str, ...] = _setting(
        (),
        "Metadata keys that record where an entry came from rather than what it says. Duplicates may differ in "
        "these keys; the first in canonical order is kept.",
        LEDGER,
    )
    precision: dict[str, int] = _setting(
        None,
        "Decimal places per commodity, for example { USD = 2 }. Overrides the precision inferred from the ledger "
        "(the most common number of decimals for each commodity).",
        LEDGER,
        factory=dict,
    )
    currency_column: int = _setting(
        76, "The column (counting from 1) where the currency of every amount starts.", LEDGER
    )
    index: str = _setting(
        "db.bdb", "The index file that includes every store file, relative to the store root.", LEDGER
    )
    account_file: str = _setting(
        "account.bdb",
        "The file in each account's folder that holds the account's own directives: open, close, balance, pad, and "
        "note, and document too if `document_directives` says so. Changing it moves them to files of the new name on "
        "the next flush.",
        LEDGER,
    )

    # Compaction.
    compact_quarter_limit: int = _setting(
        250,
        "Merge a past year's months into a quarter when the quarter has at most this many transactions.",
        COMPACTION,
    )
    compact_year_limit: int = _setting(
        300,
        "Merge a past year's partitions into the year when the year has at most this many transactions.",
        COMPACTION,
    )
    split_limit: int = _setting(
        500,
        "`split` splits a quarter or year file with more than this many transactions. Well above the merge limits, so "
        "a partition near one doesn't flip between being merged and split.",
        COMPACTION,
    )

    # Safety.
    ignorable_errors: tuple[str, ...] = _setting(
        ("BalanceError",), "Load errors, by class name, that don't stop a flush.", SAFETY
    )

    # Importing.
    import_id_keys: tuple[str, ...] = _setting(
        (),
        "Metadata keys importers set to a source's own id for a statement line, such as OFX's `fitid` or Plaid's "
        "`plaid_id`, on a posting or on the transaction. When importing, a line with the same id as a posting in the "
        "ledger, in the statement's account, is that posting, whatever its date or amount. A line that matches a "
        "posting with another value for the same key is an error.",
        IMPORT,
    )
    import_documents: bool = _setting(
        True,
        "When importing, record each source file with a `document` directive, unless it has one. With "
        "`manage_documents` on, that also files it at `<account>/<YYYY>/docs/`, so `--archive` isn't needed.",
        IMPORT,
        gentle=False,
    )

    # Set from the loaded ledger by :meth:`for_ledger`, never from the file.
    #: The ledger's account root names (``option "name_assets"`` and so on).
    account_types: AccountTypes = field(default=DEFAULT_ACCOUNT_TYPES, metadata={"runtime": True})
    #: The most common number of decimals per commodity in the ledger, as beancount's display context reports it.
    ledger_precision: dict[str, int] = field(default_factory=dict, metadata={"runtime": True})
    #: Sub-accounts that count as another account: inferred cash sub-accounts of brokerages, and accounts whose
    #: ``open`` has ``bdb-part-of`` (see ``route.cash_folds`` and ``route.open_settings``).
    folds: dict[str, str] = field(default_factory=dict, metadata={"runtime": True})
    #: Accounts whose ``open`` has ``bdb-virtual: TRUE``, in addition to ``virtual_accounts``.
    virtual_opens: frozenset[str] = field(default_factory=frozenset, metadata={"runtime": True})

    def __post_init__(self):
        for name, allowed in CHOICES.items():
            if getattr(self, name) not in allowed:
                raise ConfigError(f"{name} must be one of {', '.join(map(repr, allowed))}, not {getattr(self, name)!r}")
        for f in settings():
            value = getattr(self, f.name)
            if f.type == "bool" and not isinstance(value, bool):
                raise ConfigError(f"{f.name} must be true or false, not {value!r}")
            if f.type == "int" and (isinstance(value, bool) or not isinstance(value, int)):
                raise ConfigError(f"{f.name} must be a whole number, not {value!r}")
        name = self.account_file
        plain = isinstance(name, str) and "/" not in name and "\\" not in name and name.endswith(".bdb")
        if not plain or name[0] in ".0123456789":  # a digit could clash with a partition, a dot hides the file
            raise ConfigError(
                f"account_file must be a plain file name ending in .bdb that doesn't start with a dot or a digit, "
                f"not {name!r}"
            )

    def for_ledger(self, options_map) -> Config:
        """This configuration with the account types and precision of a loaded ledger."""
        inferred = {}
        dcontext = options_map.get("dcontext")
        if dcontext is not None:
            for currency, ccontext in dcontext.ccontexts.items():
                digits = ccontext.get_fractional(Precision.MOST_COMMON)
                if currency != "__default__" and digits is not None:
                    inferred[currency] = digits
        return replace(self, account_types=options.get_account_types(options_map), ledger_precision=inferred)

    def currency_precision(self, currency: str) -> int | None:
        """Decimal places to pad ``currency`` amounts to, or None when there's nothing to go by."""
        if not self.pad_precision:
            return None
        return self.known_precision(currency)

    def known_precision(self, currency: str) -> int | None:
        """Decimal places for ``currency`` from `precision` or the ledger, whether or not padding is on."""
        if currency in self.precision:
            return self.precision[currency]
        return self.ledger_precision.get(currency)

    def is_virtual(self, account: str) -> bool:
        """Listed in ``virtual_accounts``, or opened with ``bdb-virtual: TRUE``, itself or through a parent."""
        return any(account == p or account.startswith(p + ":") for p in (*self.virtual_accounts, *self.virtual_opens))

    @classmethod
    def load(cls, path: str | Path) -> Config:
        path = Path(path)
        if not path.exists():
            return cls()
        with path.open("rb") as f:
            try:
                raw = tomllib.load(f)
            except tomllib.TOMLDecodeError as exc:
                raise ConfigError(f"{path}: {exc}") from exc
        known = {f.name for f in settings()}
        unknown = set(raw) - known
        if unknown:
            raise ConfigError(f"{path}: unknown settings {sorted(unknown)}")
        for name in ("virtual_accounts", "ignorable_errors", "provenance_keys", "import_id_keys"):
            if name in raw:
                raw[name] = tuple(raw[name])
        return cls(**raw)

    # -----------------------------------------------------------------------------------------------------------------
    # Profiles

    @classmethod
    def standard(cls, base: Config | None = None) -> Config:
        """Every opinion on. Settings about the ledger itself come from ``base``."""
        base = base or cls()
        return replace(base, **{f.name: _default(f) for f in settings() if "gentle" in f.metadata})

    @classmethod
    def least_disruptive(cls, base: Config | None = None) -> Config:
        """Every opinion off. Settings about the ledger itself come from ``base``."""
        base = base or cls()
        return replace(base, **{f.name: f.metadata["gentle"] for f in settings() if "gentle" in f.metadata})

    def to_toml(self, title: str) -> str:
        """This configuration as a commented ``beancount-db.toml``, listing every setting."""
        lines = [f"# beancount-db configuration: {title}.", "# Every setting is listed. See docs/configuration.md.", ""]
        for group in GROUPS:
            lines += [f"# --- {group} ---", ""]
            for f in settings():
                if f.metadata["group"] != group:
                    continue
                lines += textwrap.wrap(
                    f.metadata["doc"], 118, initial_indent="# ", subsequent_indent="# ", break_on_hyphens=False
                )
                if "gentle" in f.metadata:
                    lines.append(f"# Standard: {_toml(_default(f))}. Least disruptive: {_toml(f.metadata['gentle'])}.")
                lines += [f"{f.name} = {_toml(getattr(self, f.name))}", ""]
        return "\n".join(lines)


def settings() -> list:
    """The fields a ``beancount-db.toml`` can set."""
    return [f for f in fields(Config) if not f.metadata.get("runtime")]


def _default(f):
    return f.default_factory() if f.default is MISSING else f.default


def _key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else _toml(key)


def _toml(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(value, (tuple, list)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{_key(k)} = {_toml(v)}" for k, v in value.items()) + " }" if value else "{}"
    raise TypeError(f"can't write {value!r} as TOML")
