"""Manage a beancount ledger like a database. See README.md for the design."""

try:
    from ._version import __version__
except ImportError:  # pragma: no cover - only when running from an unbuilt checkout
    from importlib.metadata import PackageNotFoundError, version

    try:
        __version__ = version("beancount-db")
    except PackageNotFoundError:
        __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
