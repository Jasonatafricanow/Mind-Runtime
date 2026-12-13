"""Durable cross-restart proactive delivery ledger and policy-fact derivation.

Stores committed proactive deliveries in ``delivery.sqlite`` under table
``proactive_receipts`` keyed by ``wake_id`` with unique ``delivery_receipt_id``
from external dispatchers (e.g. Agent-WorkBench ``outbox_dispatcher``).

Read-only policy facts derived from ``proactive_receipts`` + ``FactBackend``:
- ``conversation.active``
- ``counter.last_proactive_at``
- ``counter.unanswered_proactive_count``
- ``counter.proactive_sent_today``
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from mind_runtime.contracts import DeliveryStatus, InteractionStatus, PreviousExpression, Scope
from mind_runtime.contracts.common import require_non_empty
from mind_runtime.facts.persistence import FactBackend

_OPERATIONAL_SOURCE_TYPE = "settled_action_projection"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS proactive_receipts (
    wake_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    prose TEXT NOT NULL,
    delivery_receipt_id TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    inspiration_material_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_proactive_receipts_committed_at
    ON proactive_receipts (committed_at);
CREATE TABLE IF NOT EXISTS sent_expressions (
    expression_id TEXT PRIMARY KEY,
    prose TEXT NOT NULL,
    receipt_ref TEXT NOT NULL,
    sent_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sent_expressions_sent_at
    ON sent_expressions (sent_at);
CREATE TABLE IF NOT EXISTS proactive_authorizations (
    wake_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    interaction_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    action_type TEXT NOT NULL,
    woken_at TEXT NOT NULL,
    clean_prose TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'authorized'
        CHECK (status IN ('authorized', 'committed', 'aborted')),
    abort_reason TEXT,
    updated_at TEXT NOT NULL,
    inspiration_material_id TEXT
);
CREATE TABLE IF NOT EXISTS pending_proactive_inspirations (
    agent_id TEXT PRIMARY KEY,
    wake_id TEXT NOT NULL,
    material_id TEXT NOT NULL,
    committed_at TEXT NOT NULL
);
"""


def _require_aware_utc(value: datetime, field: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value.astimezone(UTC)


class ProactiveDeliveryLedger:
    """Durable proactive delivery receipt ledger backed by ``delivery.sqlite``."""

    def __init__(self, path: str | Path, *, check_same_thread: bool = False) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self._path), check_same_thread=check_same_thread)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(_SCHEMA)
        self._migrate_schema()

    def _migrate_schema(self) -> None:
        for table in ("proactive_authorizations", "proactive_receipts"):
            cols = {
                str(r["name"])
                for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "inspiration_material_id" not in cols:
                with self._conn:
                    self._conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN inspiration_material_id TEXT"
                    )

    def close(self) -> None:
        self._conn.close()

    def record_delivery(
        self,
        *,
        wake_id: str,
        agent_id: str,
        intent_id: str,
        action_type: str,
        prose: str,
        delivery_receipt_id: str,
        channel: str,
        committed_at: datetime,
        inspiration_material_id: str | None = None,
    ) -> bool:
        """Idempotently record a settled external proactive delivery receipt.

        Returns ``True`` on first insert, ``False`` on exact idempotent replay
        (same ``wake_id`` and ``delivery_receipt_id``). Raises ``ValueError`` if
        the same ``wake_id`` is replayed with a conflicting receipt ID or if a
        different ``wake_id`` reuses an existing ``delivery_receipt_id``.
        """
        require_non_empty(wake_id, "wake_id")
        require_non_empty(agent_id, "agent_id")
        require_non_empty(intent_id, "intent_id")
        require_non_empty(action_type, "action_type")
        require_non_empty(delivery_receipt_id, "delivery_receipt_id")
        require_non_empty(channel, "channel")
        committed_utc = _require_aware_utc(committed_at, "committed_at")
        clean_mat_id = (
            inspiration_material_id.strip()
            if isinstance(inspiration_material_id, str) and inspiration_material_id.strip()
            else None
        )

        existing = self._conn.execute(
            "SELECT delivery_receipt_id FROM proactive_receipts WHERE wake_id = ?",
            (wake_id,),
        ).fetchone()
        if existing is not None:
            if existing["delivery_receipt_id"] == delivery_receipt_id:
                return False
            raise ValueError(
                f"conflicting delivery_receipt_id for wake_id {wake_id!r}"
            )

        try:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO proactive_receipts ("
                    "wake_id, agent_id, intent_id, action_type, prose, "
                    "delivery_receipt_id, channel, committed_at, inspiration_material_id"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        wake_id,
                        agent_id,
                        intent_id,
                        action_type,
                        prose,
                        delivery_receipt_id,
                        channel,
                        committed_utc.isoformat(),
                        clean_mat_id,
                    ),
                )
                normalized = " ".join(prose.split())
                if normalized:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO sent_expressions ("
                        "expression_id, prose, receipt_ref, sent_at"
                        ") VALUES (?, ?, ?, ?)",
                        (
                            f"proactive-{wake_id}",
                            normalized,
                            delivery_receipt_id,
                            committed_utc.isoformat(),
                        ),
                    )
                self._conn.execute(
                    "UPDATE proactive_authorizations "
                    "SET status = 'committed', updated_at = ?, "
                    "    inspiration_material_id = COALESCE(inspiration_material_id, ?) "
                    "WHERE wake_id = ?",
                    (committed_utc.isoformat(), clean_mat_id, wake_id),
                )
                if clean_mat_id is not None:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO pending_proactive_inspirations ("
                        "agent_id, wake_id, material_id, committed_at"
                        ") VALUES (?, ?, ?, ?)",
                        (
                            agent_id,
                            wake_id,
                            clean_mat_id,
                            committed_utc.isoformat(),
                        ),
                    )
            return True
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                f"duplicate delivery_receipt_id {delivery_receipt_id!r}"
            ) from exc

    def get_receipt(self, wake_id: str) -> dict[str, str] | None:
        row = self._conn.execute(
            "SELECT wake_id, agent_id, intent_id, action_type, prose, "
            "delivery_receipt_id, channel, committed_at, inspiration_material_id "
            "FROM proactive_receipts WHERE wake_id = ?",
            (wake_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_authorization(self, wake_id: str) -> dict[str, str] | None:
        row = self._conn.execute(
            "SELECT wake_id, agent_id, interaction_id, intent_id, action_type, "
            "woken_at, clean_prose, status, abort_reason, updated_at, "
            "inspiration_material_id "
            "FROM proactive_authorizations WHERE wake_id = ?",
            (wake_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def record_authorization(
        self,
        *,
        wake_id: str,
        agent_id: str,
        interaction_id: str,
        intent_id: str,
        action_type: str,
        woken_at: datetime,
        clean_prose: str,
        updated_at: datetime | None = None,
        inspiration_material_id: str | None = None,
    ) -> None:
        """Persist a guard-accepted proactive wake authorization stub."""
        require_non_empty(wake_id, "wake_id")
        require_non_empty(agent_id, "agent_id")
        require_non_empty(interaction_id, "interaction_id")
        require_non_empty(intent_id, "intent_id")
        require_non_empty(action_type, "action_type")
        woken_utc = _require_aware_utc(woken_at, "woken_at")
        updated_utc = _require_aware_utc(updated_at or datetime.now(UTC), "updated_at")
        clean_mat_id = (
            inspiration_material_id.strip()
            if isinstance(inspiration_material_id, str) and inspiration_material_id.strip()
            else None
        )
        existing = self.get_authorization(wake_id)
        if existing is not None:
            if existing["status"] in ("committed", "aborted"):
                raise ValueError(
                    f"proactive authorization {wake_id!r} already {existing['status']}"
                )
            with self._conn:
                self._conn.execute(
                    "UPDATE proactive_authorizations "
                    "SET clean_prose = ?, updated_at = ?, "
                    "    inspiration_material_id = COALESCE(?, inspiration_material_id) "
                    "WHERE wake_id = ? AND status = 'authorized'",
                    (clean_prose, updated_utc.isoformat(), clean_mat_id, wake_id),
                )
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO proactive_authorizations ("
                "wake_id, agent_id, interaction_id, intent_id, action_type, "
                "woken_at, clean_prose, status, abort_reason, updated_at, "
                "inspiration_material_id"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 'authorized', NULL, ?, ?)",
                (
                    wake_id,
                    agent_id,
                    interaction_id,
                    intent_id,
                    action_type,
                    woken_utc.isoformat(),
                    clean_prose,
                    updated_utc.isoformat(),
                    clean_mat_id,
                ),
            )

    def get_pending_proactive_inspiration(
        self,
        *,
        agent_id: str,
        now: datetime,
        ttl_hours: int = 24,
    ) -> str | None:
        """Return the latest unanswered proactive inspiration ID for ``agent_id`` within TTL."""
        require_non_empty(agent_id, "agent_id")
        now_utc = _require_aware_utc(now, "now")
        row = self._conn.execute(
            "SELECT material_id, committed_at FROM pending_proactive_inspirations "
            "WHERE agent_id = ?",
            (agent_id,),
        ).fetchone()
        if row is None:
            return None
        committed_utc = datetime.fromisoformat(str(row["committed_at"])).astimezone(UTC)
        if (now_utc - committed_utc) > timedelta(hours=max(1, int(ttl_hours))):
            with self._conn:
                self._conn.execute(
                    "DELETE FROM pending_proactive_inspirations WHERE agent_id = ?",
                    (agent_id,),
                )
            return None
        mat_id = str(row["material_id"]).strip()
        return mat_id or None

    def clear_pending_proactive_inspiration(self, *, agent_id: str) -> None:
        """Clear the pending unanswered proactive inspiration marker after a normal user turn."""
        require_non_empty(agent_id, "agent_id")
        with self._conn:
            self._conn.execute(
                "DELETE FROM pending_proactive_inspirations WHERE agent_id = ?",
                (agent_id,),
            )

    def mark_aborted(
        self,
        *,
        wake_id: str,
        agent_id: str,
        reason: str,
        updated_at: datetime,
    ) -> str:
        """Mark an authorized wake stub as aborted (idempotent; raises if committed)."""
        require_non_empty(wake_id, "wake_id")
        require_non_empty(agent_id, "agent_id")
        updated_utc = _require_aware_utc(updated_at, "updated_at")
        receipt = self.get_receipt(wake_id)
        if receipt is not None:
            raise ValueError("wake_already_committed")
        existing = self.get_authorization(wake_id)
        if existing is None:
            return "unknown"
        if existing["agent_id"] != agent_id:
            raise ValueError("wake_agent_mismatch")
        if existing["status"] == "committed":
            raise ValueError("wake_already_committed")
        if existing["status"] == "aborted":
            return "already_aborted"
        with self._conn:
            self._conn.execute(
                "UPDATE proactive_authorizations "
                "SET status = 'aborted', abort_reason = ?, updated_at = ? "
                "WHERE wake_id = ?",
                (reason, updated_utc.isoformat(), wake_id),
            )
        return "aborted"

    def list_receipts(self) -> tuple[dict[str, str], ...]:
        rows = self._conn.execute(
            "SELECT wake_id, agent_id, intent_id, action_type, prose, "
            "delivery_receipt_id, channel, committed_at "
            "FROM proactive_receipts ORDER BY committed_at ASC, wake_id ASC"
        ).fetchall()
        return tuple(dict(row) for row in rows)

    def record_sent_expression(
        self,
        *,
        expression_id: str,
        prose: str,
        receipt_ref: str,
        sent_at: datetime,
    ) -> None:
        """Durably record the latest committed assistant expression for anti-repetition."""
        normalized = " ".join(prose.split())
        if not normalized:
            return
        require_non_empty(expression_id, "expression_id")
        require_non_empty(receipt_ref, "receipt_ref")
        sent_utc = _require_aware_utc(sent_at, "sent_at")
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO sent_expressions ("
                "expression_id, prose, receipt_ref, sent_at"
                ") VALUES (?, ?, ?, ?)",
                (expression_id, normalized, receipt_ref, sent_utc.isoformat()),
            )

    def latest_previous_expression(
        self,
        *,
        scope: Scope,
        origin_runtime_id: str,
        action_type: str,
    ) -> PreviousExpression | None:
        """Return the most recent sent expression formatted for ``DecisionContextCompiler``."""
        row = self._conn.execute(
            "SELECT expression_id, prose, receipt_ref, sent_at "
            "FROM sent_expressions ORDER BY sent_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return PreviousExpression(
            expression_id=str(row["expression_id"]),
            scope=scope,
            origin_runtime_id=origin_runtime_id,
            action_type=action_type,
            text=str(row["prose"]),
            receipt_ref=str(row["receipt_ref"]),
            delivery_status=DeliveryStatus.SENT,
            sent_at=datetime.fromisoformat(str(row["sent_at"])).astimezone(UTC),
        )

    def _last_user_interaction_at(
        self, fact_backend: FactBackend, *, now_utc: datetime
    ) -> datetime | None:
        aborted_ids: set[str] = set()
        latest: datetime | None = None

        for interaction in fact_backend.load_interactions():
            if interaction.status is InteractionStatus.ABORTED:
                aborted_ids.add(interaction.interaction_id)
                continue
            ts = interaction.started_at.astimezone(UTC)
            if ts <= now_utc and (latest is None or ts > latest):
                latest = ts

        for evidence, interaction_id in fact_backend.load_evidence():
            if not interaction_id or interaction_id in aborted_ids:
                continue
            if evidence.source_type == _OPERATIONAL_SOURCE_TYPE or interaction_id.startswith(
                "operational-"
            ):
                continue
            ts = evidence.occurred_at.astimezone(UTC)
            if ts <= now_utc and (latest is None or ts > latest):
                latest = ts

        return latest

    def policy_facts(
        self,
        *,
        fact_backend: FactBackend,
        active_turn: bool,
        now: datetime,
        timezone_name: str,
        active_window: timedelta = timedelta(minutes=15),
    ) -> tuple[tuple[str, str], ...]:
        """Derive anti-spam & conversation-activity policy facts read-only."""
        now_utc = _require_aware_utc(now, "now")
        tz = ZoneInfo(timezone_name)
        last_user_at = self._last_user_interaction_at(fact_backend, now_utc=now_utc)

        is_active = bool(active_turn) or (
            last_user_at is not None
            and 0.0 <= (now_utc - last_user_at).total_seconds() < active_window.total_seconds()
        )

        rows = self._conn.execute(
            "SELECT committed_at FROM proactive_receipts ORDER BY committed_at ASC"
        ).fetchall()
        receipt_times: list[datetime] = []
        for row in rows:
            ts = datetime.fromisoformat(row["committed_at"]).astimezone(UTC)
            if ts <= now_utc:
                receipt_times.append(ts)

        facts: list[tuple[str, str]] = [
            ("conversation.active", "true" if is_active else "false"),
        ]
        if receipt_times:
            facts.append(("counter.last_proactive_at", receipt_times[-1].isoformat()))

        if last_user_at is None:
            unanswered = len(receipt_times)
        else:
            unanswered = sum(1 for ts in receipt_times if ts > last_user_at)
        facts.append(("counter.unanswered_proactive_count", str(unanswered)))

        today_local = now_utc.astimezone(tz).date()
        sent_today = sum(1 for ts in receipt_times if ts.astimezone(tz).date() == today_local)
        facts.append(("counter.proactive_sent_today", str(sent_today)))
        return tuple(facts)
