"""Canonical Semantic IR v1 contracts (ADR-0034 Body-owned online semantics).

Body LLM is the single online semantic producer and emits a lightweight,
bounded `<mr_ir>...</mr_ir>` trailer alongside its normal response.
Mind Runtime remains the sole authority for quote grounding, numeric affect
projection, and canonical state persistence.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Kind = Literal["fact", "commitment", "interpersonal", "feedback", "question"]
Status = Literal["settled", "tentative", "retracted"]
Polarity = Literal["warm", "neutral", "friction", "rupture"]
Intensity = Literal["low", "medium", "high"]
Facet = Literal["trust", "closeness", "boundary", "reliability"] | None

VALID_KINDS: frozenset[str] = frozenset(
    {"fact", "commitment", "interpersonal", "feedback", "question"}
)
VALID_STATUSES: frozenset[str] = frozenset({"settled", "tentative", "retracted"})
VALID_POLARITIES: frozenset[str] = frozenset({"warm", "neutral", "friction", "rupture"})
VALID_INTENSITIES: frozenset[str] = frozenset({"low", "medium", "high"})
VALID_FACETS: frozenset[str | None] = frozenset(
    {"trust", "closeness", "boundary", "reliability", None}
)


@dataclass(frozen=True, slots=True)
class RelationalSignal:
    """Qualitative relational signal (never numeric; MR owns numeric mapping)."""

    polarity: Polarity
    intensity: Intensity
    facet: Facet = None


@dataclass(frozen=True, slots=True)
class SemanticUnit:
    """One atomic semantic change proposed by Body LLM from the user's turn."""

    quote: str
    kind: Kind
    status: Status
    summary: str
    durable: bool = False
    time_expr: str | None = None
    relational_signal: RelationalSignal | None = None


@dataclass(frozen=True, slots=True)
class GroundedSemanticUnit:
    """A SemanticUnit whose quote has been verified verbatim in the user's raw text."""

    unit: SemanticUnit
    evidence_id: str
    span_start: int
    span_end: int


@dataclass(frozen=True, slots=True)
class SemanticIR:
    """Unverified semantic proposal parsed from Body LLM's <mr_ir> trailer."""

    units: tuple[SemanticUnit, ...]
    schema_version: str = "semantic_ir_v1"


@dataclass(frozen=True, slots=True)
class GroundedSemanticIR:
    """Hard-grounded SemanticIR with unverified/hallucinated quotes dropped."""

    units: tuple[GroundedSemanticUnit, ...]
    dropped_ungrounded: int = 0
    schema_version: str = "semantic_ir_v1"


@dataclass(frozen=True, slots=True)
class ExtractedBodyResponse:
    """Result of stripping `<mr_ir>` from Body LLM output (prose always preserved)."""

    prose: str
    ir: SemanticIR | None
    ir_present: bool
    parse_error: str | None = None


@dataclass(frozen=True, slots=True)
class LongitudinalProposal:
    """Deterministic longitudinal accumulator proposal derived from relational signal."""

    dimension: str
    proposed_value: float
    evidence_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class DurableSemanticUnit:
    """Long-term memory unit ready for MR-Mem or other durable consumers."""

    summary: str
    quote: str
    kind: Kind
    action: Literal["admit", "retract"]
    time_expr: str | None
    evidence_id: str


@dataclass(frozen=True, slots=True)
class BodyIRApplicationResult:
    """Outcome of applying Body LLM's <mr_ir> trailer to MR state."""

    prose: str
    applied: bool
    affect_deltas: tuple[tuple[str, float], ...]
    longitudinal_proposals: tuple[LongitudinalProposal, ...]
    durable_units: tuple[DurableSemanticUnit, ...]
    dropped_ungrounded: int = 0
    parse_error: str | None = None
