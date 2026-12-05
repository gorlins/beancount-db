"""The journal and durable-write utilities, on their own."""

import json
import os

import pytest

from beancount_db.atomic import TMP_MARK, Changeset, Journal, copy_durably, temp_path, write_durably


class Crash(BaseException):
    pass


def tree(root):
    out = {}
    for dirpath, _, names in os.walk(root):
        for n in names:
            with open(os.path.join(dirpath, n), "rb") as f:
                out[os.path.relpath(os.path.join(dirpath, n), root)] = f.read()
    return out


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "keep.txt").write_bytes(b"keep")
    (root / "old").mkdir()
    (root / "old" / "gone.txt").write_bytes(b"gone")
    (tmp_path / "outside.pdf").write_bytes(b"pdf")
    journal = Journal(str(root / ".journal"), str(root))
    changes = Changeset(
        writes={str(root / "new" / "a.txt"): b"a", str(root / "keep.txt"): b"kept, changed"},
        copies=[(str(tmp_path / "outside.pdf"), str(root / "docs" / "outside.pdf"))],
        removes=[str(root / "old" / "gone.txt")],
    )
    return root, journal, changes


def test_write_and_copy_durably(tmp_path):
    write_durably(str(tmp_path / "a"), b"text")
    copy_durably(str(tmp_path / "a"), str(tmp_path / "b"))
    assert (tmp_path / "b").read_bytes() == b"text"
    assert TMP_MARK in temp_path(str(tmp_path / "a")) and os.path.dirname(temp_path("/x/y")) == "/x"


def test_apply(store):
    root, journal, changes = store
    journal.apply(changes)
    assert tree(root) == {"keep.txt": b"kept, changed", "new/a.txt": b"a", "docs/outside.pdf": b"pdf"}
    assert not journal.pending and not (root / "old").exists()


def test_a_failure_while_staging_leaves_nothing(store, monkeypatch):
    root, journal, changes = store
    before = tree(root)
    calls = []

    def failing(path, data):
        calls.append(path)
        if len(calls) == 2:
            raise Crash
        with open(path, "wb") as f:
            f.write(data)

    monkeypatch.setattr("beancount_db.atomic.write_durably", failing)
    with pytest.raises(Crash):
        journal.apply(changes)
    assert tree(root) == before
    assert not (root / "new").exists() and not (root / "docs").exists()


def test_recover_finishes_an_interrupted_change(store, monkeypatch):
    root, journal, changes = store
    done = []
    real = os.replace

    def dies_after_first_rename(src, dst):
        if done and TMP_MARK in src:
            raise Crash
        real(src, dst)
        if TMP_MARK in src:
            done.append(dst)

    monkeypatch.setattr(os, "replace", dies_after_first_rename)
    with pytest.raises(Crash):
        journal.apply(changes)
    monkeypatch.undo()
    assert journal.pending and len(done) == 1
    assert journal.recover()
    assert tree(root) == {"keep.txt": b"kept, changed", "new/a.txt": b"a", "docs/outside.pdf": b"pdf"}
    assert not journal.recover()  # nothing left to do


def test_recover_without_a_journal_only_deletes_temp_files(store):
    root, journal, _ = store
    (root / "sub").mkdir()
    (root / "sub" / f".x{TMP_MARK}1").write_bytes(b"half")
    (root / ".journal.tmp").write_text(json.dumps({"renames": [], "removes": []}))
    assert journal.recover()
    assert tree(root) == {"keep.txt": b"keep", "old/gone.txt": b"gone"}


def test_apply_refuses_while_a_change_is_pending(store):
    root, journal, changes = store
    (root / ".journal").write_text(json.dumps({"renames": [], "removes": []}))
    with pytest.raises(RuntimeError, match="pending"):
        journal.apply(changes)
