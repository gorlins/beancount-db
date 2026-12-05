"""Durable, all-or-nothing changes to a set of files.

One file is replaced atomically the usual way: write a temp file next to it, flush and fsync it, and rename it over
the target. To change several files together, the renames and removals are first listed in a **journal**. If the
process dies after the journal is written, :meth:`Journal.recover` finishes the changes. If it dies before, no target
has changed, and recovery only deletes the temp files.

This module doesn't depend on the rest of the package.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field

#: Marks a temp file. Recovery deletes any file under the journal's root whose name contains it.
TMP_MARK = ".atomic-tmp-"


def write_durably(path: str, data: bytes) -> None:
    """Write ``data`` to ``path`` and make sure it has reached the disk."""
    with open(path, "wb") as f:
        f.write(data)
        # Closing a file flushes Python's buffer but doesn't fsync it, and fsync only sees what has been flushed, so
        # both calls are needed, in this order, before the file is closed.
        f.flush()
        os.fsync(f.fileno())


def copy_durably(src: str, dst: str) -> None:
    """Copy ``src`` to ``dst`` and make sure the copy has reached the disk."""
    shutil.copyfile(src, dst)
    with open(dst, "rb") as f:
        os.fsync(f.fileno())


def fsync_dir(path: str) -> None:
    """Make a rename or removal in a folder durable. Does nothing where folders can't be opened (Windows)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def temp_path(dst: str) -> str:
    """A hidden temp file next to ``dst``, unique to this process."""
    folder, name = os.path.split(dst)
    return os.path.join(folder, f".{name}{TMP_MARK}{os.getpid()}")


@dataclass
class Changeset:
    """Changes to apply together. Every path is absolute."""

    #: New contents, by destination, applied in this order.
    writes: dict[str, bytes] = field(default_factory=dict)
    #: Files to copy, as (source, destination), applied before the writes.
    copies: list[tuple[str, str]] = field(default_factory=list)
    #: Files to delete, after every write and copy is in place.
    removes: list[str] = field(default_factory=list)


class Journal:
    """Applies a :class:`Changeset` so that a crash leaves either none of it or, after recovery, all of it.

    ``root`` bounds the folders that are removed when they become empty, and the search for leftover temp files.
    """

    def __init__(self, path: str, root: str):
        self.path = path
        self.root = os.path.abspath(root)

    @property
    def pending(self) -> bool:
        """True if an interrupted change hasn't been recovered yet."""
        return os.path.exists(self.path)

    def apply(self, changes: Changeset) -> None:
        if self.pending:
            raise RuntimeError(f"{self.path} is pending; recover first")
        renames = self._stage(changes)
        record = {"renames": renames, "removes": list(changes.removes)}
        # From here on, the change happens: written atomically, the journal is either absent or complete.
        write_durably(self.path + ".tmp", json.dumps(record, indent=1).encode())
        os.replace(self.path + ".tmp", self.path)
        fsync_dir(os.path.dirname(self.path))
        self._roll_forward(record)
        os.unlink(self.path)
        fsync_dir(os.path.dirname(self.path))

    def recover(self) -> bool:
        """Finish an interrupted change, and delete leftover temp files. Returns True if there was anything to do."""
        did = False
        if self.pending:
            with open(self.path) as f:
                self._roll_forward(json.load(f))
            os.unlink(self.path)
            did = True
        if os.path.exists(self.path + ".tmp"):
            os.unlink(self.path + ".tmp")
        temp_dirs = set()
        for dirpath, _, filenames in os.walk(self.root):
            for name in filenames:
                if TMP_MARK in name:
                    os.unlink(os.path.join(dirpath, name))
                    temp_dirs.add(dirpath)
                    did = True
        for directory in sorted(temp_dirs, key=len, reverse=True):
            self.prune(directory)
        return did

    def prune(self, directory: str) -> None:
        """Remove ``directory`` and its parents, up to the root, while they're empty."""
        while directory.startswith(self.root + os.sep) and os.path.isdir(directory) and not os.listdir(directory):
            os.rmdir(directory)
            directory = os.path.dirname(directory)

    def _stage(self, changes: Changeset) -> list[tuple[str, str]]:
        """Write every new file to its temp path. On any failure, delete what was staged and re-raise."""
        renames: list[tuple[str, str]] = []
        try:
            for src, dst in changes.copies:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = temp_path(dst)
                renames.append((tmp, dst))
                copy_durably(src, tmp)
            for dst, data in changes.writes.items():
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = temp_path(dst)
                renames.append((tmp, dst))
                write_durably(tmp, data)
        except BaseException:
            for tmp, _ in renames:
                if os.path.exists(tmp):
                    os.unlink(tmp)
                self.prune(os.path.dirname(tmp))
            raise
        return renames

    def _roll_forward(self, record: dict) -> None:
        """Do what the journal lists. Safe to repeat: finished steps are skipped."""
        for tmp, dst in record["renames"]:
            if os.path.exists(tmp):
                os.replace(tmp, dst)
        for folder in {os.path.dirname(dst) for _, dst in record["renames"]}:
            fsync_dir(folder)
        for path in record["removes"]:
            if os.path.exists(path):
                os.unlink(path)
                fsync_dir(os.path.dirname(path))
                self.prune(os.path.dirname(path))
