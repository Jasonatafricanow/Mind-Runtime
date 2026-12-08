"""Slow-state contracts: outer-layer shallow interaction quantification readout.

Slow-state numeric records are retained strictly as an outer-layer,
interaction-facing shallow quantification readout consumed one-way by
frontend, Habitat, and ``observation_window`` views.

They MUST NOT enter online ``DecisionContext`` compilation or Body prompts.
Any legacy SQLite rows remain readable for read-only observation and
diagnostic inspection only.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mind_runtime.contracts.state import RuntimeState

# SlowStateProjection is a frozen tuple of RuntimeState records representing
# outer-layer shallow interaction quantification readouts (one-way for
# frontend / Habitat / observation_window; forbidden from online
# DecisionContext expression items).
SlowStateProjection = tuple["RuntimeState", ...]
