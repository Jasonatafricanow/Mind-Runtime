"""Behavioral tests for xiyue/mr_seam.py ADR-0034 Body <mr_ir> seam hooks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from xiyue import mr_seam

from mind_runtime.dynamics.kayla_v0 import kayla_v0_profile
from mind_runtime.host.xiyue_adapter import MrTurnHandle, XiyueMRAdapter
from mind_runtime.semantic_ir import BODY_IR_INSTRUCTION, BodySemanticIRConsumer
from mind_runtime.state.persistence import SqliteStateBackend


def test_load_production_composition_skips_online_models_when_body_ir_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "true")
    monkeypatch.delenv("MR_SEMANTIC_PROVIDER", raising=False)
    monkeypatch.delenv("GLM_API_KEY", raising=False)
    monkeypatch.delenv("APPRAISAL_API_KEY", raising=False)

    comp = mr_seam._load_production_composition()
    assert comp["semantic_provider"] is None
    assert comp["appraisal_producer"] is None
    assert comp["persona"] is not None


def test_render_bounded_appends_body_ir_instruction_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MR_BODY_SEMANTIC_IR_ENABLED", raising=False)
    assert mr_seam.render_bounded(None) is None

    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "true")
    rendered = mr_seam.render_bounded(None)
    assert rendered == BODY_IR_INSTRUCTION


def test_process_body_response_strips_tag_and_evolves_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _StubPort:
        pass

    raw = (
        "收到，先忙工作，晚饭改天再约。\n"
        "<mr_ir>"
        + json.dumps(
            {
                "schema_version": "semantic_ir_v1",
                "units": [
                    {
                        "quote": "明天晚上的晚饭我临时加班去不了了",
                        "kind": "commitment",
                        "status": "retracted",
                        "durable": True,
                        "summary": "用户因加班取消明晚晚饭",
                        "relational_signal": {
                            "polarity": "friction",
                            "intensity": "medium",
                            "facet": "reliability",
                        },
                    }
                ],
            },
            ensure_ascii=False,
        )
        + "</mr_ir>"
    )

    # Disabled: pass-through untouched
    monkeypatch.delenv("MR_BODY_SEMANTIC_IR_ENABLED", raising=False)
    prose_off, res_off = mr_seam.process_body_response(None, None, raw)
    assert prose_off == raw
    assert res_off is None

    # Enabled with real adapter + SQLite backend
    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "true")
    backend = SqliteStateBackend(tmp_path / "state.sqlite")
    try:
        adapter = XiyueMRAdapter(
            _StubPort(),  # type: ignore[arg-type]
            runtime_id="xiyue",
            semantic_ir_consumer=BodySemanticIRConsumer(
                persona=kayla_v0_profile(),
                state_backend=backend,
                runtime_id="xiyue",
            ),
        )
        handle = MrTurnHandle(
            interaction_id="seam-turn-1",
            turn_id="t-1",
            user_message="不好意思，明天晚上的晚饭我临时加班去不了了。",
            channel="weixin",
        )
        prose, result = mr_seam.process_body_response(adapter, handle, raw)
        assert prose == "收到，先忙工作，晚饭改天再约。"
        assert result is not None
        assert result.applied is True
        assert dict(result.affect_deltas)["agent.affect.anxiety"] > 0
        assert len(result.durable_units) == 1

        # Enabled but adapter is None: still strips <mr_ir> cleanly without leaking tags
        prose_no_adapter, res_none = mr_seam.process_body_response(None, None, raw)
        assert prose_no_adapter == "收到，先忙工作，晚饭改天再约。"
        assert res_none is None
    finally:
        backend.close()
