"""Canonical Semantic IR v1 — Body-owned online semantics (ADR-0034)."""

from mind_runtime.semantic_ir.consumer import BodySemanticIRConsumer
from mind_runtime.semantic_ir.contracts import (
    BodyIRApplicationResult,
    DurableSemanticUnit,
    ExtractedBodyResponse,
    GroundedSemanticIR,
    GroundedSemanticUnit,
    LongitudinalProposal,
    RelationalSignal,
    SemanticIR,
    SemanticUnit,
)
from mind_runtime.semantic_ir.parser import (
    BODY_IR_INSTRUCTION,
    MR_IR_CLOSE_TAG,
    MR_IR_OPEN_TAG,
    extract_body_ir,
    ground_semantic_ir,
    parse_semantic_ir,
)
from mind_runtime.semantic_ir.projector import (
    project_to_durable_units,
    project_to_impulses,
)

__all__ = [
    "BODY_IR_INSTRUCTION",
    "MR_IR_CLOSE_TAG",
    "MR_IR_OPEN_TAG",
    "BodyIRApplicationResult",
    "BodySemanticIRConsumer",
    "DurableSemanticUnit",
    "ExtractedBodyResponse",
    "GroundedSemanticIR",
    "GroundedSemanticUnit",
    "LongitudinalProposal",
    "RelationalSignal",
    "SemanticIR",
    "SemanticUnit",
    "extract_body_ir",
    "ground_semantic_ir",
    "parse_semantic_ir",
    "project_to_durable_units",
    "project_to_impulses",
]
