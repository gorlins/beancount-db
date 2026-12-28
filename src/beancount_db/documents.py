"""Document files: the periods their names state, where they belong, and finding the ones no directive records yet.
See "Document files" in docs/partitions.md."""

from __future__ import annotations

import os
import re
from collections.abc import Container, Iterator
from dataclasses import dataclass
from datetime import date, timedelta

from beancount.core import data

from .partition import parse_filename

#: The folder in each of an account's year folders that holds its documents: ``Assets/Bank/2026/docs/``.
DOCS = "docs"

#: Private metadata with the name to file a new document under, when that isn't its file's own.
NAME_META = "__bdb_name__"

_PART = r"\d{4}(?:-(?:\d{2}-\d{2}|\d{2}|Q[1-4]|W\d{2}))?"
#: A period, or a range between two, at the start of a file name. What follows can't be more of a date, so that a
#: mistyped one (``2026-Q5``, ``2026-3-1``) isn't read as the year it starts with.
_PERIOD = re.compile(rf"({_PART})(?: - ({_PART}))?(?![0-9A-Za-z]|-\d|-[QW]\d| - \d)")
_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})(?!\d)")
_YEAR = re.compile(r"\d{4}")


@dataclass(frozen=True)
class Days:
    """The days a file name states, both included."""

    first: date
    last: date


def _parse(text: str) -> Days:
    """The days of one part of a period, as Fava's time filter reads them. Raises ValueError if there's no such day."""
    if len(text) == 10:
        day = date.fromisoformat(text)
        return Days(day, day)
    if "W" in text:
        monday = date.fromisocalendar(int(text[:4]), int(text[6:]), 1)
        return Days(monday, monday + timedelta(6))
    period = parse_filename(f"{text}.bdb")
    if period is None:
        raise ValueError(f"not a period: {text!r}")
    return Days(period.start, period.end)


def name_date(name: str) -> date | None:
    """The single date a file name starts with, as beancount's own document folders use."""
    m = _DATE.match(name)
    if m is None or name_period(name) is not None:
        return None
    try:
        return date.fromisoformat(m[1])
    except ValueError:
        return None


def name_period(name: str, years: Container[int] = ()) -> Days | None:
    """The period a file name starts with: a year, quarter, month, or ISO week, or a range such as
    ``2026-01-18 - 2026-02-17``. None if there isn't one, or it's a single date.

    A year alone only counts when it's one of ``years``, since a name can start with another number
    (``1099.form.pdf``).
    """
    m = _PERIOD.match(name)
    if m is None:
        return None
    first, last = m.groups()
    try:
        if last is not None:
            days = Days(_parse(first).first, _parse(last).last)
            return days if days.first <= days.last else None
        if len(first) == 10 or (len(first) == 4 and int(first) not in years):
            return None
        return _parse(first)
    except ValueError:
        return None


def with_period_of(name: str, source: str) -> str:
    """``name``, with the period that ``source`` starts with in front when ``name`` has none."""
    if name_period(name) is not None or name_period(source) is None:
        return name
    return f"{_PERIOD.match(source)[0]}.{name}"


def document_path(day: date, name: str) -> str:
    """Where a document dated ``day`` whose file is called ``name`` belongs, relative to its account's folder.

    A name that starts with a period stays as it is, in the folder of the year the period ends, and so does one that
    starts with the directive's date. Any other gets the directive's date in front, in place of one it starts with.
    """
    # A year's document may be dated after the year is over, such as a tax form that comes the next January.
    period = name_period(name, years=(day.year, day.year - 1))
    if period is not None:
        return f"{period.last.year}/{DOCS}/{name}"
    if not re.match(rf"{day.isoformat()}(?!\d)", name):
        name = re.sub(r"^\d{4}-\d{2}-\d{2}(?:[._\- ]|$)", "", name) or "document"
        name = f"{day.isoformat()}.{name}"
    return f"{day.year}/{DOCS}/{name}"


def file_id(path: str) -> tuple[int, int] | None:
    """What identifies the file at ``path`` however the path is written, or None if there isn't one. Paths can differ
    through links, or on macOS in case or in how accents are encoded, and still be one file."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return stat.st_dev, stat.st_ino


def document_folders(root: str) -> Iterator[tuple[str, str, int, list[str], list[str]]]:
    """The store's document folders, ``<Account/Path>/<YYYY>/docs``: each one's path, account, year, folders, and
    files. The account is the one the path spells, whether or not there is one."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        parts = os.path.relpath(dirpath, root).split(os.sep)
        if len(parts) >= 3 and parts[-1] == DOCS and _YEAR.fullmatch(parts[-2]):
            yield dirpath, ":".join(parts[:-2]), int(parts[-2]), list(dirnames), sorted(filenames)
            dirnames.clear()


def find_unrecorded(
    root: str, recorded: Container[tuple[int, int] | None], opened: dict[str, date], roots: Container[str]
):
    """Files in the store's document folders (``<Account/Path>/<YYYY>/docs/``) that no directive points to.

    ``recorded`` holds the :func:`file_id` of each file directives point to, ``opened`` the date each account was
    opened, and ``roots`` the ledger's account root names. Returns a ``document`` directive for each file that can have
    one, and ``(path, reason)`` for each that can't.
    """
    found: list[data.Document] = []
    skipped: list[tuple[str, str]] = []
    for dirpath, account, year, dirnames, filenames in document_folders(root):
        if account.split(":")[0] not in roots:
            continue
        skipped += [(os.path.join(dirpath, d), "folders inside a document folder aren't scanned") for d in dirnames]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if name.startswith(".") or file_id(path) in recorded:
                continue
            period = name_period(name, years=(year,))
            day = period.last if period else name_date(name)
            if day is None:
                skipped.append((path, "its name doesn't start with a date or a period"))
            elif account not in opened:
                skipped.append((path, f"the ledger doesn't open {account}"))
            elif day < opened[account]:
                skipped.append((path, f"{day} is before {account} was opened"))
            else:
                found.append(data.Document({}, day, account, path, data.EMPTY_SET, data.EMPTY_SET))
    return found, skipped
