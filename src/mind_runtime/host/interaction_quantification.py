"""Pure read-only calculator for OuterInteractionQuantification.

Architectural boundary (ADR-0034 / slow-state supersession):
- Strictly read-only projection over the factual plane (``FactBackend``).
- Never writes to ``cognition_state.sqlite`` or any cognitive store.
- Never feeds back into ``DecisionContext``, ``Situation``, or Body prompts.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

from mind_runtime.contracts import InteractionStatus, OuterInteractionQuantification
from mind_runtime.facts.persistence import FactBackend

_ACTIVITY_DECAY_HOURS = 72.0
_ACTIVITY_SATURATION_SCALE = 5.0
_OPERATIONAL_SOURCE_TYPE = "settled_action_projection"


def _require_aware_utc(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def compute_outer_interaction_quantification(
    fact_backend: FactBackend,
    *,
    scope_id: str,
    now: datetime,
    window_days: int = 7,
) -> OuterInteractionQuantification:
    """Compute a read-only ``OuterInteractionQuantification`` snapshot.

    Reads recorded interactions with ``occurred_at <= now`` (deduplicated by
    ``interaction_id`` and sorted chronologically) from ``fact_backend``,
    combining explicit ``interactions`` rows with admitted non-operational
    evidence rows so live turn pipelines are reflected accurately.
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
    total_count = len(ordered_timestamps)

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
            1.0 - math.exp(-weighted_sum / _ACTIVITY_SATURATION_SCALE), 4
        )

    dimensions = (
        ("window_days", float(window_days)),
        ("total_interactions", float(total_count)),
        ("interactions_24h", float(count_24h)),
        (
            "hours_since_last",
            round(hours_since_last, 2) if hours_since_last is not None else -1.0,
        ),
    )

    return OuterInteractionQuantification(
        scope_id=scope_id,
        interaction_count=interaction_count,
        recent_activity_score=recent_activity_score,
        dimensions=dimensions,
        observed_at=now_utc.isoformat(),
    )
