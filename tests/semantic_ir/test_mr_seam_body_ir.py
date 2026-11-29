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


def test_load_production_composition_skips_online_models_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MR_BODY_SEMANTIC_IR_ENABLED", raising=False)
    monkeypatch.delenv("MR_SEMANTIC_PROVIDER", raising=False)
    monkeypatch.delenv("GLM_API_KEY", raising=False)
    monkeypatch.delenv("APPRAISAL_API_KEY", raising=False)

    comp = mr_seam._load_production_composition()
    assert comp["semantic_provider"] is None
    assert comp["appraisal_producer"] is None
    assert comp["persona"] is not None


def test_render_bounded_appends_body_ir_instruction_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "false")
    assert mr_seam.render_bounded(None) is None

    monkeypatch.delenv("MR_BODY_SEMANTIC_IR_ENABLED", raising=False)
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

    # Explicitly disabled: pass-through untouched
    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "false")
    prose_off, res_off = mr_seam.process_body_response(None, None, raw)
    assert prose_off == raw
    assert res_off is None

    # Default (enabled) with real adapter + SQLite backend
    monkeypatch.delenv("MR_BODY_SEMANTIC_IR_ENABLED", raising=False)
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


def test_hermes_patch_template_wires_process_body_response_after_commit() -> None:
    template = Path(__file__).resolve().parents[2] / (
        "xiyue/patches/hermes-0.19.0-mr-current.patch.template"
    )
    text = template.read_text(encoding="utf-8")
    commit_idx = text.index("_active_adapter.commit_turn(_mr_handle)")
    proc_idx = text.index("_mr_seam.process_body_response")
    on_commit_idx = text.index("_mr_seam.on_turn_commit")
    assert commit_idx < proc_idx < on_commit_idx
    assert "@@ -20963,6 +21031,34 @@" in text
    assert "@@ -22817,6 +22913,10 @@" in text


def test_process_body_response_records_ow_telemetry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class _StubPort:
        pass

    recorded: list[dict[str, object]] = []

    class _FakeJournal:
        def record(self, **kwargs: object) -> None:
            recorded.append(kwargs)

    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "true")
    monkeypatch.setattr(mr_seam, "get_trace_journal", lambda *a, **kw: _FakeJournal())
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
            interaction_id="seam-ow-1",
            turn_id="t-ow-1",
            user_message="算了，反正你每次也记不住我说过的事。",
            channel="weixin",
        )
        raw = (
            "对不起，是我没记牢。\n"
            "<mr_ir>"
            + json.dumps(
                {
                    "schema_version": "semantic_ir_v1",
                    "units": [
                        {
                            "quote": "反正你每次也记不住我说过的事",
                            "kind": "feedback",
                            "status": "settled",
                            "durable": True,
                            "summary": "用户对对方反复遗忘感到失望",
                            "relational_signal": {
                                "polarity": "friction",
                                "intensity": "high",
                                "facet": "trust",
                            },
                        }
                    ],
                },
                ensure_ascii=False,
            )
            + "</mr_ir>"
        )
        prose, result = mr_seam.process_body_response(adapter, handle, raw)
        assert prose == "对不起，是我没记牢。"
        assert result is not None and result.applied is True
        assert len(recorded) == 1
        assert recorded[0]["stage"] == "SEMANTIC_EXECUTION"
        assert recorded[0]["status"] == "APPLIED"
        payload = recorded[0]["payload"]
        assert isinstance(payload, dict)
        assert payload["mode"] == "body_semantic_ir"
        assert payload["durable_unit_count"] == 1
    finally:
        backend.close()
