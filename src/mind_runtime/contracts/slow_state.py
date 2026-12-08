"""Slow-state contracts: outer-layer shallow interaction quantification.

Slow state is retained architecturally as a read-only **Outer Interaction
Quantification** surface for external interactive consumers (frontend panels,
Habitat, and ``observation_window``).

Boundary invariants:
- One-way outward readout only: never written back into underlying cognitive
  authority and never injected into ``DecisionContext`` or Body prompts.
- ``OuterInteractionQuantification`` provides a lightweight, immutable
  snapshot contract for shallow interaction metrics (such as interaction
  frequency and recent activity) without reintroducing numeric C10 drift into
  the cognitive kernel.
- ``SlowStateProjection`` is retained for read-only inspection compatibility
  with existing ``observation_window`` projections.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mind_runtime.contracts.state import RuntimeState

# SlowStateProjection is a frozen tuple of RuntimeState records used for
# read-only observation_window inspection compatibility. An empty tuple is
# valid whenever no legacy slow records are present.
SlowStateProjection = tuple["RuntimeState", ...]


@dataclass(frozen=True)
class OuterInteractionQuantification:
    """Read-only outer-layer shallow interaction quantification snapshot.

    Intended strictly for outward display / UI / Habitat consumption.
    Must never be fed back into ``DecisionContext`` or underlying cognition.
    """

    scope_id: str
    interaction_count: int = 0
    recent_activity_score: float = 0.0
    dimensions: tuple[tuple[str, float], ...] = ()
    observed_at: str | None = None
