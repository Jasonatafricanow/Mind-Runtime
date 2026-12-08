"""High-density tests for proactive affect consumer chains and host wake pipeline."""

from __future__ import annotations

import ast
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import mind_runtime.contracts as mc
import mind_runtime.dynamics.fast_functions as ff
import mind_runtime.expression as expr
import mind_runtime.intents.engine as ieng
import mind_runtime.intents.policy as ipol
import mind_runtime.memory.retrieval as mret
from mind_runtime.binding_registry import BindingRegistry
from mind_runtime.cognition.tick import CognitiveTicker, build_cognitive_ticker
from mind_runtime.expression.context import DecisionContextConfig
from mind_runtime.host import MindRuntimeHostAdapter
from mind_runtime.host.runtime_adapter import _GuardAdmission
from mind_runtime.intents.surface_validator import get_control_transitive_roots
from mind_runtime.persona_publication import PersonaConfigPublicationRepository
from mind_runtime.runtime_binding import RuntimeBinding, RuntimeEnvironment
from mind_runtime.shadow.runtime_loop import build_runtime_stack, run_cognitive_tick
from mind_runtime.surface.adapter import SurfaceProductionAdapter
from mind_runtime.surface.evaluator import D_PREFIX
from mind_runtime.surface.recipe import MANIFEST
from tests.support.fake_clock import FakeClock
from tests.surface.spec_support import sample_candidate, state

RT = "fixture-runtime"
BASE_TIME = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)
USER_SCOPE = mc.Scope(domain=mc.ScopeDomain.USER, user_id="fixture-user")
ALL_RES = ("proactive_message", "proactive_question", "proactive_share", "send_message")
HTS, IST = mc.HostTurnStatus, mc.IntentStatus


def _rule(
    rid: str, kind: str, *, base: float = 0.0, dim: str | None = None,
    surface: str | None = None, minimum: float = 0.4,
) -> ieng.IntentRule:
    return ieng.IntentRule(
        rid, kind, base, ((dim, 1.0),) if dim else (), None, 0.0, minimum, None, None,
        mc.ReconsiderationPolicy.ON_CONTEXT_CHANGE, ((surface, 0.5),) if surface else (),
    )


def _st(scope: mc.Scope, sid: str, dim: str, val: float, ver: int = 1) -> mc.RuntimeState:
    return mc.RuntimeState(
        sid, scope, dim, val, "active", BASE_TIME, None, None, BASE_TIME, ("seed",), (),
        BASE_TIME, RT, ver, mc.SyncFields(scope, RT, sid, ver, f"idem-{sid}"),
    )


def _pol(kind: str, action: str) -> ipol.IntentPolicyRule:
    return ipol.IntentPolicyRule(kind, action, True, False, None, None, None)


CONTACT_RULE = _rule("contact", "reach_out", base=0.2, surface="contact_seeking")
INQUIRY_RULE = _rule("inquiry", "proactive_inquiry", dim="agent.affect.curiosity")
SHARE_RULE = _rule("share", "spontaneous_share", dim="agent.affect.sharing_urge")
CONTACT_POL, INQUIRY_POL, SHARE_POL = (
    _pol("reach_out", "proactive_message"),
    _pol("proactive_inquiry", "proactive_question"),
    _pol("spontaneous_share", "proactive_share"),
)


def _build_stack(
    tmp_path: Path, *, affects: dict[str, float] | None = None,
    intent_rules: tuple[ieng.IntentRule, ...] = (CONTACT_RULE,),
    policy_rules: tuple[ipol.IntentPolicyRule, ...] = (CONTACT_POL,),
    cooldown: timedelta = timedelta(minutes=30),
) -> tuple[Any, FakeClock]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    prof = tmp_path / "p.json"
    prof.write_text(json.dumps(sample_candidate()["persona"]["content"]), encoding="utf-8")
    pub = PersonaConfigPublicationRepository(tmp_path / "pub")
    rev = pub.publish(prof)
    pid, reg = rev.persona_id, BindingRegistry(tmp_path / "reg")
    reg.initialize()
    reg.register(RuntimeBinding(pid, pid, RT, f"lab/{RT}", RuntimeEnvironment.LAB), "b")
    reg.pin_persona_revision("b", rev)
    cfg = DecisionContextConfig(
        (), (), (("format", "bullets"),), (), 2, 100, 200, 20, 5000, mode="SURFACE_V1"
    )
    clock = FakeClock(BASE_TIME)
    orch, _ = build_runtime_stack(
        clock=clock, facts_db=tmp_path / "f.db", state_db=tmp_path / "s.db", origin_runtime_id=RT,
        user_id="fixture-user", intent_rules=intent_rules, intent_db=tmp_path / "i.db",
        action_policy_config=ipol.ActionPolicyConfig(policy_rules, cooldown),
        policy_resources=ALL_RES, decision_context_config=cfg, persona_publication=pub,
        surface_binding_registry=reg, surface_binding_id="b", delivery_db=tmp_path / "d.db",
        surface_binding_environment=RuntimeEnvironment.LAB,
        expression_guard=expr.DeterministicExpressionGuardChain(
            expr.ExpressionGuardConfig(8, (), (), ())
        ),
    )
    seeded = {
        "longing": 0.9, "closeness_craving": 0.5, "anger": 0.2, "sharing_urge": 0.2,
        "curiosity": 0.2, "sadness": 0.2, "diligence_pressure": 0.4, "social_pull": 0.2,
        **(affects or {}),
    }
    a_scope = mc.Scope(domain=mc.ScopeDomain.AGENT, agent_id=pid, persona_id=pid)
    assert orch._state_backend is not None
    for k, v in seeded.items():
        orch._state_backend.save_state(_st(a_scope, f"s-{k}", f"agent.affect.{k}", v))
    return orch, clock


def _tick(orch: Any, clock: FakeClock, minutes: int = 5) -> Any:
    clock.advance(timedelta(minutes=minutes))
    return run_cognitive_tick(orch, scope=USER_SCOPE, now=clock.now())


def _eval_rule(rule: ieng.IntentRule, overrides: dict[str, float]) -> tuple[mc.Intent, ...]:
    cand = sample_candidate()
    for name, val in overrides.items():
        state(cand, name)["value"] = val
    a_scope = mc.Scope(
        domain=mc.ScopeDomain.AGENT, agent_id="fixture-persona", persona_id="persona-fixture-a"
    )
    sts = tuple(_st(a_scope, s["state_id"], s["dimension"], s["value"], s["version"])
                for s in cand["projected_dynamics"]["states"])
    pid = cand["projected_dynamics"]["source_projection_id"]
    proj = mc.ProjectedMindState(pid, a_scope, RT, sts, mc.SyncFields(a_scope, RT, pid, 1, "id-p"))
    sit = mc.Situation("sit-1", USER_SCOPE, RT, (), "none", BASE_TIME, None, None, (), ())
    iid = str(cand["interaction_or_tick_ref"]).removeprefix("interaction:").removeprefix("tick:")
    inp = mc.IntentEngineInput(
        iid, USER_SCOPE, RT, sit, proj, (), BASE_TIME,
        surface=SurfaceProductionAdapter().project(cand),
        persona_version=cand["persona"]["persona_version"],
        persona_content_digest=cand["persona"]["persona_content_digest"],
    )
    return ieng.DeterministicIntentEngine((rule,), RT).evaluate(inp).candidates


# ── 1. Generic Proactive Wake & Host Boundary Pipeline ──────────────────────


def test_action_policy_allow_deny_and_cooldown_gating(tmp_path: Path) -> None:
    """ActionPolicy ALLOW emits WakeSignal; DENY and active cooldown emit no WakeSignal."""
    orch, clock = _build_stack(tmp_path / "allow")
    r1 = _tick(orch, clock)
    assert r1.policy_allowed == 1 and isinstance(r1.wake_signal, mc.WakeSignal)
    assert r1.wake_signal.action_type == "proactive_message"
    assert r1.wake_signal.reason == "proactive_intent_allowed"
    assert r1.wake_signal.intent_version == 2 and r1.proactive_expression is None
    assert not hasattr(orch.proactive_context_preparer, "_agent")
    r2 = _tick(orch, clock, minutes=5)
    assert r2.policy_allowed == 0 and r2.wake_signal is None

    orch_d, clock_d = _build_stack(tmp_path / "deny", policy_rules=())
    rd = _tick(orch_d, clock_d)
    assert rd.policy_denied >= 1 and rd.policy_allowed == 0 and rd.wake_signal is None


def test_host_consume_wake_rejects_forged_and_anomalous_wakes(tmp_path: Path) -> None:
    """Host consume_wake fails closed on every missing-authority or forged-wake branch."""
    orch, clock = _build_stack(tmp_path / "base")
    wake = _tick(orch, clock).wake_signal
    assert wake is not None
    ad = MindRuntimeHostAdapter(orchestrator=orch, trace=orch.trace)
    other = mc.Scope(domain=mc.ScopeDomain.USER, user_id="other")
    for bad_wake, expected in (
        (replace(wake, runtime_id="foreign"), {"rejected:runtime_id_mismatch"}),
        (replace(wake, intent_id="missing"), {"rejected:unknown_intent_id"}),
        (replace(wake, intent_version=99), {"rejected:intent_version_mismatch"}),
        (replace(wake, action_type="bad"),
         {"rejected:action_type_mismatch", "rejected:unsupported_intent_action"}),
        (replace(wake, wake_id="x", scope=other), {"rejected:scope_mismatch"}),
    ):
        notif = ad.consume_wake(bad_wake)
        assert notif.eligible is False and notif.reason in expected
    lc, pol = orch.cognitive_tick_components["lifecycle"], orch.cognitive_tick_components["policy"]
    kind = lc.backend.history(wake.scope, wake.intent_id)[-1].kind
    orig_rule = pol._rules[kind]
    pol._rules[kind] = replace(orig_rule, proactive=False)
    assert ad.consume_wake(wake).reason == "rejected:intent_not_proactive"
    pol._rules.clear()
    assert ad.consume_wake(wake).reason == "rejected:unsupported_intent_action"
    pol._rules[kind] = orig_rule
    orch.cognitive_tick_components.pop("policy", None)
    orch.action_policy = None
    assert ad.consume_wake(wake).reason in {
        "rejected:policy_authority_unavailable", "rejected:unsupported_intent_action"
    }
    orch.cognitive_tick_components["policy"] = orch.action_policy = pol
    lc.transition(
        scope=wake.scope, intent_id=wake.intent_id, to_status=IST.COMPLETED,
        reason_codes=("done",), occurred_at=clock.now(), idempotency_key="idem-done",
    )
    assert ad.consume_wake(wake).reason == "rejected:intent_not_allowed"
    orch.cognitive_tick_components.pop("lifecycle", None)
    orch.intent_lifecycle = None
    assert ad.consume_wake(wake).reason == "rejected:intent_authority_unavailable"


def test_proactive_turn_full_lifecycle_and_causal_trace_order(tmp_path: Path) -> None:
    """begin -> guard(ACCEPT, still ALLOWED) -> commit(COMPLETED), trace order, and replay."""
    orch, clock = _build_stack(tmp_path)
    wake = _tick(orch, clock).wake_signal
    assert wake is not None
    ad = MindRuntimeHostAdapter(orchestrator=orch, trace=orch.trace)
    lc = orch.cognitive_tick_components["lifecycle"]
    notif = ad.consume_wake(wake)
    assert notif.eligible is True and notif.reason == "proactive_intent_allowed"
    assert notif.intent_id == wake.intent_id and notif.action_type == wake.action_type
    assert all(k not in notif.as_dict() for k in ("longing", "dynamics", "persona", "surface"))
    assert ad.consume_wake(wake).reason == "already_consumed"
    turn = ad.begin_proactive_turn(wake)
    assert turn.status == HTS.PROCESSING and turn.outcome == mc.HostStatus.OK
    assert isinstance(turn.bounded_context, mc.HostDecisionContext)
    assert turn.bounded_context.provider_envelope_text
    assert not any(
        getattr(e, "source_type", None) == "user_message" for e in orch.fact_ingest.evidence.all()
    )
    # Guard ACCEPT alone MUST NOT commit delivery or transition intent out of ALLOWED
    g_res = ad.guard_proactive_prose(wake.wake_id, "今天天气真好，想和你聊聊")
    assert g_res.status == HTS.PROCESSING and g_res.disposition is mc.ExpressionDisposition.ACCEPT
    assert lc.backend.history(wake.scope, wake.intent_id)[-1].status is IST.ALLOWED
    # Explicit commit transitions to COMPLETED, clears contexts, and makes replays idempotent
    cm = ad.commit_proactive_turn(wake.wake_id)
    assert cm.status == HTS.COMMITTED and cm.outcome == mc.HostStatus.OK
    assert lc.backend.history(wake.scope, wake.intent_id)[-1].status is IST.COMPLETED
    assert all(wake.wake_id not in s for s in (
        ad._pending_wake_contexts, ad._pending_exec_contexts, ad._guard_admissions
    ))
    assert all(r.status == HTS.ALREADY_PROCESSED for r in (
        ad.commit_proactive_turn(wake.wake_id), ad.begin_proactive_turn(wake),
        ad.abort_proactive_turn(wake.wake_id),
    ))
    stages = [r.stage for r in orch.trace.trace(wake.interaction_id)]
    idxs = [stages.index(s) for s in (
        "policy_allow", "wake_created", "host_wake_admitted", "proactive_body_entry",
        "proactive_expression_context", "expression_guard", "proactive_turn_committed",
    )]
    assert idxs[0] < idxs[1] < idxs[2] < idxs[3] <= idxs[4] < idxs[5] < idxs[6]


def test_proactive_turn_fail_closed_guard_commit_and_abort_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unguarded commit, guard reject/rewrite, restart loss, conflicting replay, and abort edges."""
    def _fresh(name: str) -> tuple[Any, FakeClock, mc.WakeSignal, MindRuntimeHostAdapter, Any]:
        o, c = _build_stack(tmp_path / name)
        w = _tick(o, c).wake_signal
        assert w is not None
        return o, c, w, MindRuntimeHostAdapter(orchestrator=o, trace=o.trace), (
            o.cognitive_tick_components["lifecycle"]
        )

    orch, _, wake, ad, lc = _fresh("guard")
    with pytest.raises(ValueError, match="wake must be a WakeSignal"):
        ad.consume_wake(None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="wake_id must be a non-empty string"):
        ad.guard_proactive_prose("", "prose")
    assert "unknown_wake_id" in ad.commit_proactive_turn("missing").reason_codes
    assert "unknown_wake_id" in ad.abort_proactive_turn("missing").reason_codes
    assert "missing_authoritative_wake_context" in (
        ad.begin_proactive_turn(replace(wake, wake_id="no-ctx")).reason_codes
    )
    assert ad.begin_proactive_turn(wake).status == HTS.PROCESSING
    assert ad.begin_proactive_turn(replace(wake, action_type="x")).status == HTS.FAILED
    no_g = ad.commit_proactive_turn(wake.wake_id)
    assert no_g.status == HTS.FAILED and "rejected:not_delivery_eligible" in no_g.reason_codes
    assert lc.backend.history(wake.scope, wake.intent_id)[-1].status is IST.ALLOWED
    orig_g, mock_g = orch.expression_guard, MagicMock()
    mock_g.guard.return_value = mc.ExpressionGuardResult(
        "g-rw", USER_SCOPE, RT, "draft", mc.ExpressionDisposition.REWRITE, ("long",)
    )
    orch.expression_guard = mock_g
    rw = ad.guard_proactive_prose(wake.wake_id, "draft")
    assert rw.status == HTS.PROCESSING and rw.outcome == mc.HostStatus.DEGRADED
    orch.expression_guard = orig_g
    rej = ad.guard_proactive_prose(wake.wake_id, "   ")
    assert rej.status == HTS.ABORTED and rej.disposition is mc.ExpressionDisposition.REJECT
    assert lc.backend.history(wake.scope, wake.intent_id)[-1].status is IST.SUPERSEDED
    assert wake.wake_id not in ad._pending_exec_contexts
    assert ad.commit_proactive_turn(wake.wake_id).status == HTS.FAILED
    _, _, w2, ad2, lc2 = _fresh("abort_ok")
    ad2.begin_proactive_turn(w2)
    ab2 = ad2.abort_proactive_turn(w2.wake_id, reason="timeout")
    assert ab2.status == HTS.ABORTED and w2.wake_id not in ad2._pending_wake_contexts
    assert lc2.backend.history(w2.scope, w2.intent_id)[-1].status is IST.SUPERSEDED
    o3, c3, w3, ad3, lc3 = _fresh("abort_err")
    ad3.begin_proactive_turn(w3)
    monkeypatch.setattr(lc3, "transition", MagicMock(side_effect=RuntimeError("db_locked")))
    ab_f = ad3.abort_proactive_turn(w3.wake_id, reason="timeout")
    assert ab_f.status == HTS.FAILED and "abort_transition_failed" in ab_f.reason_codes
    assert w3.wake_id in ad3._pending_exec_contexts
    ad3._guard_admissions[w3.wake_id] = _GuardAdmission(
        disposition=mc.ExpressionDisposition.ACCEPT, guard_ref="g-1", accepted_at=c3.now()
    )
    cm_f = ad3.commit_proactive_turn(w3.wake_id)
    assert cm_f.status == HTS.FAILED and "commit_transition_failed" in cm_f.reason_codes[0]
    o3.cognitive_tick_components.pop("lifecycle", None)
    o3._intent_lifecycle = o3.intent_lifecycle = None
    assert "intent_authority_unavailable" in ad3.abort_proactive_turn(w3.wake_id).reason_codes
    ad3._pending_exec_contexts.pop(w3.wake_id, None)
    ab_no = ad3.abort_proactive_turn(w3.wake_id)
    assert ab_no.status == HTS.FAILED and ab_no.decision_context_ref is None
    o4, _, w4, ad4, _ = _fresh("restart")
    o4.cognitive_tick_components["ticker"]._pending_wake_contexts.clear()
    ad4._pending_wake_contexts.clear()
    assert "missing_authoritative_wake_context" in ad4.begin_proactive_turn(w4).reason_codes


def test_three_way_competition_emits_single_highest_strength_wake(tmp_path: Path) -> None:
    """Three competing proactive intents emit one WakeSignal for the winner; losers SUPERSEDED."""
    rules = tuple(
        replace(r, minimum_strength=0.3) for r in (CONTACT_RULE, SHARE_RULE, INQUIRY_RULE)
    )
    for tag, affects, act, winner in (
        ("c", {"curiosity": 0.95, "sharing_urge": 0.5, "longing": 0.5},
         "proactive_question", "proactive_inquiry"),
        ("s", {"curiosity": 0.45, "sharing_urge": 0.95, "longing": 0.5},
         "proactive_share", "spontaneous_share"),
    ):
        orch, clock = _build_stack(
            tmp_path / tag, affects=affects, intent_rules=rules,
            policy_rules=(CONTACT_POL, SHARE_POL, INQUIRY_POL),
        )
        rep = _tick(orch, clock)
        assert rep.wake_signal is not None and rep.wake_signal.action_type == act
        lc = orch.cognitive_tick_components["lifecycle"]
        sts = {i.kind: i.status for i in lc.backend.current(USER_SCOPE)}
        assert sts[winner] == mc.IntentStatus.ALLOWED
        assert all(s == mc.IntentStatus.SUPERSEDED for k, s in sts.items() if k != winner)


def test_retrieval_ticker_and_longing_overlap_boundaries(tmp_path: Path) -> None:
    """Retrieval has no intent/policy/wake power; ticker never calls LLM/delivery; overlap fails."""
    cand = mret.RetrievedMemoryCandidate(memory_id="m-1", provider="fake", score=0.99)
    svc = mret.MemoryRetrievalService(
        store=MagicMock(get=MagicMock(return_value=None)),
        provider=MagicMock(search=MagicMock(return_value=(cand,))),
    )
    hits = svc.search(mret.MemoryRetrievalQuery(USER_SCOPE, "q", 1))
    assert not any(isinstance(r, mc.Intent) for r in hits)
    assert all(not hasattr(svc, a) for a in ("create_intent", "evaluate", "decide", "emit_wake"))
    assert not hasattr(cand, "decision") and not hasattr(cand, "action_type")
    with pytest.raises(TypeError, match="unexpected keyword argument 'expression'"):
        build_cognitive_ticker(
            orchestrator=None, persona=None, intent_engine=None,  # type: ignore[arg-type]
            action_policy=None, policy_resources=None,  # type: ignore[arg-type]
            intent_lifecycle=None, runtime_id="rt", expression=object(),  # type: ignore[arg-type,call-arg]
        )
    orch, clock = _build_stack(
        tmp_path, affects={"curiosity": 0.9, "longing": 0.2},
        intent_rules=(INQUIRY_RULE,), policy_rules=(INQUIRY_POL,),
    )
    ticker: CognitiveTicker = orch.cognitive_tick_components["ticker"]
    assert not hasattr(ticker, "retrieval_service") and not hasattr(ticker, "_retrieval_service")
    wake = _tick(orch, clock).wake_signal
    assert wake is not None
    pending = ticker.get_pending_wake_context(wake.wake_id)
    assert pending is not None and pending["situation"].historical_context is None
    tick_src = (Path(__file__).resolve().parents[2] / "src/mind_runtime/cognition/tick.py")
    bad_calls = {"prepare", "realize_after_wake", "express", "_prepare_expression"}
    assert all(
        (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", ""))
        not in bad_calls
        for n in ast.walk(ast.parse(tick_src.read_text(encoding="utf-8")))
        if isinstance(n, ast.Call)
    )
    assert D_PREFIX + "longing" in MANIFEST["contact_seeking"]["dynamics"]
    assert D_PREFIX + "longing" in get_control_transitive_roots("contact_seeking")
    with pytest.raises(ValueError, match="ROOT_OVERLAP"):
        ieng.IntentRule(
            "bad", "reach_out", 0.1, (("agent.affect.longing", 0.5),), None, 0.0, 0.1, None, None,
            mc.ReconsiderationPolicy.NEVER, (("contact_seeking", 0.5),),
        )


# ── 2. Parametrized Coverage of the 3 Proactive Fast-State Chains ───────────

PROACTIVE_CHAINS: tuple[tuple[Any, ...], ...] = (
    ("longing", ff.FastFunctionKind.PROACTIVE_CONTACT, CONTACT_RULE, CONTACT_POL,
     ff.validate_longing_anti_spam_invariant, "proactive_message",
     ("curiosity", "sharing_urge", "sadness")),
    ("curiosity", ff.FastFunctionKind.INQUIRY_EXPLORATION, INQUIRY_RULE, INQUIRY_POL,
     ff.validate_curiosity_anti_spam_invariant, "proactive_question",
     ("longing", "sharing_urge", "sadness", "anger")),
    ("sharing_urge", ff.FastFunctionKind.PROACTIVE_SHARE, SHARE_RULE, SHARE_POL,
     ff.validate_sharing_urge_anti_spam_invariant, "proactive_share",
     ("longing", "curiosity", "sadness", "anger")),
)


@pytest.mark.parametrize(
    ("dim", "fn_kind", "rule", "pol_rule", "anti_spam_fn", "action_type", "orthogonal"),
    PROACTIVE_CHAINS, ids=["longing", "curiosity", "sharing_urge"],
)
def test_proactive_chain_monotonicity_gating_isolation_and_envelope(
    tmp_path: Path, dim: str, fn_kind: ff.FastFunctionKind, rule: ieng.IntentRule,
    pol_rule: ipol.IntentPolicyRule, anti_spam_fn: Callable[..., bool],
    action_type: str, orthogonal: tuple[str, ...],
) -> None:
    """Each chain: registry, monotonicity, gating, cross-talk, cooldown, and zero-leak envelope."""
    spec = ff.FAST_FUNCTION_V1_REGISTRY.require(f"agent.affect.{dim}")
    assert spec.function_kind == fn_kind and spec.status == ff.FastStateStatus.ACTIVE
    assert spec.external_action_capable is True
    low_rule = replace(rule, minimum_strength=0.05)
    s_vals = [_eval_rule(low_rule, {dim: v})[0].strength for v in (0.1, 0.5, 0.9)]
    assert s_vals[0] < s_vals[1] < s_vals[2]
    strict = replace(rule, minimum_strength=0.60 if dim != "longing" else 0.50)
    assert _eval_rule(strict, {dim: 0.05}) == ()
    hi = _eval_rule(strict, {dim: 0.95})
    assert len(hi) == 1 and hi[0].kind == rule.kind
    base_s = _eval_rule(low_rule, {dim: 0.70})[0].strength
    for other in orthogonal:
        assert _eval_rule(low_rule, {dim: 0.70, other: 0.95})[0].strength == pytest.approx(
            base_s, abs=1e-6
        )
    kw = {dim: 1.0, "base_cooldown_seconds": 1800.0}
    assert anti_spam_fn(**kw, effective_cooldown_seconds=1800.0) is True
    with pytest.raises(ValueError, match="anti-spam violation"):
        anti_spam_fn(**kw, effective_cooldown_seconds=300.0)
    affects = {"longing": 0.2, "curiosity": 0.2, "sharing_urge": 0.2, dim: 1.0}
    orch, clock = _build_stack(tmp_path, affects=affects, intent_rules=(rule,),
                               policy_rules=(pol_rule,))
    r1 = _tick(orch, clock)
    assert r1.wake_signal is not None and r1.wake_signal.action_type == action_type
    r2 = _tick(orch, clock, minutes=5)
    assert r2.wake_signal is None and r2.policy_allowed == 0
    ad = MindRuntimeHostAdapter(orchestrator=orch, trace=orch.trace)
    turn = ad.begin_proactive_turn(r1.wake_signal)
    assert turn.bounded_context is not None and turn.bounded_context.provider_envelope_text
    env = turn.bounded_context.provider_envelope_text
    assert action_type in env and dim not in env.lower() and f"agent.affect.{dim}" not in env
    iso = expr.DeterministicContextRenderer.verify_provider_information_isolation
    assert iso(env) is True
    with pytest.raises(AssertionError, match=dim):
        iso(f"Dynamics: agent.affect.{dim} = 0.95")
