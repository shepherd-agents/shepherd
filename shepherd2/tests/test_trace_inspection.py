"""Existing trace access must never create state or dislodge a peer's locks."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest
from shepherd2.trace_store import SQLiteTraceStore, TraceStoreError

if TYPE_CHECKING:
    from pathlib import Path


def inventory(folder: Path) -> dict[str, tuple[int, int, int]]:
    # Do not independently open and close a locked inode in this process.
    return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.stat().st_size) for p in folder.iterdir()}


def peer(path: Path, statement: str) -> str:
    source = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0)
try:
    print(db.execute(sys.argv[2]).fetchone())
except sqlite3.OperationalError as exc:
    print(exc.sqlite_errorcode)
finally:
    db.close()
"""
    return subprocess.check_output([sys.executable, "-I", "-c", source, path, statement], text=True).strip()


@pytest.mark.parametrize("begin", ["BEGIN", "BEGIN IMMEDIATE"])
def test_reader_and_refused_open_preserve_sqlite_lock(tmp_path: Path, begin: str) -> None:
    path = tmp_path / "a #1 ?%20.sqlite"
    with SQLiteTraceStore(path) as writer:
        writer._db.execute(begin)
        writer._db.execute("SELECT * FROM meta").fetchall()
        initial = inventory(tmp_path)
        assert peer(path, "BEGIN EXCLUSIVE") == "5"
        with SQLiteTraceStore.open_readonly(path) as read:
            assert read.fact_count() == 0
            assert peer(path, "BEGIN EXCLUSIVE") == "5"
        with pytest.raises(TraceStoreError, match="live clients"):
            SQLiteTraceStore.recover_existing(path)
        assert peer(path, "BEGIN EXCLUSIVE") == "5"
        assert inventory(tmp_path) == initial
        writer._db.rollback()
        assert peer(path, "BEGIN EXCLUSIVE") == "None"


def test_idle_trace_writer_does_not_hide_wal(tmp_path: Path) -> None:
    path = tmp_path / "trace.sqlite"
    with SQLiteTraceStore(path):
        assert peer(path, "PRAGMA journal_mode=WAL") == "('wal',)"
        initial = inventory(tmp_path)
        with pytest.raises(TraceStoreError, match="WAL"):
            SQLiteTraceStore.open_readonly(path)
        assert inventory(tmp_path) == initial


def test_read_pin_excludes_maintenance_before_first_query_through_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deferred BEGIN leaves a window where only the pinned owner can exclude rollback."""
    path = tmp_path / "review.sqlite"
    with SQLiteTraceStore(path):
        pass
    before = inventory(tmp_path)
    phases = []
    connect = sqlite3.connect

    def maintenance_is_busy(phase: str) -> None:
        with pytest.raises(TraceStoreError, match="live clients"):
            SQLiteTraceStore.recover_existing(path)
        phases.append(phase)

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            if sql == "BEGIN":
                assert self.in_transaction
                maintenance_is_busy("after begin")
            return result

        def close(self):
            assert not self.in_transaction
            maintenance_is_busy("after rollback")
            super().close()
            maintenance_is_busy("after close")

    def observe(*args, **kwargs):
        maintenance_is_busy("before connect")
        return connect(*args, factory=ObservedConnection, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", observe)
        with SQLiteTraceStore.open_readonly(path) as reader:
            assert phases == ["before connect", "after begin"]
            assert peer(path, "BEGIN EXCLUSIVE") == "5"
            assert reader.fact_count() == 0
            digest = reader.snapshot_digest()
            maintenance_is_busy("between queries")
            assert reader.snapshot_digest() == digest
    assert phases == ["before connect", "after begin", "between queries", "after rollback", "after close"]
    assert inventory(tmp_path) == before
    SQLiteTraceStore.recover_existing(path)
    assert peer(path, "BEGIN EXCLUSIVE") == "None"


def test_no_create_missing_linked_or_bad_header(tmp_path: Path) -> None:
    path = tmp_path / "trace.sqlite"
    for action in [SQLiteTraceStore.open_readonly, SQLiteTraceStore.recover_existing]:
        with pytest.raises(TraceStoreError):
            action(path)
        assert not path.exists()
    path.write_bytes(b"no")
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    before = inventory(tmp_path)
    for name in (alias, path):
        with pytest.raises(TraceStoreError):
            SQLiteTraceStore.open_readonly(name)
    assert inventory(tmp_path) == before


def test_hot_journal_needs_explicit_existing_only_rollback(tmp_path: Path) -> None:
    path = tmp_path / "trace.sqlite"
    with SQLiteTraceStore(path):
        pass
    source = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA synchronous=FULL')
db.execute('PRAGMA cache_size=2')
db.execute('BEGIN IMMEDIATE')
db.execute("UPDATE meta SET value = 'never committed'")
db.executemany("INSERT INTO meta VALUES (?,zeroblob(8192))", [(str(i),) for i in range(30)])
os._exit(73)
"""
    assert subprocess.run([sys.executable, "-I", "-c", source, path], check=False).returncode == 73
    before = inventory(tmp_path)
    assert "trace.sqlite-journal" in before
    with pytest.raises(TraceStoreError, match="rollback"):
        SQLiteTraceStore.open_readonly(path)
    assert inventory(tmp_path) == before
    SQLiteTraceStore.recover_existing(path)
    SQLiteTraceStore.recover_existing(path)
    with sqlite3.connect(path) as reader:
        assert reader.execute("SELECT * FROM meta").fetchall() == [("next_commit_seq", "0")]


def test_path_exchange_during_connect_cannot_expose_other_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = tmp_path / "original.sqlite"
    other = tmp_path / "other.sqlite"
    for candidate in (original, other):
        with SQLiteTraceStore(candidate):
            pass
    parked = tmp_path / "parked"
    connect = sqlite3.connect

    def exchange(*args, **kwargs):
        original.rename(parked)
        other.rename(original)
        return connect(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", exchange)
        with pytest.raises(TraceStoreError, match="changed"):
            SQLiteTraceStore.open_readonly(original)
    for candidate in original, parked:
        with SQLiteTraceStore.open_readonly(candidate) as db:
            assert db.fact_count() == 0


def test_existing_snapshot_survives_another_thread_closing(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    db = tmp_path / "review.sqlite"
    with SQLiteTraceStore(db):
        pass

    def inspect() -> str:
        with SQLiteTraceStore.open_readonly(db) as second:
            return second.snapshot_digest()

    with SQLiteTraceStore.open_readonly(db) as first:
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert pool.submit(inspect).result(timeout=10) == first.snapshot_digest()
        assert peer(db, "BEGIN EXCLUSIVE") == "5"
    assert peer(db, "BEGIN EXCLUSIVE") == "None"
