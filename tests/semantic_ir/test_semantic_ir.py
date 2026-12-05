"""Behavioral tests for Canonical Semantic IR v1 (ADR-0034 Body-owned online semantics)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from mind_runtime.dynamics.kayla_v0 import kayla_v0_profile
from mind_runtime.host.xiyue_adapter import MrTurnHandle, XiyueMRAdapter
from mind_runtime.semantic_ir import (
    BodySemanticIRConsumer,
    extract_body_ir,
    ground_semantic_ir,
    parse_semantic_ir,
    project_to_durable_units,
    project_to_impulses,
)
from mind_runtime.state.persistence import SqliteStateBackend


def _wrap(prose: str, payload: dict[str, object]) -> str:
    return f"{prose}\n<mr_ir>{json.dumps(payload, ensure_ascii=False)}</mr_ir>"


def test_extract_body_ir_preserves_prose_and_parses_valid_trailer() -> None:
    raw = _wrap(
        "收到，先忙工作，晚饭改天再约。",
        {
            "schema_version": "semantic_ir_v1",
            "units": [
                {
                    "quote": "明天晚上的晚饭去不了了",
                    "kind": "commitment",
                    "status": "retracted",
                    "durable": True,
                    "summary": "用户取消明晚晚饭约定",
                    "time_expr": "明天晚上",
                    "relational_signal": {
                        "polarity": "friction",
                        "intensity": "medium",
                        "facet": "reliability",
                    },
                }
            ],
        },
    )
    res = extract_body_ir(raw)
    assert res.prose == "收到，先忙工作，晚饭改天再约。"
    assert res.ir_present is True
    assert res.parse_error is None
    assert res.ir is not None and len(res.ir.units) == 1
    assert res.ir.units[0].durable is True


def test_extract_body_ir_fails_soft_on_missing_malformed_or_unclosed_tag() -> None:
    plain = extract_body_ir("早安，今天有什么安排？")
    assert plain.prose == "早安，今天有什么安排？"
    assert plain.ir is None and plain.ir_present is False

    bad_json = extract_body_ir("正常回复正文。\n<mr_ir>{not valid json</mr_ir>")
    assert bad_json.prose == "正常回复正文。"
    assert bad_json.ir is None and bad_json.parse_error is not None

    dup_key = extract_body_ir('正常回复。\n<mr_ir>{"units":[],"units":[]}</mr_ir>')
    assert dup_key.prose == "正常回复。"
    assert dup_key.ir is None and dup_key.parse_error is not None

    unclosed = extract_body_ir("正常流式正文。\n<mr_ir>{\"units\":[")
    assert unclosed.prose == "正常流式正文。"
    assert unclosed.ir is None and unclosed.parse_error == "unclosed_mr_ir_tag"


def test_grounding_drops_hallucinated_and_body_self_quotes() -> None:
    ir = parse_semantic_ir(
        {
            "schema_version": "semantic_ir_v1",
            "units": [
                {
                    "quote": "下周三调去上海组了",
                    "kind": "fact",
                    "status": "settled",
                    "durable": True,
                    "summary": "用户下周三调岗至上海组",
                },
                {
                    "quote": "这听起来真不错",  # Body's own prose, not in user message!
                    "kind": "interpersonal",
                    "status": "settled",
                    "durable": False,
                    "summary": "伪造自引用",
                    "relational_signal": {
                        "polarity": "rupture",
                        "intensity": "high",
                        "facet": "trust",
                    },
                },
            ],
        }
    )
    grounded = ground_semantic_ir(
        ir,
        raw_user_text="对了，我下周三调去上海组了。",
        evidence_id="ev-1",
    )
    assert len(grounded.units) == 1
    assert grounded.dropped_ungrounded == 1
    assert grounded.units[0].unit.quote == "下周三调去上海组了"


def test_dual_projection_separates_affect_and_durable_memory() -> None:
    ir = parse_semantic_ir(
        {
            "schema_version": "semantic_ir_v1",
            "units": [
                {
                    "quote": "下周三调去上海组了",
                    "kind": "fact",
                    "status": "settled",
                    "durable": True,
                    "summary": "用户下周三调岗上海组",
                    "time_expr": "下周三",
                    "relational_signal": None,
                },
                {
                    "quote": "刚才那句话我其实挺开心的",
                    "kind": "interpersonal",
                    "status": "settled",
                    "durable": False,
                    "summary": "用户因对方刚才的话开心",
                    "relational_signal": {
                        "polarity": "warm",
                        "intensity": "medium",
                        "facet": "closeness",
                    },
                },
                {
                    "quote": "下个月也许去京都",
                    "kind": "commitment",
                    "status": "tentative",
                    "durable": True,  # tentative must still be filtered out of durable memory
                    "summary": "可能去京都",
                },
            ],
        }
    )
    grounded = ground_semantic_ir(
        ir,
        raw_user_text="下周三调去上海组了；刚才那句话我其实挺开心的；下个月也许去京都。",
        evidence_id="ev-multi",
    )
    impulses, long_props = project_to_impulses(grounded)
    durable = project_to_durable_units(grounded)

    assert any(imp.dimension == "agent.affect.excitement" and imp.amount > 0 for imp in impulses)
    assert any(imp.dimension == "agent.affect.longing" and imp.amount < 0 for imp in impulses)
    # ADR-0017 / ADR-0018 superseded: no scalar slow relationship score emitted.
    assert long_props == ()
    assert len(durable) == 1
    assert durable[0].summary == "用户下周三调岗上海组"
    assert durable[0].action == "admit"


def test_body_semantic_ir_consumer_stages_in_lease_and_persists_on_commit(
    tmp_path: Path,
) -> None:
    from mind_runtime.contracts import StateDomain, StateValueType
    from mind_runtime.homeostasis.policy import (
        FixedSalienceThresholdConfig,
        SalienceThresholdPolicy,
    )
    from mind_runtime.host.runtime_adapter import MindRuntimeHostAdapter
    from mind_runtime.shadow.runtime_loop import build_runtime_stack
    from mind_runtime.state.definitions import StateDefinition, StateDefinitionRegistry

    class _Clock:
        def now(self) -> datetime:
            return datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

    defs = StateDefinitionRegistry()
    defs.register(
        StateDefinition(
            key="agent.longitudinal.relationship_security",
            domain=StateDomain.AGENT,
            value_type=StateValueType.SCALAR,
            dynamics_policy="accumulator",
            default_validity_policy=None,
            bounds=(0.0, 1.0),
        )
    )

    db_path = tmp_path / "cognition_state.sqlite"
    orchestrator, _ = build_runtime_stack(
        clock=_Clock(),
        facts_db=tmp_path / "facts.sqlite",
        state_db=db_path,
        origin_runtime_id="xiyue",
        user_id="u-1",
        persona=kayla_v0_profile(),
        definitions=defs,
        homeostasis_gate=SalienceThresholdPolicy(
            config=FixedSalienceThresholdConfig(
                salience_floor_fast_apply=0.7,
                salience_floor_slow_accept=0.6,
                confidence_floor_slow=0.8,
            )
        ),
        slow_plasticity_window_size=1,
    )
    consumer = BodySemanticIRConsumer(orchestrator=orchestrator)
    adapter = XiyueMRAdapter(
        MindRuntimeHostAdapter(orchestrator=orchestrator),
        runtime_id="xiyue",
        user_id="u-1",
        persona_id="kayla_v0",
        semantic_ir_consumer=consumer,
        always_enabled=True,
    )
    handle = adapter.begin_turn(
        message="以后我开会的时候别连续发消息，看到会焦虑。",
        channel="weixin",
        session_id="s-1",
        message_id="m-1",
        occurred_at=_Clock().now(),
    )
    assert handle is not None

    raw_reply = _wrap(
        "抱歉，我记住开会时不连续发消息了。",
        {
            "schema_version": "semantic_ir_v1",
            "units": [
                {
                    "quote": "开会的时候别连续发消息",
                    "kind": "feedback",
                    "status": "settled",
                    "durable": True,
                    "summary": "用户要求开会期间不要连续发消息",
                    "relational_signal": {
                        "polarity": "friction",
                        "intensity": "medium",
                        "facet": "boundary",
                    },
                }
            ],
        },
    )

    result = adapter.apply_body_semantic_ir(handle, raw_reply, occurred_at=_Clock().now())
    assert result.prose == "抱歉，我记住开会时不连续发消息了。"
    assert result.applied is True
    deltas = dict(result.affect_deltas)
    assert deltas["agent.affect.irritation"] > 0
    assert deltas["agent.affect.anxiety"] > 0
    assert len(result.durable_units) == 1

    # Single-writer guarantee: commit_turn persists atomically inside the lease.
    assert adapter.commit_turn(handle) is True

    # Reopen SQLite from disk: single canonical affect version, NO superseded scalar slow score.
    reopened = SqliteStateBackend(db_path)
    try:
        rows = [row for row in reopened.load_states() if row.dimension == "agent.affect.irritation"]
        assert len(rows) == 1
        assert rows[0].version == 1
        assert f"ev-{handle.interaction_id}" in rows[0].evidence_refs
        slow_rows = [
            row
            for row in reopened.load_states()
            if row.dimension == "agent.longitudinal.relationship_security"
        ]
        assert slow_rows == []
    finally:
        reopened.close()


def test_xiyue_adapter_apply_body_semantic_ir_fail_soft_and_single_char_quote_rejected() -> None:
    class _RecordingStage:
        def __init__(self) -> None:
            self.calls = 0

        def stage_body_semantic_ir(
            self,
            *,
            interaction_id: str,
            impulses: object,
            longitudinal_proposals: object,
            evidence_id: str,
            now: datetime | None = None,
        ) -> tuple[tuple[tuple[str, float], ...], bool]:
            self.calls += 1
            return (("agent.affect.irritation", 0.12),), False

    class _StubPort:
        pass

    stage = _RecordingStage()
    adapter = XiyueMRAdapter(
        _StubPort(),  # type: ignore[arg-type]
        runtime_id="xiyue",
        semantic_ir_consumer=BodySemanticIRConsumer(orchestrator=stage),
    )
    handle = MrTurnHandle(
        interaction_id="i-1",
        turn_id="t-1",
        user_message="你别老管我行不行，真的很烦。",
        channel="weixin",
    )
    # 1-character quote must be dropped (prevents trivial self-authorization)
    weak_raw = _wrap(
        "好，我先退一步。",
        {
            "schema_version": "semantic_ir_v1",
            "units": [
                {
                    "quote": "烦",
                    "kind": "interpersonal",
                    "status": "settled",
                    "durable": False,
                    "summary": "单字引用",
                    "relational_signal": {
                        "polarity": "rupture",
                        "intensity": "high",
                        "facet": "boundary",
                    },
                }
            ],
        },
    )
    weak_out = adapter.apply_body_semantic_ir(handle, weak_raw)
    assert weak_out.applied is False
    assert weak_out.dropped_ungrounded == 1
    assert stage.calls == 0

    raw = _wrap(
        "好，我先退一步，不催你了。",
        {
            "schema_version": "semantic_ir_v1",
            "units": [
                {
                    "quote": "你别老管我行不行，真的很烦",
                    "kind": "interpersonal",
                    "status": "settled",
                    "durable": False,
                    "summary": "用户反感被干预",
                    "relational_signal": {
                        "polarity": "rupture",
                        "intensity": "high",
                        "facet": "boundary",
                    },
                }
            ],
        },
    )
    out = adapter.apply_body_semantic_ir(handle, raw)
    assert out.prose == "好，我先退一步，不催你了。"
    assert out.applied is True
    assert dict(out.affect_deltas)["agent.affect.irritation"] > 0
    assert stage.calls == 1

    # When handle is None (MR disabled), <mr_ir> is still cleanly stripped from prose.
    stripped = adapter.apply_body_semantic_ir(None, raw)
    assert stripped.prose == "好，我先退一步，不催你了。"
    assert stripped.applied is False
