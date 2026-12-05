"""Exceptions. Everything beancount-db raises on purpose is a :class:`BeancountDbError`."""

from __future__ import annotations


class BeancountDbError(Exception):
    """Base class for beancount-db's own errors."""


class ConfigError(BeancountDbError, ValueError):
    """``beancount-db.toml`` is invalid."""


class CanonicalError(BeancountDbError):
    """An entry can't be put in canonical form without losing or inventing information."""


class FlushError(BeancountDbError):
    """A flush (or compaction) refused to run. Nothing was written."""

    def __init__(self, message: str, details: list[str] | None = None):
        super().__init__(message + ("".join(f"\n  {d}" for d in details[:50]) if details else ""))
        self.message = message
        self.details = details or []


class StoreLocked(BeancountDbError):
    """Another beancount-db command holds the store's lock."""


class DedupError(FlushError):
    """Entries look like duplicates but can't be merged safely."""

    def __init__(self, problems: list[str]):
        super().__init__("duplicates can't be resolved safely", problems)


class IngestError(FlushError):
    """An import refused to flush, because a source file failed. Nothing was written."""
