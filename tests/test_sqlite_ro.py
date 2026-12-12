"""SQLite tier engine tests (DESIGN §3.4): backup, ro, copy, unreachable."""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from hermes_fleetwatch.core.sqlite_ro import (
    COPY_TIER_REASON,
    DEFAULT_COPY_SMALL_MAX_BYTES,
    TEMP_DIR_PREFIX,
    columns_of,
    read_db,
    sweep_stale_temp_dirs,
    table_has,
)


@contextmanager
def pending_wal_db(path: Path) -> Iterator[sqlite3.Connection]:
    """WAL DB with committed rows still pending in ``-wal`` while the writer is open."""
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.executemany("INSERT INTO t VALUES (?)", [("base",), ("base2",)])
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("INSERT INTO t VALUES ('pending')")
    conn.commit()
    try:
        yield conn
    finally:
        conn.close()


def _values(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT x FROM t ORDER BY rowid").fetchall()
    return [str(row[0]) for row in rows]


def test_shm_present_backs_up_and_sees_pending_wal(tmp_path: Path) -> None:
    db = tmp_path / "live.db"
    scratch = tmp_path / "scratch"
    with pending_wal_db(db) as _writer:
        assert Path(str(db) + "-shm").exists()
        with read_db(db, tmp_root=scratch) as read:
            assert read.tier == "backup"
            assert read.ok and read.code is None
            assert read.temp_dir is not None
            temp_dir = read.temp_dir
            assert temp_dir.name.startswith(TEMP_DIR_PREFIX)
            assert str(os.getpid()) in temp_dir.name
            assert _values(read.conn) == ["base", "base2", "pending"]
        assert not temp_dir.exists()
    assert db.exists()


def test_backup_unavailable_falls_back_to_ro(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_fleetwatch.core import sqlite_ro

    db = tmp_path / "live.db"

    def no_temp_dir(root: Path) -> Path:
        raise OSError("temp dir unavailable")

    with pending_wal_db(db) as _writer:
        monkeypatch.setattr(sqlite_ro, "_new_temp_dir", no_temp_dir)
        with read_db(db, tmp_root=tmp_path / "scratch") as read:
            assert read.tier == "ro"
            assert read.temp_dir is None
            assert _values(read.conn) == ["base", "base2", "pending"]


def test_shm_absent_small_uses_copy_tier_and_captures_wal(tmp_path: Path) -> None:
    db = tmp_path / "source" / "kanban.db"
    db.parent.mkdir()
    dest = tmp_path / "snapshot" / "kanban.db"
    dest.parent.mkdir()

    with pending_wal_db(db):
        # Copy db + -wal (but never -shm) while the writer holds the WAL.
        shutil.copy2(db, dest)
        shutil.copy2(Path(str(db) + "-wal"), Path(str(dest) + "-wal"))
        assert not Path(str(dest) + "-shm").exists()

    scratch = tmp_path / "scratch"
    with read_db(dest, tmp_root=scratch) as read:
        assert read.tier == "copy"
        assert read.reason == COPY_TIER_REASON
        assert "one checkpoint" in read.reason
        temp_dir = read.temp_dir
        assert temp_dir is not None and temp_dir.is_dir()
        assert _values(read.conn) == ["base", "base2", "pending"]
        # The source snapshot is untouched: the WAL sidecar is still there.
        assert Path(str(dest) + "-wal").exists()
    assert temp_dir is not None and not temp_dir.exists()


def test_prefer_copy_never_opens_the_live_file_even_with_shm(tmp_path: Path) -> None:
    """``prefer="copy"`` must not take the backup/ro rungs: both touch the live file.

    A WAL-active board has a ``-shm`` while the writer holds it, which is exactly the
    case the ``auto`` ladder serves with a backup or a direct ``mode=ro`` handle. The
    copy tier must copy the trio instead and leave the board directory byte-identical.
    """
    db = tmp_path / "live" / "kanban.db"
    db.parent.mkdir()
    scratch = tmp_path / "scratch"
    with pending_wal_db(db) as _writer:
        assert Path(str(db) + "-shm").exists()
        before = sorted(entry.name for entry in db.parent.iterdir())
        with read_db(db, tmp_root=scratch, prefer="copy") as read:
            assert read.tier == "copy"
            assert read.code is None
            assert read.temp_dir is not None and read.temp_dir.is_dir()
            assert _values(read.conn) == ["base", "base2", "pending"]
        assert sorted(entry.name for entry in db.parent.iterdir()) == before


def test_prefer_copy_refuses_a_large_file_rather_than_copying(tmp_path: Path) -> None:
    big = tmp_path / "state.db"
    conn = sqlite3.connect(big)
    conn.execute("CREATE TABLE t (x)")
    conn.close()
    with open(big, "r+b") as handle:
        handle.truncate(4096)
    read = read_db(big, tmp_root=tmp_path / "scratch", copy_small_max_bytes=1024, prefer="copy")
    assert read.tier == "unreachable"
    assert read.code == "E_LOCK_ABSENT_RO_FAIL"
    assert read.conn is None
    assert "prefer=copy" in read.reason
    assert not (tmp_path / "scratch").exists()


def test_copy_tier_is_unpackable_tuple(tmp_path: Path) -> None:
    db = tmp_path / "small.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (x)")
    conn.close()
    read = read_db(db, tmp_root=tmp_path / "scratch")
    conn2, tier, temp_dir, reason = read
    assert tier == "copy"
    assert conn2 is not None
    assert temp_dir is not None
    assert reason == COPY_TIER_REASON
    read.close()
    assert not temp_dir.exists()


def test_shm_absent_large_is_unreachable_without_copy(tmp_path: Path) -> None:
    big = tmp_path / "state.db"
    conn = sqlite3.connect(big)
    conn.execute("CREATE TABLE t (x)")
    conn.close()
    with open(big, "r+b") as handle:  # keep the SQLite header, pad to 4 KiB
        handle.truncate(4096)
    scratch = tmp_path / "scratch"
    read = read_db(big, tmp_root=scratch, copy_small_max_bytes=1024)
    assert read.tier == "unreachable"
    assert read.code == "E_LOCK_ABSENT_RO_FAIL"
    assert read.conn is None
    assert "refusing to copy" in read.reason
    assert not scratch.exists()


def test_shm_present_large_reads_ro_without_backup(tmp_path: Path) -> None:
    """Size gate (RV-M1 R-B2-1): a state.db-class file is never backed up per poll."""
    db = tmp_path / "state.db"
    scratch = tmp_path / "scratch"
    with pending_wal_db(db) as _writer:
        assert Path(str(db) + "-shm").exists()
        size = db.stat().st_size
        read = read_db(db, tmp_root=scratch, copy_small_max_bytes=size - 1)
        assert read.tier == "ro"
        assert read.ok and read.code is None
        assert read.temp_dir is None
        assert "backup skipped" in read.reason
        assert _values(read.conn) == ["base", "base2", "pending"]
        read.close()
    assert not scratch.exists()


def test_shm_present_at_limit_still_backs_up(tmp_path: Path) -> None:
    """The gate is inclusive: ``size <= copy_small_max_bytes`` keeps the backup tier."""
    db = tmp_path / "state.db"
    scratch = tmp_path / "scratch"
    with pending_wal_db(db) as _writer:
        size = db.stat().st_size
        with read_db(db, tmp_root=scratch, copy_small_max_bytes=size) as read:
            assert read.tier == "backup"
            assert read.temp_dir is not None
            assert _values(read.conn) == ["base", "base2", "pending"]


def test_missing_file_is_not_found(tmp_path: Path) -> None:
    read = read_db(tmp_path / "nope.db", tmp_root=tmp_path / "scratch")
    assert read.tier == "unreachable"
    assert read.code == "E_NOT_FOUND"
    assert read.state == "unreachable"
    assert "not found" in read.reason


def test_directory_is_not_found(tmp_path: Path) -> None:
    directory = tmp_path / "a_directory"
    directory.mkdir()
    read = read_db(directory, tmp_root=tmp_path / "scratch")
    assert read.code == "E_NOT_FOUND"
    assert "not a regular file" in read.reason


def test_bad_magic_header_is_not_found(tmp_path: Path) -> None:
    """A file that is not SQLite is a "nothing to read" path, not a parse fault."""
    bogus = tmp_path / "kanban.db"
    bogus.write_bytes(b"not a database at all, just bytes" * 4)
    read = read_db(bogus, tmp_root=tmp_path / "scratch")
    assert read.tier == "unreachable"
    assert read.code == "E_NOT_FOUND"
    assert "magic header" in read.reason
    assert not (tmp_path / "scratch").exists()


def test_zero_byte_file_opens_as_empty_database(tmp_path: Path) -> None:
    """SQLite treats a 0-byte file as a valid empty DB, so the header check skips it."""
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    read = read_db(empty, tmp_root=tmp_path / "scratch")
    assert read.ok
    assert read.tier == "copy"
    read.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses permission bits")
def test_unreadable_file_is_auth_denied(tmp_path: Path) -> None:
    db = tmp_path / "secret.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (x)")
    conn.close()
    db.chmod(0o000)
    try:
        read = read_db(db, tmp_root=tmp_path / "scratch")
        assert read.tier == "unreachable"
        assert read.code == "E_AUTH_DENIED"
    finally:
        db.chmod(0o600)


def test_default_copy_limit_is_32_mib() -> None:
    assert DEFAULT_COPY_SMALL_MAX_BYTES == 33_554_432


def test_table_has_and_columns_of(tmp_path: Path) -> None:
    db = tmp_path / "schema.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (a TEXT, b INTEGER)")
    assert columns_of(conn, "t") == ["a", "b"]
    assert table_has(conn, "t", ("a", "b"))
    assert not table_has(conn, "t", ("a", "missing"))
    assert columns_of(conn, "absent") == []
    assert not table_has(conn, "absent", ("a",))
    conn.close()


def test_sweep_stale_temp_dirs(tmp_path: Path) -> None:
    root = tmp_path / "scratch"
    root.mkdir()
    old = root / f"{TEMP_DIR_PREFIX}old"
    fresh = root / f"{TEMP_DIR_PREFIX}fresh"
    unrelated = root / "someone-elses-data"
    for path in (old, fresh, unrelated):
        path.mkdir()
    stale_time = 1_000_000
    os.utime(old, (stale_time, stale_time))
    os.utime(unrelated, (stale_time, stale_time))
    os.utime(fresh, None)

    assert sweep_stale_temp_dirs(root, max_age_s=900) == 1
    assert not old.exists()
    assert fresh.exists()
    assert unrelated.exists()
    assert sweep_stale_temp_dirs(tmp_path / "never-created") == 0


def test_copy_tier_removes_its_temp_dir_when_a_copy_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RV-M1 R-B5-2: a failure mid-copy must not leave a DB-sized scratch behind."""
    root = tmp_path / "scratch"
    db = tmp_path / "live.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (x)")
    conn.close()
    (tmp_path / "live.db-wal").write_bytes(b"")

    calls = {"n": 0}
    real_copy = shutil.copy2

    def _flaky(src, dst, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(28, "No space left on device")
        return real_copy(src, dst, *args, **kwargs)

    monkeypatch.setattr("hermes_fleetwatch.core.sqlite_ro.shutil.copy2", _flaky)
    read = read_db(db, tmp_root=root)
    assert read.tier == "unreachable"
    # An ENOSPC mid-copy is an I/O fault on a readable file, not a missing input.
    assert read.code == "E_PARSE"
    assert "copy tier failed" in read.reason
    assert read.temp_dir is None
    leftovers = [entry.name for entry in root.iterdir()] if root.is_dir() else []
    assert leftovers == []


def test_backup_tier_falls_back_and_cleans_up_when_backup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed Connection.backup() removes its temp dir and reads the live file instead."""
    root = tmp_path / "scratch"
    db = tmp_path / "live.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    (tmp_path / "live.db-shm").write_bytes(b"")

    monkeypatch.setattr("hermes_fleetwatch.core.sqlite_ro._backup_into", lambda *a: None)
    with read_db(db, tmp_root=root) as read:
        assert read.tier == "ro"
        assert read.code is None
    leftovers = [entry.name for entry in root.iterdir()] if root.is_dir() else []
    assert leftovers == []
