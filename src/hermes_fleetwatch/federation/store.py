"""SQLite-backed Hub core store (stdlib only).

The store is deliberately narrow: registry, invites, credentials, revocations, sessions,
nonces, per-node hub_seq counters, bounded pending requests and last-good snapshots.
Audit rows are metadata-only.  Full on-demand response bodies are NEVER written to
SQLite (only state/code/byte counts); the Hub keeps them in memory for the consumer.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS invites (
    invite_hash TEXT PRIMARY KEY,
    hub_fingerprint TEXT NOT NULL,
    node_key TEXT,
    home_rel TEXT,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    used_at INTEGER
);
CREATE TABLE IF NOT EXISTS nodes (
    node_key TEXT PRIMARY KEY,
    hub_id TEXT NOT NULL,
    home_rel TEXT NOT NULL DEFAULT '',
    hostname TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    enrolled_at INTEGER,
    hello_at INTEGER,
    last_heartbeat_at INTEGER,
    last_good_at INTEGER,
    last_revision INTEGER NOT NULL DEFAULT 0,
    last_state TEXT NOT NULL DEFAULT '',
    state_summary TEXT NOT NULL DEFAULT '{}',
    revoked INTEGER NOT NULL DEFAULT 0,
    revocation_epoch INTEGER NOT NULL DEFAULT 0,
    incompatible INTEGER NOT NULL DEFAULT 0,
    pending_expired INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS credentials (
    credential_id TEXT PRIMARY KEY,
    node_key TEXT NOT NULL,
    public_key TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'active',
    created_at INTEGER NOT NULL,
    retire_at INTEGER,
    revoked_at INTEGER,
    rotated_from TEXT,
    suspect_until INTEGER NOT NULL DEFAULT 0,
    protocol_version TEXT NOT NULL DEFAULT '1.0'
);
CREATE INDEX IF NOT EXISTS idx_credentials_node ON credentials(node_key);
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    credential_id TEXT NOT NULL,
    node_key TEXT NOT NULL,
    seq_last INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    protocol_version TEXT NOT NULL DEFAULT '1.0'
);
CREATE INDEX IF NOT EXISTS idx_sessions_cred ON sessions(credential_id);
CREATE TABLE IF NOT EXISTS nonces (
    scope TEXT NOT NULL,
    subject TEXT NOT NULL,
    nonce TEXT NOT NULL,
    ts INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (scope, subject, nonce)
);
CREATE TABLE IF NOT EXISTS counters (
    hub_id TEXT NOT NULL,
    node_key TEXT NOT NULL,
    last_issued INTEGER NOT NULL DEFAULT 0,
    reserved_to INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (hub_id, node_key)
);
CREATE TABLE IF NOT EXISTS pending_requests (
    request_id TEXT PRIMARY KEY,
    credential_id TEXT NOT NULL,
    node_key TEXT NOT NULL,
    session_id TEXT,
    kind TEXT NOT NULL,
    params TEXT NOT NULL,
    page TEXT NOT NULL,
    budget_bytes INTEGER NOT NULL,
    deadline_s INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    delivered_at INTEGER,
    response_meta TEXT
);
CREATE INDEX IF NOT EXISTS idx_pending_node ON pending_requests(node_key, state);
CREATE TABLE IF NOT EXISTS snapshots (
    node_key TEXT PRIMARY KEY,
    hub_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    sections TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rate_hits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL,
    subject TEXT NOT NULL,
    ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rate_lookup ON rate_hits(scope, subject, ts);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    hub_id TEXT NOT NULL,
    node_key TEXT,
    credential_id TEXT,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_audit_lookup ON audit(event, credential_id, ts);
CREATE TABLE IF NOT EXISTS consumers (
    consumer_id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL,
    rate_limit_per_min INTEGER NOT NULL DEFAULT 30,
    state TEXT NOT NULL DEFAULT 'active'
);
CREATE TABLE IF NOT EXISTS cursor_replay (
    cid TEXT NOT NULL,
    jti TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    PRIMARY KEY (cid, jti)
);
CREATE TABLE IF NOT EXISTS hub_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_PENDING_META_KEYS = {
    "state",
    "code",
    "reason",
    "read_at",
    "next_cursor",
    "has_more",
    "truncated",
    "redaction",
    "bytes",
}

_NODE_UPDATABLE = {
    "home_rel",
    "hostname",
    "enrolled_at",
    "hello_at",
    "last_heartbeat_at",
    "last_good_at",
    "last_revision",
    "last_state",
    "state_summary",
    "revoked",
    "revocation_epoch",
    "incompatible",
    "pending_expired",
}


class HubStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA synchronous=FULL")
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        """Additive v1.1 column migrations for stores created by v1.0."""
        columns = {
            "credentials": {"protocol_version": "TEXT NOT NULL DEFAULT '1.0'"},
            "sessions": {"protocol_version": "TEXT NOT NULL DEFAULT '1.0'"},
            "consumers": {"state": "TEXT NOT NULL DEFAULT 'active'"},
        }
        for table, wanted in columns.items():
            existing = {
                row[1] for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            for column, ddl in wanted.items():
                if column not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def backup_to(self, dest: str | Path) -> None:
        with self._lock:
            target = sqlite3.connect(str(dest))
            try:
                self._conn.backup(target)
            finally:
                target.close()

    # -- invites ---------------------------------------------------------
    def invite_create(
        self,
        *,
        invite_hash: str,
        hub_fingerprint: str,
        node_key: str | None,
        home_rel: str | None,
        created_at: int,
        expires_at: int,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO invites(invite_hash, hub_fingerprint, node_key, home_rel, "
                "created_at, expires_at, state) "
                "VALUES (?, ?, ?, ?, ?, ?, 'open')",
                (invite_hash, hub_fingerprint, node_key, home_rel, created_at, expires_at),
            )

    def invite_get(self, invite_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM invites WHERE invite_hash = ?", (invite_hash,)
            ).fetchone()
            return dict(row) if row is not None else None

    def invite_consume_cas(self, invite_hash: str, used_at: int) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE invites SET state='used', used_at=? WHERE invite_hash=? AND state='open'",
                (used_at, invite_hash),
            )
            return cur.rowcount == 1

    # -- nodes / credentials --------------------------------------------
    def node_get(self, node_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM nodes WHERE node_key = ?", (node_key,)
            ).fetchone()
            return dict(row) if row is not None else None

    def node_create(
        self, *, node_key: str, hub_id: str, home_rel: str, hostname: str, now: int
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO nodes(node_key, hub_id, home_rel, hostname, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (node_key, hub_id, home_rel, hostname, now),
            )

    def node_update(self, node_key: str, **fields: Any) -> None:
        bad = set(fields) - _NODE_UPDATABLE
        if bad:
            raise ValueError(f"unexpected node fields: {sorted(bad)}")
        if not fields:
            return
        assignments = ", ".join(f"{name}=?" for name in fields)
        values = [fields[name] for name in fields]
        values.append(node_key)
        with self._tx() as conn:
            conn.execute(f"UPDATE nodes SET {assignments} WHERE node_key=?", values)

    def node_count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])

    def node_list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM nodes ORDER BY node_key")]

    def credential_insert(
        self,
        *,
        credential_id: str,
        node_key: str,
        public_key: str,
        created_at: int,
        rotated_from: str | None = None,
        protocol_version: str = "1.0",
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO credentials(credential_id, node_key, public_key, state, "
                "created_at, rotated_from, protocol_version) "
                "VALUES (?, ?, ?, 'active', ?, ?, ?)",
                (credential_id, node_key, public_key, created_at, rotated_from, protocol_version),
            )

    def credential_get(self, credential_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM credentials WHERE credential_id = ?", (credential_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def credentials_for_node(self, node_key: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM credentials WHERE node_key = ? "
                    "ORDER BY created_at, credential_id",
                    (node_key,),
                )
            ]

    def credential_update(self, credential_id: str, **fields: Any) -> None:
        allowed = {"state", "retire_at", "revoked_at", "suspect_until", "protocol_version"}
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"unexpected credential fields: {sorted(bad)}")
        if not fields:
            return
        assignments = ", ".join(f"{name}=?" for name in fields)
        values = [fields[name] for name in fields]
        values.append(credential_id)
        with self._tx() as conn:
            conn.execute(f"UPDATE credentials SET {assignments} WHERE credential_id=?", values)

    def credential_delete_for_node(self, node_key: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM credentials WHERE node_key = ?", (node_key,))
            conn.execute("DELETE FROM sessions WHERE node_key = ?", (node_key,))

    # -- sessions --------------------------------------------------------
    def session_get(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def sessions_active_for_credential(self, credential_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM sessions WHERE credential_id = ? AND active = 1",
                    (credential_id,),
                )
            ]

    def session_create(
        self,
        *,
        session_id: str,
        credential_id: str,
        node_key: str,
        seq_last: int,
        now: int,
        protocol_version: str = "1.0",
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO sessions(session_id, credential_id, node_key, seq_last, active, "
                "created_at, last_seen_at, protocol_version) "
                "VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                (session_id, credential_id, node_key, seq_last, now, now, protocol_version),
            )

    def session_deactivate_all(self, credential_id: str) -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE sessions SET active = 0 WHERE credential_id = ? AND active = 1",
                (credential_id,),
            )
            return cur.rowcount

    def session_advance_seq(self, session_id: str, seq: int, now: int) -> bool:
        """Atomically accept ``seq`` only when strictly greater than the stored seq."""
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE sessions SET seq_last = ?, last_seen_at = ? "
                "WHERE session_id = ? AND active = 1 AND seq_last < ?",
                (seq, now, session_id, seq),
            )
            return cur.rowcount == 1

    def session_deactivate(self, session_id: str) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE sessions SET active = 0 WHERE session_id = ?", (session_id,))

    def session_deactivate_for_node(self, node_key: str) -> None:
        with self._tx() as conn:
            conn.execute("UPDATE sessions SET active = 0 WHERE node_key = ?", (node_key,))

    # -- nonces ----------------------------------------------------------
    def nonce_insert(
        self, *, scope: str, subject: str, nonce: str, ts: int, expires_at: int, now: int
    ) -> bool:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM nonces WHERE scope=? AND subject=? AND expires_at <= ?",
                (scope, subject, now),
            )
            try:
                conn.execute(
                    "INSERT INTO nonces(scope, subject, nonce, ts, expires_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (scope, subject, nonce, ts, expires_at),
                )
            except sqlite3.IntegrityError:
                return False
            return True

    def nonce_count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM nonces").fetchone()[0])

    # -- persisted Hub identity (hub_seq namespace restore) --------------
    def meta_get(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM hub_meta WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row is not None else None

    def meta_set(self, key: str, value: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO hub_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # -- hub_seq counters ------------------------------------------------
    def counter_get(self, hub_id: str, node_key: str) -> tuple[int, int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_issued, reserved_to FROM counters WHERE hub_id=? AND node_key=?",
                (hub_id, node_key),
            ).fetchone()
            if row is None:
                return (0, 0)
            return (int(row["last_issued"]), int(row["reserved_to"]))

    def counter_set(self, hub_id: str, node_key: str, last_issued: int, reserved_to: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO counters(hub_id, node_key, last_issued, reserved_to) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(hub_id, node_key) DO UPDATE SET "
                "last_issued=excluded.last_issued, reserved_to=excluded.reserved_to",
                (hub_id, node_key, last_issued, reserved_to),
            )

    # -- pending requests ------------------------------------------------
    def pending_create(
        self,
        *,
        request_id: str,
        credential_id: str,
        node_key: str,
        session_id: str | None,
        kind: str,
        params: dict[str, Any],
        page: dict[str, Any],
        budget_bytes: int,
        deadline_s: int,
        created_at: int,
        expires_at: int,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO pending_requests(request_id, credential_id, node_key, session_id, "
                "kind, params, page, budget_bytes, deadline_s, created_at, expires_at, state) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')",
                (
                    request_id,
                    credential_id,
                    node_key,
                    session_id,
                    kind,
                    json.dumps(params, sort_keys=True),
                    json.dumps(page, sort_keys=True),
                    budget_bytes,
                    deadline_s,
                    created_at,
                    expires_at,
                ),
            )

    def pending_count_open(self, node_key: str, now: int) -> int:
        with self._lock:
            return int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM pending_requests WHERE node_key=? "
                    "AND state IN ('pending','delivered') AND expires_at > ?",
                    (node_key, now),
                ).fetchone()[0]
            )

    def pending_expire(self, now: int) -> list[str]:
        with self._tx() as conn:
            ids = [
                r["request_id"]
                for r in conn.execute(
                    "SELECT request_id FROM pending_requests "
                    "WHERE state IN ('pending','delivered') AND expires_at <= ?",
                    (now,),
                )
            ]
            if ids:
                conn.execute(
                    "UPDATE pending_requests SET state='expired' "
                    "WHERE state IN ('pending','delivered') AND expires_at <= ?",
                    (now,),
                )
            return ids

    def pending_get(self, request_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM pending_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def pending_next_undelivered(
        self, node_key: str, credential_id: str, now: int
    ) -> dict[str, Any] | None:
        # Queue is per-node: a pending request survives credential rotation.
        del credential_id
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM pending_requests WHERE node_key=? AND state='pending' "
                "AND expires_at > ? ORDER BY created_at, request_id LIMIT 1",
                (node_key, now),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE pending_requests SET state='delivered', delivered_at=? "
                "WHERE request_id=? AND state='pending'",
                (now, row["request_id"]),
            )
            return dict(row)

    def pending_mark_cancelled(self, request_id: str) -> bool:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE pending_requests SET state='cancelled' "
                "WHERE request_id=? AND state IN ('pending','delivered')",
                (request_id,),
            )
            return cur.rowcount == 1

    def pending_mark_answered(self, request_id: str, meta: dict[str, Any], now: int) -> bool:
        safe_meta = {key: meta[key] for key in _PENDING_META_KEYS if key in meta}
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE pending_requests SET state='answered', response_meta=? "
                "WHERE request_id=? AND state='delivered'",
                (json.dumps(safe_meta, sort_keys=True), request_id),
            )
            return cur.rowcount == 1

    def pending_list_for_node(self, node_key: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT * FROM pending_requests WHERE node_key=? "
                    "ORDER BY created_at, request_id",
                    (node_key,),
                )
            ]

    def pending_delete_for_node(self, node_key: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM pending_requests WHERE node_key=?", (node_key,))

    # -- snapshots -------------------------------------------------------
    def snapshot_get(self, node_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM snapshots WHERE node_key = ?", (node_key,)
            ).fetchone()
            return dict(row) if row is not None else None

    def snapshot_put(
        self,
        *,
        node_key: str,
        hub_id: str,
        revision: int,
        sections: dict[str, Any],
        updated_at: int,
        received_at: int,
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO snapshots(node_key, hub_id, revision, sections, updated_at, "
                "received_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(node_key) DO UPDATE SET "
                "revision=excluded.revision, sections=excluded.sections, "
                "updated_at=excluded.updated_at, received_at=excluded.received_at",
                (
                    node_key,
                    hub_id,
                    revision,
                    json.dumps(sections, sort_keys=True),
                    updated_at,
                    received_at,
                ),
            )

    # -- rate limit hits -------------------------------------------------
    def rate_hit_add(self, scope: str, subject: str, ts: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO rate_hits(scope, subject, ts) VALUES (?, ?, ?)", (scope, subject, ts)
            )

    def rate_hit_timestamps(self, scope: str, subject: str, since: int) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts FROM rate_hits WHERE scope=? AND subject=? AND ts > ? ORDER BY ts",
                (scope, subject, since),
            ).fetchall()
            return [int(r[0]) for r in rows]

    def rate_hit_purge(self, before: int) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM rate_hits WHERE ts < ?", (before,))

    # -- audit -----------------------------------------------------------
    def audit_add(
        self,
        *,
        ts: int,
        hub_id: str,
        event: str,
        node_key: str | None = None,
        credential_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        clean = _metadata_only(detail or {})
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO audit(ts, hub_id, node_key, credential_id, event, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (ts, hub_id, node_key, credential_id, event, json.dumps(clean, sort_keys=True)),
            )

    def audit_recent(
        self,
        *,
        event: str,
        since: int,
        credential_id: str | None = None,
        node_key: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["event = ?", "ts >= ?"]
        params: list[Any] = [event, since]
        if credential_id is not None:
            clauses.append("credential_id = ?")
            params.append(credential_id)
        if node_key is not None:
            clauses.append("node_key = ?")
            params.append(node_key)
        sql = "SELECT * FROM audit WHERE " + " AND ".join(clauses) + " ORDER BY ts, id"
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params)]

    def audit_list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM audit ORDER BY id")]

    def audit_purge(self, before: int) -> int:
        with self._tx() as conn:
            cur = conn.execute("DELETE FROM audit WHERE ts < ?", (before,))
            return cur.rowcount

    # -- consumers -------------------------------------------------------
    def consumer_put(
        self, *, consumer_id: str, token_hash: str, scopes: dict[str, Any], rate_limit_per_min: int
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO consumers"
                "(consumer_id, token_hash, scopes, rate_limit_per_min) "
                "VALUES (?, ?, ?, ?)",
                (consumer_id, token_hash, json.dumps(scopes, sort_keys=True), rate_limit_per_min),
            )

    def consumer_get_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM consumers WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["scopes"] = json.loads(out["scopes"])
            return out

    def consumer_revoke(self, consumer_id: str, state: str = "revoked") -> int:
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE consumers SET state = ? WHERE consumer_id = ?", (state, consumer_id)
            )
            return cur.rowcount

    def cursor_jti_consume(self, cid: str, jti: str, expires_at: int, now: int) -> bool:
        """Atomically mark (cid, jti) consumed; False on duplicate or race."""
        with self._tx() as conn:
            conn.execute("DELETE FROM cursor_replay WHERE expires_at < ?", (now,))
            try:
                conn.execute(
                    "INSERT INTO cursor_replay(cid, jti, expires_at) VALUES (?, ?, ?)",
                    (cid, jti, expires_at),
                )
            except sqlite3.IntegrityError:
                return False
            return True


def _metadata_only(obj: dict[str, Any]) -> dict[str, Any]:
    """Keep audit detail metadata-only: scalars and short strings, never blobs."""
    out: dict[str, Any] = {}
    for key, value in obj.items():
        if not isinstance(key, str) or len(key) > 64:
            continue
        if isinstance(value, (bool, int, float)) or value is None:
            out[key] = value
        elif isinstance(value, str):
            out[key] = value[:200]
        elif isinstance(value, (list, tuple)) and all(
            isinstance(item, (str, int, float, bool)) or item is None for item in value
        ):
            out[key] = [item[:200] if isinstance(item, str) else item for item in value[:32]]
    return out


def now_epoch() -> int:
    return int(time.time())
