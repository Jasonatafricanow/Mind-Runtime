"""Durable per-agent, per-session MR-Mem flush watermark store (`memory_watermarks.sqlite`).

Maintains the canonical incremental flush boundary inside Mind-Runtime so external Hosts
never bypass MR to push overlapping 40-message sliding windows directly to MR-Mem.

Guarantees:
- Per-agent isolated SQLite database (WAL mode, thread-safe with RLock).
- Tracks BOTH per-turn durable fingerprints (`session_id`, `role`, `content_sha256`,
  optional `message_id`, `occurred_at_epoch`) AND session-level monotonic watermarks
  (`last_flushed_timestamp`, `last_flushed_seq`, `last_window_id`, `last_msg_from`,
  `last_msg_to`, `total_flushed`).
- Turns committed via `/v1/turns/commit` and turns flushed via
  `/v1/agents/{agent_id}/memory/compact-flush` share the same watermark store,
  eliminating duplicate ingestion across normal turns, compaction handshakes, and
  process restarts.
- Atomic fail-closed semantics: callers record watermarks ONLY after MR-Mem returns
  a confirmed commit/duplicate receipt.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_session_watermarks (
    session_id TEXT PRIMARY KEY,
    last_flushed_timestamp TEXT NOT NULL DEFAULT '',
    last_flushed_epoch REAL NOT NULL DEFAULT 0.0,
    last_flushed_seq INTEGER NOT NULL DEFAULT -1,
    last_message_id TEXT NOT NULL DEFAULT '',
    last_window_id TEXT NOT NULL DEFAULT '',
    last_window_sha256 TEXT NOT NULL DEFAULT '',
    last_msg_from TEXT NOT NULL DEFAULT '',
    last_msg_to TEXT NOT NULL DEFAULT '',
    total_flushed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_flushed_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL DEFAULT '',
    occurred_epoch REAL NOT NULL DEFAULT 0.0,
    seq INTEGER,
    source TEXT NOT NULL DEFAULT 'compact_flush',
    recorded_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mft_session_fp
    ON memory_flushed_turns (session_id, role, content_sha256);

CREATE INDEX IF NOT EXISTS idx_mft_session_msgid
    ON memory_flushed_turns (session_id, message_id);
"""

_HIDDEN_TAGS_RE = re.compile(
    r"<(mr_ir|mr_mem_proposal|memory|state)\b[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)
_UNCLOSED_HIDDEN_RE = re.compile(
    r"<(mr_ir|mr_mem_proposal)\b[\s\S]*$",
    re.IGNORECASE,
)
_TIMESTAMP_MATCH_TOLERANCE_S = 120.0
_MAX_TURN_ROWS_PER_SESSION = 4000


def clean_dialogue_text(raw: Any) -> str:
    """Normalize text from string or multimodal content blocks, stripping hidden MR tags."""
    if isinstance(raw, str):
        text = raw
    elif isinstance(raw, list):
        parts = [
            str(p.get("text") or "")
            for p in raw
            if isinstance(p, Mapping)
            and p.get("type") == "text"
            and isinstance(p.get("text"), str)
        ]
        text = "\n".join(parts)
    else:
        text = str(raw or "")
    text = _HIDDEN_TAGS_RE.sub("", text)
    text = _UNCLOSED_HIDDEN_RE.sub("", text)
    return text.strip()


def content_fingerprint(role: str, content: str) -> str:
    """Deterministic SHA-256 fingerprint over normalized `(role, content)`."""
    norm_role = (role or "").strip().lower()
    norm_content = " ".join((content or "").split())
    return hashlib.sha256(f"{norm_role}\x00{norm_content}".encode()).hexdigest()


def parse_timestamp_utc(raw: Any) -> tuple[str, float]:
    """Parse ISO-8601 string, datetime, or epoch (s/ms) to `(iso_z, epoch_s)`."""
    if raw is None or isinstance(raw, bool):
        return "", 0.0
    if isinstance(raw, datetime):
        dt = raw.astimezone(UTC) if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), dt.timestamp()
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return "", 0.0
        secs = val / 1000.0 if abs(val) > 1e11 else val
        dt = datetime.fromtimestamp(secs, tz=UTC)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), secs
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return "", 0.0
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return text, 0.0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        dt_utc = dt.astimezone(UTC)
        return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), dt_utc.timestamp()
    return "", 0.0


@dataclass(frozen=True, slots=True)
class NormalizedFlushTurn:
    """Canonical representation of one candidate dialogue turn for incremental flushing."""

    role: str
    speaker: str
    content: str
    content_sha256: str
    timestamp_iso: str
    timestamp_epoch: float
    message_id: str = ""
    seq: int | None = None

    def to_mr_mem_message(self, *, session_id: str, fallback_iso: str) -> dict[str, Any]:
        return {
            "role": self.role,
            "speaker": self.speaker,
            "content": self.content,
            "timestamp": self.timestamp_iso or fallback_iso,
            "session_id": session_id,
        }


class MemoryWatermarkStore:
    """SQLite-backed durable watermark & incremental turn dedup ledger per agent."""

    def __init__(self, path: str | Path, *, check_same_thread: bool = False) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=check_same_thread)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_watermark(self, session_id: str) -> dict[str, Any] | None:
        sid = session_id.strip()
        if not sid:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM memory_session_watermarks WHERE session_id = ?",
                (sid,),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_watermarks(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memory_session_watermarks ORDER BY updated_at DESC, session_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def session_count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM memory_session_watermarks"
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def filter_unflushed(
        self,
        session_id: str,
        candidates: Sequence[NormalizedFlushTurn],
    ) -> tuple[list[NormalizedFlushTurn], int]:
        """Return `(unseen_turns, skipped_count)` strictly above the persisted watermark."""
        sid = session_id.strip()
        if not sid or not candidates:
            return [], 0

        with self._lock:
            wm = self._conn.execute(
                "SELECT last_flushed_epoch, last_flushed_seq "
                "FROM memory_session_watermarks WHERE session_id = ?",
                (sid,),
            ).fetchone()
            wm_epoch = float(wm["last_flushed_epoch"]) if wm is not None else 0.0
            wm_seq = int(wm["last_flushed_seq"]) if wm is not None else -1

            rows = self._conn.execute(
                "SELECT role, content_sha256, message_id, occurred_epoch "
                "FROM memory_flushed_turns WHERE session_id = ?",
                (sid,),
            ).fetchall()

        seen_msg_ids: set[str] = set()
        seen_fp_epochs: dict[tuple[str, str], list[float]] = {}
        for r in rows:
            mid = str(r["message_id"] or "").strip()
            if mid:
                seen_msg_ids.add(mid)
            fp_key = (str(r["role"]), str(r["content_sha256"]))
            seen_fp_epochs.setdefault(fp_key, []).append(float(r["occurred_epoch"] or 0.0))

        batch_seen_msg_ids: set[str] = set()
        batch_seen_fp_ts: set[tuple[str, str, int]] = set()
        unseen: list[NormalizedFlushTurn] = []
        skipped = 0

        for cand in candidates:
            # 1. Explicit monotonic sequence watermark
            if cand.seq is not None and wm_seq >= 0 and cand.seq <= wm_seq:
                skipped += 1
                continue

            # 2. Explicit message_id deduplication (persisted + within-batch)
            if cand.message_id:
                if cand.message_id in seen_msg_ids or cand.message_id in batch_seen_msg_ids:
                    skipped += 1
                    continue

            # 3. Persisted (role, content_sha256) deduplication with timestamp awareness:
            #    - Sliding window re-sends old turns with ts <= wm_epoch or matching ts -> SKIP
            #    - Turn committed via /v1/turns/commit has matching fp within ±120s -> SKIP
            #    - Genuinely new repeat message (e.g. "好的" 5 minutes later) -> KEEP
            fp_key = (cand.role, cand.content_sha256)
            prior_epochs = seen_fp_epochs.get(fp_key)
            if prior_epochs is not None:
                if cand.timestamp_epoch <= 0.0:
                    skipped += 1
                    continue
                matched_epoch = any(
                    ep <= 0.0
                    or abs(cand.timestamp_epoch - ep) <= _TIMESTAMP_MATCH_TOLERANCE_S
                    for ep in prior_epochs
                )
                if matched_epoch or (
                    not cand.message_id
                    and wm_epoch > 0.0
                    and cand.timestamp_epoch <= wm_epoch + _TIMESTAMP_MATCH_TOLERANCE_S
                ):
                    skipped += 1
                    continue

            # 4. Within-batch exact duplicate suppression
            ts_bucket = int(cand.timestamp_epoch) if cand.timestamp_epoch > 0.0 else 0
            batch_key = (cand.role, cand.content_sha256, ts_bucket)
            if batch_key in batch_seen_fp_ts:
                skipped += 1
                continue

            if cand.message_id:
                batch_seen_msg_ids.add(cand.message_id)
            batch_seen_fp_ts.add(batch_key)
            unseen.append(cand)

        return unseen, skipped

    def record_flushed(
        self,
        *,
        session_id: str,
        turns: Sequence[NormalizedFlushTurn],
        source: str = "compact_flush",
        window_id: str = "",
        window_sha256: str = "",
        msg_from: str = "",
        msg_to: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Atomically persist newly flushed turns and advance session watermark."""
        sid = session_id.strip()
        if not sid:
            raise ValueError("session_id must be nonempty")
        now_iso = (now or datetime.now(UTC)).astimezone(UTC).isoformat()

        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT * FROM memory_session_watermarks WHERE session_id = ?",
                (sid,),
            ).fetchone()
            last_ts = str(existing["last_flushed_timestamp"]) if existing else ""
            last_epoch = float(existing["last_flushed_epoch"]) if existing else 0.0
            last_seq = int(existing["last_flushed_seq"]) if existing else -1
            last_mid = str(existing["last_message_id"]) if existing else ""
            last_wid = str(existing["last_window_id"]) if existing else ""
            last_wsha = str(existing["last_window_sha256"]) if existing else ""
            last_mfrom = str(existing["last_msg_from"]) if existing else ""
            last_mto = str(existing["last_msg_to"]) if existing else ""
            total_flushed = int(existing["total_flushed"]) if existing else 0

            for t in turns:
                self._conn.execute(
                    "INSERT INTO memory_flushed_turns ("
                    "session_id, role, content_sha256, message_id, "
                    "occurred_at, occurred_epoch, seq, source, recorded_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        sid,
                        t.role,
                        t.content_sha256,
                        t.message_id,
                        t.timestamp_iso,
                        float(t.timestamp_epoch),
                        t.seq,
                        source,
                        now_iso,
                    ),
                )
                total_flushed += 1
                if t.timestamp_epoch >= last_epoch and t.timestamp_iso:
                    last_epoch = float(t.timestamp_epoch)
                    last_ts = t.timestamp_iso
                if t.seq is not None and t.seq > last_seq:
                    last_seq = int(t.seq)
                if t.message_id:
                    last_mid = t.message_id

            if window_id:
                last_wid = window_id
            if window_sha256:
                last_wsha = window_sha256
            if msg_from:
                last_mfrom = msg_from
            if msg_to:
                last_mto = msg_to

            self._conn.execute(
                "INSERT INTO memory_session_watermarks ("
                "session_id, last_flushed_timestamp, last_flushed_epoch, last_flushed_seq, "
                "last_message_id, last_window_id, last_window_sha256, "
                "last_msg_from, last_msg_to, total_flushed, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "last_flushed_timestamp = excluded.last_flushed_timestamp, "
                "last_flushed_epoch = excluded.last_flushed_epoch, "
                "last_flushed_seq = excluded.last_flushed_seq, "
                "last_message_id = excluded.last_message_id, "
                "last_window_id = excluded.last_window_id, "
                "last_window_sha256 = excluded.last_window_sha256, "
                "last_msg_from = excluded.last_msg_from, "
                "last_msg_to = excluded.last_msg_to, "
                "total_flushed = excluded.total_flushed, "
                "updated_at = excluded.updated_at",
                (
                    sid,
                    last_ts,
                    last_epoch,
                    last_seq,
                    last_mid,
                    last_wid,
                    last_wsha,
                    last_mfrom,
                    last_mto,
                    total_flushed,
                    now_iso,
                ),
            )

            # Bound per-session turn history table size to prevent unbounded growth
            count_row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM memory_flushed_turns WHERE session_id = ?",
                (sid,),
            ).fetchone()
            if count_row is not None and int(count_row["cnt"]) > _MAX_TURN_ROWS_PER_SESSION:
                excess = int(count_row["cnt"]) - _MAX_TURN_ROWS_PER_SESSION
                self._conn.execute(
                    "DELETE FROM memory_flushed_turns WHERE id IN ("
                    "SELECT id FROM memory_flushed_turns WHERE session_id = ? "
                    "ORDER BY id ASC LIMIT ?)",
                    (sid, excess),
                )

            updated = self._conn.execute(
                "SELECT * FROM memory_session_watermarks WHERE session_id = ?",
                (sid,),
            ).fetchone()
            assert updated is not None
            return dict(updated)

    def record_committed_turn(
        self,
        *,
        session_id: str,
        user_message: str,
        assistant_prose: str,
        occurred_at: datetime,
        interaction_id: str = "",
        window_id: str = "",
    ) -> dict[str, Any]:
        """Record a turn committed through `/v1/turns/commit` so compaction never re-flushes it."""
        iso_ts, ep = parse_timestamp_utc(occurred_at)
        turns: list[NormalizedFlushTurn] = []
        clean_user = clean_dialogue_text(user_message)
        if clean_user:
            turns.append(
                NormalizedFlushTurn(
                    role="user",
                    speaker="User",
                    content=clean_user,
                    content_sha256=content_fingerprint("user", clean_user),
                    timestamp_iso=iso_ts,
                    timestamp_epoch=ep,
                    message_id=f"{interaction_id}:user" if interaction_id else "",
                )
            )
        clean_asst = clean_dialogue_text(assistant_prose)
        if clean_asst:
            turns.append(
                NormalizedFlushTurn(
                    role="assistant",
                    speaker="Assistant",
                    content=clean_asst,
                    content_sha256=content_fingerprint("assistant", clean_asst),
                    timestamp_iso=iso_ts,
                    timestamp_epoch=ep,
                    message_id=f"{interaction_id}:assistant" if interaction_id else "",
                )
            )
        if not turns:
            wm = self.get_watermark(session_id)
            return wm or {"session_id": session_id.strip(), "total_flushed": 0}
        return self.record_flushed(
            session_id=session_id,
            turns=turns,
            source="turn_commit",
            window_id=window_id,
        )

    def clear_session(self, session_id: str | None = None) -> None:
        """Clear persisted watermark(s) after a physical memory purge."""
        with self._lock, self._conn:
            if session_id is not None and session_id.strip():
                sid = session_id.strip()
                self._conn.execute(
                    "DELETE FROM memory_flushed_turns WHERE session_id = ?",
                    (sid,),
                )
                self._conn.execute(
                    "DELETE FROM memory_session_watermarks WHERE session_id = ?",
                    (sid,),
                )
            else:
                self._conn.execute("DELETE FROM memory_flushed_turns")
                self._conn.execute("DELETE FROM memory_session_watermarks")


__all__ = [
    "MemoryWatermarkStore",
    "NormalizedFlushTurn",
    "clean_dialogue_text",
    "content_fingerprint",
    "parse_timestamp_utc",
]
