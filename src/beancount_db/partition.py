"""Date partitions: the layout on disk, routing into it, and compaction. See docs/partitions.md."""

from __future__ import annotations

import enum
import os
import re
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from .config import Config

_PATTERN = re.compile(r"^(\d{4})(?:-(\d{2})|-Q([1-4]))?\.bdb$")


class Kind(enum.StrEnum):
    """How long a period is. The values are what partition file names use."""

    MONTH = "M"
    QUARTER = "Q"
    YEAR = "Y"

    @property
    def rank(self) -> int:
        """1 for the finest kind, 3 for the coarsest."""
        return list(Kind).index(self) + 1


@dataclass(frozen=True, order=True)
class Period:
    """A month, quarter, or year. ``n`` is the month (1–12) or quarter (1–4) number, and 0 for a year."""

    year: int
    kind: Kind
    n: int = 0

    def __post_init__(self):
        kind = Kind(self.kind)  # raises ValueError for an unknown kind
        object.__setattr__(self, "kind", kind)
        valid = {Kind.MONTH: range(1, 13), Kind.QUARTER: range(1, 5), Kind.YEAR: range(0, 1)}[kind]
        if self.n not in valid:
            raise ValueError(f"{kind.name.lower()} number {self.n} is out of range")

    @classmethod
    def month(cls, d: date) -> Period:
        return cls(d.year, Kind.MONTH, d.month)

    @classmethod
    def parse(cls, filename: str) -> Period | None:
        """The period a partition file name stands for, or None if it isn't one."""
        return parse_filename(filename)

    @property
    def rank(self) -> int:
        return self.kind.rank

    @property
    def months(self) -> range:
        """The months this period covers, as 1-based month numbers."""
        match self.kind:
            case Kind.MONTH:
                return range(self.n, self.n + 1)
            case Kind.QUARTER:
                return range(3 * self.n - 2, 3 * self.n + 1)
            case Kind.YEAR:
                return range(1, 13)
        raise ValueError(f"unknown period kind {self.kind!r}")

    @property
    def start(self) -> date:
        """The first day of the period."""
        return date(self.year, self.months[0], 1)

    @property
    def end(self) -> date:
        """The last day of the period."""
        month = self.months[-1]
        return date(self.year, month, monthrange(self.year, month)[1])

    def __contains__(self, other: date | Period) -> bool:
        """``d in period`` for a date, or ``finer in period`` for a period that lies entirely inside this one."""
        if isinstance(other, Period):
            return other.year == self.year and set(other.months) <= set(self.months)
        if isinstance(other, date):
            return other.year == self.year and other.month in self.months
        raise TypeError(f"a period contains dates and periods, not {type(other).__name__}")

    def overlaps(self, other: Period) -> bool:
        return other.year == self.year and bool(set(other.months) & set(self.months))

    @property
    def filename(self) -> str:
        match self.kind:
            case Kind.MONTH:
                return f"{self.year}-{self.n:02d}.bdb"
            case Kind.QUARTER:
                return f"{self.year}-Q{self.n}.bdb"
            case Kind.YEAR:
                return f"{self.year}.bdb"
        raise ValueError(f"unknown period kind {self.kind!r}")

    def parent(self) -> Period:
        """The next coarser period containing this one: a month's quarter, or a quarter's year."""
        match self.kind:
            case Kind.MONTH:
                return Period(self.year, Kind.QUARTER, (self.n - 1) // 3 + 1)
            case Kind.QUARTER:
                return Period(self.year, Kind.YEAR)
        raise ValueError(f"a {self.kind.name.lower()} has no coarser period")

    def children(self) -> list[Period]:
        """The next finer periods: a year's quarters, or a quarter's months. The inverse of :meth:`parent`."""
        match self.kind:
            case Kind.YEAR:
                return [Period(self.year, Kind.QUARTER, q) for q in range(1, 5)]
            case Kind.QUARTER:
                return [Period(self.year, Kind.MONTH, m) for m in self.months]
        raise ValueError(f"a {self.kind.name.lower()} has no finer periods")

    def __str__(self) -> str:
        return self.filename.removesuffix(".bdb")


def parse_filename(filename: str) -> Period | None:
    """``2026-11.bdb`` → the period, or None if the name isn't a partition's."""
    m = _PATTERN.match(filename)
    if not m:
        return None
    year, month, quarter = m.groups()
    if month:
        if not 1 <= int(month) <= 12:
            return None
        return Period(int(year), Kind.MONTH, int(month))
    if quarter:
        return Period(int(year), Kind.QUARTER, int(quarter))
    return Period(int(year), Kind.YEAR)


def partition_path(folder: str, period: Period) -> str:
    """Store-relative path of a partition file: ``<folder>/<year>/<period>.bdb``."""
    return f"{folder}/{period.year}/{period.filename}"


def parse_path(rel: str) -> tuple[str, Period] | None:
    """The account folder and period of a store-relative partition path, or None if it isn't one."""
    folder, _, rest = rel.rpartition("/")
    parent, _, year = folder.rpartition("/")
    period = parse_filename(rest)
    if period is None or not parent or year != str(period.year):
        return None
    return parent, period


#: Layout: account folder (``Assets/Checking/Bank``) → its partitions.
Layout = dict[str, list[Period]]


def discover(root: str) -> Layout:
    """Read the partition layout from the files on disk."""
    layout: Layout = defaultdict(list)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/")
            parsed = parse_path(rel)
            if parsed is not None:
                layout[parsed[0]].append(parsed[1])
    return dict(layout)


def normalize(layout: Layout) -> Layout:
    """Resolve overlap: the coarsest partition wins, and finer ones it covers are dropped."""
    result: Layout = {}
    for key, periods in layout.items():
        kept: list[Period] = []
        for p in sorted(set(periods), key=lambda p: (-p.rank, p)):
            if not any(k.overlaps(p) for k in kept):
                kept.append(p)
        result[key] = sorted(kept)
    return result


def route(layout: Layout, key_path: str, d: date) -> Period:
    """The existing partition covering ``d``, or a new monthly one."""
    for p in layout.get(key_path, ()):
        if d in p:
            return p
    return Period.month(d)


@dataclass(frozen=True)
class Change:
    key_path: str
    target: list[Period]
    sources: list[Period]
    entries: int

    def __str__(self) -> str:
        src = ", ".join(map(str, self.sources))
        dst = ", ".join(map(str, self.target))
        return f"{self.key_path}: {src} → {dst} ({self.entries} transactions)"


def plan_compaction(counts: dict[str, dict[Period, int]], today: date, config: Config) -> list[Change]:
    """Merges that compaction would make, given transaction counts per partition."""
    changes = []
    for key in sorted(counts):
        by_year: dict[int, dict[Period, int]] = defaultdict(dict)
        for p, n in counts[key].items():  # including those with no transactions, which can hold documents
            by_year[p.year][p] = n
        for year, parts in sorted(by_year.items()):
            if year >= today.year:
                continue
            total = sum(parts.values())
            if len(parts) > 1 and total <= config.compact_year_limit:
                changes.append(Change(key, [Period(year, Kind.YEAR)], sorted(parts), total))
                continue
            for quarter in Period(year, Kind.YEAR).children():
                months = {p: n for p, n in parts.items() if p.kind == Kind.MONTH and p in quarter}
                q_total = sum(months.values())
                if len(months) > 1 and q_total <= config.compact_quarter_limit:
                    changes.append(Change(key, [quarter], sorted(months), q_total))
    return changes


def plan_split(counts: dict[str, dict[Period, int]], config: Config) -> list[Change]:
    """Splits of oversized quarter and year partitions into their next finer periods."""
    changes = []
    for key in sorted(counts):
        for p, n in sorted(counts[key].items()):
            if p.kind != Kind.MONTH and n > config.split_limit:
                changes.append(Change(key, p.children(), [p], n))
    return changes


def apply_changes(layout: Layout, changes: list[Change]) -> Layout:
    result = {k: list(v) for k, v in layout.items()}
    for c in changes:
        periods = [p for p in result.get(c.key_path, []) if p not in c.sources]
        result[c.key_path] = sorted(periods + c.target)
    return result
