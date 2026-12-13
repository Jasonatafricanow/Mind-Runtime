"""Deterministic dual-consumer projectors over GroundedSemanticIR.

Parse Once, Project Twice:
1. MR Affect/State Consumer -> `mind_runtime.dynamics.engine.Impulse` + `LongitudinalProposal`
2. Durable Memory Consumer  -> `DurableSemanticUnit` (ready for MR-Mem Step-2)
"""

from __future__ import annotations

from mind_runtime.dynamics.engine import Impulse
from mind_runtime.semantic_ir.contracts import (
    DurableSemanticUnit,
    GroundedSemanticIR,
    LongitudinalProposal,
    RelationalSignal,
)

# Deterministic ordinal -> numeric magnitude table (owned by MR, never by LLM).
_INTENSITY_SCALE: dict[str, float] = {
    "low": 0.12,
    "medium": 0.25,
    "high": 0.42,
}

# Deterministic (polarity, facet) -> affect dimension weights (includes SURFACE_V1 roots).
_PROJECTION_TABLE: dict[tuple[str, str | None], dict[str, float]] = {
    ("warm", "closeness"): {
        "agent.affect.longing": -0.60,
        "agent.affect.excitement": 0.75,
        "agent.affect.anxiety": -0.35,
        "agent.affect.closeness_craving": 0.80,
        "agent.affect.social_pull": 0.70,
        "agent.affect.anger": -0.50,
    },
    ("warm", "trust"): {
        "agent.affect.anxiety": -0.60,
        "agent.affect.excitement": 0.45,
        "agent.affect.social_pull": 0.65,
        "agent.affect.anger": -0.45,
    },
    ("warm", "reliability"): {
        "agent.affect.excitement": 0.80,
        "agent.affect.anxiety": -0.40,
        "agent.affect.social_pull": 0.60,
        "agent.affect.anger": -0.40,
    },
    ("warm", None): {
        "agent.affect.excitement": 0.55,
        "agent.affect.longing": -0.30,
        "agent.affect.closeness_craving": 0.55,
        "agent.affect.social_pull": 0.50,
    },
    ("friction", "reliability"): {
        "agent.affect.anxiety": 0.90,
        "agent.affect.irritation": 0.40,
        "agent.affect.anger": 0.95,
        "agent.affect.sadness": 0.75,
        "agent.affect.social_pull": -0.55,
    },
    ("friction", "boundary"): {
        "agent.affect.irritation": 0.85,
        "agent.affect.anxiety": 0.35,
        "agent.affect.anger": 1.05,
        "agent.affect.social_pull": -0.60,
    },
    ("friction", "closeness"): {
        "agent.affect.longing": 0.70,
        "agent.affect.anxiety": 0.50,
        "agent.affect.sadness": 0.90,
        "agent.affect.anger": 0.55,
    },
    ("friction", "trust"): {
        "agent.affect.anxiety": 0.85,
        "agent.affect.irritation": 0.50,
        "agent.affect.anger": 0.95,
        "agent.affect.sadness": 0.80,
        "agent.affect.social_pull": -0.60,
    },
    ("friction", None): {
        "agent.affect.irritation": 0.60,
        "agent.affect.anxiety": 0.40,
        "agent.affect.anger": 0.85,
        "agent.affect.sadness": 0.55,
    },
    ("rupture", "boundary"): {
        "agent.affect.irritation": 1.10,
        "agent.affect.anxiety": 0.75,
        "agent.affect.anger": 1.30,
        "agent.affect.sadness": 0.85,
        "agent.affect.social_pull": -0.80,
    },
    ("rupture", "trust"): {
        "agent.affect.anxiety": 1.15,
        "agent.affect.irritation": 0.80,
        "agent.affect.anger": 1.25,
        "agent.affect.sadness": 1.05,
        "agent.affect.social_pull": -0.85,
    },
    ("rupture", None): {
        "agent.affect.irritation": 1.00,
        "agent.affect.anxiety": 0.70,
        "agent.affect.anger": 1.20,
        "agent.affect.sadness": 0.90,
        "agent.affect.social_pull": -0.75,
    },
}

_STATUS_DAMPING: dict[str, float] = {
    "settled": 1.0,
    "retracted": 1.0,
    "tentative": 0.25,
}


def _project_signal(
    sig: RelationalSignal,
    *,
    status: str,
    evidence_id: str,
    unit_idx: int,
) -> tuple[list[Impulse], LongitudinalProposal | None]:
    scale = _INTENSITY_SCALE[sig.intensity] * _STATUS_DAMPING[status]
    weights = _PROJECTION_TABLE.get((sig.polarity, sig.facet)) or _PROJECTION_TABLE.get(
        (sig.polarity, None), {}
    )
    facet_tag = sig.facet or "general"
    source_ref = f"semantic_ir:{evidence_id}:u{unit_idx}:{sig.polarity}/{facet_tag}"
    impulses = [
        Impulse(
            dimension=dim,
            amount=round(scale * weight, 4),
            source_ref=source_ref,
        )
        for dim, weight in weights.items()
    ]

    # ADR-0017 / ADR-0018 are superseded: numeric slow relationship scores
    # (e.g. `agent.longitudinal.relationship_security`) must NOT be emitted or
    # persisted into canonical state. Long-term relational history is carried
    # by evidence-backed `durable_units`, not scalar slow scores.
    return impulses, None


_MAX_PER_TURN_DIMENSION_IMPULSE = 0.6


def project_to_impulses(
    grounded_ir: GroundedSemanticIR,
) -> tuple[tuple[Impulse, ...], tuple[LongitudinalProposal, ...]]:
    """Project grounded units into deterministic, bounded DynamicsEngine Impulses."""
    raw_impulses: list[Impulse] = []
    all_long: list[LongitudinalProposal] = []
    for idx, gu in enumerate(grounded_ir.units):
        sig = gu.unit.relational_signal
        if sig is not None:
            imps, lp = _project_signal(
                sig,
                status=gu.unit.status,
                evidence_id=gu.evidence_id,
                unit_idx=idx,
            )
            raw_impulses.extend(imps)
            if lp is not None:
                all_long.append(lp)

        if gu.unit.kind == "question" and gu.unit.status != "retracted":
            raw_impulses.append(
                Impulse(
                    dimension="agent.affect.curiosity",
                    amount=0.28,
                    source_ref=f"semantic_ir:{gu.evidence_id}:u{idx}:kind/question",
                )
            )
        if gu.unit.kind == "commitment" and gu.unit.status == "settled":
            raw_impulses.append(
                Impulse(
                    dimension="agent.affect.diligence_pressure",
                    amount=0.20,
                    source_ref=f"semantic_ir:{gu.evidence_id}:u{idx}:kind/commitment",
                )
            )
        if (
            gu.unit.kind in ("fact", "interpersonal")
            and sig is not None
            and sig.polarity == "warm"
        ):
            share_amount = round(
                0.24
                * (_INTENSITY_SCALE[sig.intensity] / 0.25)
                * _STATUS_DAMPING[gu.unit.status],
                4,
            )
            raw_impulses.append(
                Impulse(
                    dimension="agent.affect.sharing_urge",
                    amount=share_amount,
                    source_ref=f"semantic_ir:{gu.evidence_id}:u{idx}:kind/{gu.unit.kind}_warm",
                )
            )

    # Cap cumulative per-turn impulse per dimension to prevent multi-unit runaway.
    by_dim: dict[str, list[Impulse]] = {}
    for imp in raw_impulses:
        by_dim.setdefault(imp.dimension, []).append(imp)

    bounded_impulses: list[Impulse] = []
    for dim, group in by_dim.items():
        total = sum(item.amount for item in group)
        capped = max(
            -_MAX_PER_TURN_DIMENSION_IMPULSE,
            min(_MAX_PER_TURN_DIMENSION_IMPULSE, round(total, 4)),
        )
        if abs(capped) > 1e-6:
            bounded_impulses.append(
                Impulse(
                    dimension=dim,
                    amount=capped,
                    source_ref=group[0].source_ref,
                )
            )
    return tuple(bounded_impulses), tuple(all_long)


def project_to_durable_units(
    grounded_ir: GroundedSemanticIR,
) -> tuple[DurableSemanticUnit, ...]:
    """Filter non-tentative `durable=True` units for MR-Mem / durable memory."""
    out: list[DurableSemanticUnit] = []
    for gu in grounded_ir.units:
        unit = gu.unit
        if not unit.durable or unit.status == "tentative":
            continue
        out.append(
            DurableSemanticUnit(
                summary=unit.summary,
                quote=unit.quote,
                kind=unit.kind,
                action="retract" if unit.status == "retracted" else "admit",
                time_expr=unit.time_expr,
                evidence_id=gu.evidence_id,
            )
        )
    return tuple(out)
