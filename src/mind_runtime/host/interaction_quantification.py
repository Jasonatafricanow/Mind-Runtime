"""Pure read-only calculator for OuterInteractionQuantification.

Architectural boundary (ADR-0034 / slow-state supersession):
- Strictly read-only projection over the factual plane (``FactBackend``).
- Never writes to ``cognition_state.sqlite`` or any cognitive store.
- Never feeds back into ``DecisionContext``, ``Situation``, or Body prompts.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mind_runtime.contracts import InteractionStatus, OuterInteractionQuantification
from mind_runtime.facts.persistence import FactBackend

_ACTIVITY_DECAY_HOURS = 72.0
_ACTIVITY_LOG_SATURATION_CEILING = 250.0
_OPERATIONAL_SOURCE_TYPE = "settled_action_projection"
INTERACTION_BASELINE_FILENAME = "interaction_baseline.json"

_ACTIVITY_TIERS: tuple[tuple[float, str, str], ...] = (
    (0.0, "dormant", "沉寂"),
    (0.30, "light", "偶尔寒暄"),
    (0.55, "steady", "平稳日常"),
    (0.80, "warm", "热络活跃"),
    (1.01, "vivid", "高频热聊"),
)


def classify_activity_tier(score: float) -> tuple[str, str]:
    """Map ``recent_activity_score`` in [0, 1] to (tier_code, label_zh)."""
    if score <= 0.0:
        return ("dormant", "沉寂")
    for upper, code, label in _ACTIVITY_TIERS[1:]:
        if score < upper:
            return (code, label)
    return ("vivid", "高频热聊")


def _require_aware_utc(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def _resolve_tz(timezone_name: str) -> tzinfo:
    try:
        return ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        if timezone_name == "Asia/Shanghai":
            return timezone(timedelta(hours=8))
        return UTC


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _non_negative_int(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return max(0, raw)
    if isinstance(raw, float) and math.isfinite(raw):
        return max(0, int(raw))
    return 0


def load_interaction_baseline(agent_dir: Path) -> dict[str, Any] | None:
    """Read optional read-only pre-MR historical baseline from ``agent_dir``.

    Returns ``None`` if the file does not exist or cannot be parsed as a JSON
    object. Never creates or mutates any file.
    """
    path = agent_dir / INTERACTION_BASELINE_FILENAME
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def compute_outer_interaction_quantification(
    fact_backend: FactBackend,
    *,
    scope_id: str,
    now: datetime,
    window_days: int = 7,
    historical_baseline: Mapping[str, Any] | None = None,
    timezone_name: str = "Asia/Shanghai",
) -> OuterInteractionQuantification:
    """Compute a read-only ``OuterInteractionQuantification`` snapshot.

    Reads recorded interactions with ``occurred_at <= now`` (deduplicated by
    ``interaction_id`` and sorted chronologically) from ``fact_backend``,
    combining explicit ``interactions`` rows with admitted non-operational
    evidence rows so live turn pipelines are reflected accurately.

    When ``historical_baseline`` is supplied (e.g. from a read-only
    ``interaction_baseline.json`` summarizing pre-MR history prior to
    ``cutoff_at``), cumulative display metrics (``total_interactions``,
    ``active_days``, ``companion_days``) incorporate the verified historical
    baseline while leaving the rolling window metrics (``interaction_count``,
    ``recent_activity_score``, ``interactions_24h``) strictly driven by live
    recent activity.
    """
    if isinstance(window_days, bool) or window_days < 1:
        raise ValueError("window_days must be a positive integer")
    now_utc = _require_aware_utc(now, "now")

    aborted_ids: set[str] = set()
    occurred_by_id: dict[str, datetime] = {}

    for interaction in fact_backend.load_interactions():
        if interaction.status is InteractionStatus.ABORTED:
            aborted_ids.add(interaction.interaction_id)
            continue
        ts = interaction.started_at.astimezone(UTC)
        if ts <= now_utc:
            prev = occurred_by_id.get(interaction.interaction_id)
            if prev is None or ts < prev:
                occurred_by_id[interaction.interaction_id] = ts

    for evidence, interaction_id in fact_backend.load_evidence():
        if not interaction_id or interaction_id in aborted_ids:
            continue
        if evidence.source_type == _OPERATIONAL_SOURCE_TYPE or interaction_id.startswith(
            "operational-"
        ):
            continue
        ts = evidence.occurred_at.astimezone(UTC)
        if ts <= now_utc:
            prev = occurred_by_id.get(interaction_id)
            if prev is None or ts < prev:
                occurred_by_id[interaction_id] = ts

    ordered_timestamps = sorted(occurred_by_id.values())
    live_total = len(ordered_timestamps)

    window_start = now_utc - timedelta(days=window_days)
    window_timestamps = [ts for ts in ordered_timestamps if ts >= window_start]
    interaction_count = len(window_timestamps)

    cutoff_24h = now_utc - timedelta(hours=24)
    count_24h = sum(1 for ts in ordered_timestamps if ts >= cutoff_24h)

    last_at = ordered_timestamps[-1] if ordered_timestamps else None
    hours_since_last = (
        (now_utc - last_at).total_seconds() / 3600.0 if last_at is not None else None
    )

    if not window_timestamps:
        recent_activity_score = 0.0
    else:
        weighted_sum = sum(
            math.exp(-max(0.0, (now_utc - ts).total_seconds() / 3600.0) / _ACTIVITY_DECAY_HOURS)
            for ts in window_timestamps
        )
        recent_activity_score = round(
            min(1.0, math.log1p(weighted_sum) / math.log1p(_ACTIVITY_LOG_SATURATION_CEILING)),
            4,
        )

    hours_since_last_val = round(hours_since_last, 2) if hours_since_last is not None else -1.0

    if historical_baseline:
        prior_interactions = _non_negative_int(historical_baseline.get("prior_interactions"))
        cutoff_dt = _parse_iso_utc(historical_baseline.get("cutoff_at"))
        live_post_cutoff = (
            [ts for ts in ordered_timestamps if ts >= cutoff_dt]
            if cutoff_dt is not None
            else ordered_timestamps
        )
        total_count = prior_interactions + len(live_post_cutoff)

        tz = _resolve_tz(timezone_name)
        live_days = {ts.astimezone(tz).date().isoformat() for ts in live_post_cutoff}
        prior_active_days = _non_negative_int(historical_baseline.get("prior_active_days"))
        prior_last_day = historical_baseline.get("prior_last_active_day")
        overlap = 1 if (isinstance(prior_last_day, str) and prior_last_day in live_days) else 0
        active_days = max(0, prior_active_days + len(live_days) - overlap)

        first_dt = _parse_iso_utc(historical_baseline.get("first_interaction_at"))
        if first_dt is None and ordered_timestamps:
            first_dt = ordered_timestamps[0]
        if first_dt is not None and first_dt <= now_utc:
            companion_days = max(
                1,
                (now_utc.astimezone(tz).date() - first_dt.astimezone(tz).date()).days + 1,
            )
        else:
            companion_days = 0

        dimensions: tuple[tuple[str, float], ...] = (
            ("window_days", float(window_days)),
            ("total_interactions", float(total_count)),
            ("live_interactions", float(live_total)),
            ("historical_interactions", float(prior_interactions)),
            ("interactions_24h", float(count_24h)),
            ("hours_since_last", hours_since_last_val),
            ("active_days", float(active_days)),
            ("companion_days", float(companion_days)),
        )
    else:
        dimensions = (
            ("window_days", float(window_days)),
            ("total_interactions", float(live_total)),
            ("interactions_24h", float(count_24h)),
            ("hours_since_last", hours_since_last_val),
        )

    return OuterInteractionQuantification(
        scope_id=scope_id,
        interaction_count=interaction_count,
        recent_activity_score=recent_activity_score,
        dimensions=dimensions,
        observed_at=now_utc.isoformat(),
    )


def build_interaction_quantification_payload(
    fact_backend: FactBackend,
    *,
    scope_id: str,
    now: datetime,
    window_days: int = 7,
    historical_baseline: Mapping[str, Any] | None = None,
    timezone_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Build the full JSON payload for display/visual dashboards (strictly read-only)."""
    now_utc = _require_aware_utc(now, "now")
    snapshot = compute_outer_interaction_quantification(
        fact_backend,
        scope_id=scope_id,
        now=now_utc,
        window_days=window_days,
        historical_baseline=historical_baseline,
        timezone_name=timezone_name,
    )
    tz = _resolve_tz(timezone_name)
    today_local = now_utc.astimezone(tz).date()
    span_days = min(max(window_days, 1), 14)
    day_keys = [
        (today_local - timedelta(days=offset)).isoformat()
        for offset in range(span_days - 1, -1, -1)
    ]
    day_counts: dict[str, int] = {k: 0 for k in day_keys}

    aborted_ids: set[str] = set()
    occurred_by_id: dict[str, datetime] = {}
    for interaction in fact_backend.load_interactions():
        if interaction.status is InteractionStatus.ABORTED:
            aborted_ids.add(interaction.interaction_id)
            continue
        ts = interaction.started_at.astimezone(UTC)
        if ts <= now_utc:
            prev = occurred_by_id.get(interaction.interaction_id)
            if prev is None or ts < prev:
                occurred_by_id[interaction.interaction_id] = ts
    for evidence, interaction_id in fact_backend.load_evidence():
        if not interaction_id or interaction_id in aborted_ids:
            continue
        if evidence.source_type == _OPERATIONAL_SOURCE_TYPE or interaction_id.startswith(
            "operational-"
        ):
            continue
        ts = evidence.occurred_at.astimezone(UTC)
        if ts <= now_utc:
            prev = occurred_by_id.get(interaction_id)
            if prev is None or ts < prev:
                occurred_by_id[interaction_id] = ts

    for ts in occurred_by_id.values():
        dkey = ts.astimezone(tz).date().isoformat()
        if dkey in day_counts:
            day_counts[dkey] += 1

    tier_code, tier_label_zh = classify_activity_tier(snapshot.recent_activity_score)
    payload: dict[str, Any] = {
        "scope_id": snapshot.scope_id,
        "interaction_count": snapshot.interaction_count,
        "recent_activity_score": snapshot.recent_activity_score,
        "activity_tier": tier_code,
        "activity_label_zh": tier_label_zh,
        "daily_counts_7d": [{"date": d, "count": day_counts[d]} for d in day_keys],
        "dimensions": dict(snapshot.dimensions),
        "observed_at": snapshot.observed_at,
    }
    if historical_baseline and isinstance(historical_baseline.get("first_interaction_at"), str):
        first_at = historical_baseline["first_interaction_at"].strip()
        if first_at:
            payload["first_interaction_at"] = first_at
    return payload
