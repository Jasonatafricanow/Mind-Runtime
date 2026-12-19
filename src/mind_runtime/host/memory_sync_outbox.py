"""Durable per-agent memory sync outbox (<agent_dir>/memory_sync.sqlite).

When MR-Mem is temporarily unavailable during ``/v1/turns/commit``, the turn
still commits without blocking the user, and its deterministic ``{user,
assistant}`` pair is durably queued here under ``request_id =
mr-turn:<agent_id>:<interaction_id>`` for idempotent replay on subsequent turns,
ticks, or explicit ``POST /v1/agents/{agent_id}/memory/sync``.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_sync_outbox (
    request_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    interaction_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    user_message TEXT NOT NULL,
    assistant_prose TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'synced', 'dead')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    last_error TEXT,
    raw_assistant_reply TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_sync_pending
    ON memory_sync_outbox (status, next_retry_at, created_at);
"""

_MAX_ATTEMPTS = 12


def _utc_iso(value: datetime | None = None) -> str:
    dt = value or datetime.now(UTC)
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(UTC).isoformat()


class MemorySyncOutbox:
    """SQLite-backed durable retry queue for MR-Mem turn commits."""

    def __init__(self, path: str | Path, *, check_same_thread: bool = False) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=check_same_thread)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(memory_sync_outbox)").fetchall()
        }
        if "raw_assistant_reply" not in cols:
            with self._conn:
                self._conn.execute(
                    "ALTER TABLE memory_sync_outbox ADD COLUMN raw_assistant_reply TEXT"
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def enqueue(
        self,
        *,
        request_id: str,
        agent_id: str,
        interaction_id: str,
        session_id: str,
        user_message: str,
        assistant_prose: str,
        occurred_at: datetime,
        timestamp_ms: int,
        last_error: str,
        raw_assistant_reply: str | None = None,
        now: datetime | None = None,
    ) -> None:
        now_dt = (now or datetime.now(UTC)).astimezone(UTC)
        now_iso = now_dt.isoformat()
        occ_iso = _utc_iso(occurred_at)
        err_short = str(last_error)[:500]
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT status FROM memory_sync_outbox WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if existing is not None:
                if existing["status"] == "synced":
                    return
                self._conn.execute(
                    "UPDATE memory_sync_outbox "
                    "SET last_error = ?, next_retry_at = ?, updated_at = ? "
                    "WHERE request_id = ?",
                    (err_short, now_iso, now_iso, request_id),
                )
                return
            self._conn.execute(
                "INSERT INTO memory_sync_outbox ("
                "request_id, agent_id, interaction_id, session_id, "
                "user_message, assistant_prose, occurred_at, timestamp_ms, "
                "status, attempts, next_retry_at, last_error, raw_assistant_reply, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', 1, ?, ?, ?, ?, ?)",
                (
                    request_id,
                    agent_id,
                    interaction_id,
                    session_id,
                    user_message,
                    assistant_prose,
                    occ_iso,
                    int(timestamp_ms),
                    now_iso,
                    err_short,
                    raw_assistant_reply,
                    now_iso,
                    now_iso,
                ),
            )

    def due_pending(
        self,
        *,
        limit: int = 5,
        now: datetime | None = None,
        ignore_schedule: bool = False,
    ) -> list[dict[str, Any]]:
        now_iso = _utc_iso(now)
        with self._lock:
            if ignore_schedule:
                rows = self._conn.execute(
                    "SELECT * FROM memory_sync_outbox "
                    "WHERE status = 'pending' "
                    "ORDER BY created_at ASC, request_id ASC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM memory_sync_outbox "
                    "WHERE status = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?) "
                    "ORDER BY created_at ASC, request_id ASC LIMIT ?",
                    (now_iso, int(limit)),
                ).fetchall()
            return [dict(row) for row in rows]

    def mark_synced(self, request_id: str, *, now: datetime | None = None) -> None:
        now_iso = _utc_iso(now)
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE memory_sync_outbox "
                "SET status = 'synced', next_retry_at = NULL, last_error = NULL, updated_at = ? "
                "WHERE request_id = ?",
                (now_iso, request_id),
            )

    def mark_attempt_failed(
        self,
        request_id: str,
        *,
        error: str,
        now: datetime | None = None,
        max_attempts: int = _MAX_ATTEMPTS,
    ) -> str:
        now_dt = (now or datetime.now(UTC)).astimezone(UTC)
        now_iso = now_dt.isoformat()
        err_short = str(error)[:500]
        with self._lock:
            row = self._conn.execute(
                "SELECT attempts FROM memory_sync_outbox WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            if row is None:
                return "missing"
            attempts = int(row["attempts"]) + 1
            if attempts >= max_attempts:
                with self._conn:
                    self._conn.execute(
                        "UPDATE memory_sync_outbox "
                        "SET status = 'dead', attempts = ?, next_retry_at = NULL, "
                        "last_error = ?, updated_at = ? "
                        "WHERE request_id = ?",
                        (attempts, err_short, now_iso, request_id),
                    )
                return "dead"
            backoff_s = min(300, 2 ** min(attempts, 8))
            next_at = (now_dt + timedelta(seconds=backoff_s)).isoformat()
            with self._conn:
                self._conn.execute(
                    "UPDATE memory_sync_outbox "
                    "SET attempts = ?, next_retry_at = ?, last_error = ?, updated_at = ? "
                    "WHERE request_id = ?",
                    (attempts, next_at, err_short, now_iso, request_id),
                )
            return "pending"

    def counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM memory_sync_outbox GROUP BY status"
            ).fetchall()
            out = {"pending": 0, "synced": 0, "dead": 0}
            for row in rows:
                st = str(row["status"])
                if st in out:
                    out[st] = int(row["cnt"])
            return out

    def pending_count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM memory_sync_outbox WHERE status = 'pending'"
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0
