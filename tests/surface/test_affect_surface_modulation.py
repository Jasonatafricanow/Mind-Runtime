"""High-density tests for sadness and anger Surface modulation and authority boundaries."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import mind_runtime.contracts as mc
import mind_runtime.dynamics.fast_functions as ff
import mind_runtime.expression.context as ectx
import mind_runtime.intents.policy as ipol
import mind_runtime.intents.surface_validator as sval
from mind_runtime.cognition.tick import CognitiveTicker
from mind_runtime.expression import expression_map as emap
from mind_runtime.expression.renderer import DeterministicContextRenderer
from mind_runtime.intents.engine import DeterministicIntentEngine, IntentRule
from mind_runtime.surface import SurfaceProductionAdapter
from tests.surface.spec_support import sample_candidate, state, trait

NOW = datetime(2026, 9, 25, 10, 0, tzinfo=UTC)
PERSONA = "persona-fixture-a"
MANIFEST = Path(__file__).resolve().parents[2] / "certification/d11s/inputs/runtime-config.json"


def _st(scope: mc.Scope, rt: str, sid: str, dim: str, val: float, ver: int = 1) -> mc.RuntimeState:
    return mc.RuntimeState(
        sid, scope, dim, val, "active", NOW, None, None, NOW, (), (), NOW, rt, ver,
        mc.SyncFields(scope, rt, sid, ver, f"idem-{sid}"),
    )


def _project(
    states: dict[str, float] | None = None, traits: dict[str, float] | None = None
) -> tuple[Any, Any]:
    cand = sample_candidate(PERSONA)
    for k, v in (states or {}).items():
        state(cand, k)["value"] = v
    for k, v in (traits or {}).items():
        trait(cand, k, v)
    res = SurfaceProductionAdapter().project(cand)
    assert res.status == "AVAILABLE" and res.controls is not None
    return cand, res


def _ctrl(
    name: str, st: dict[str, float] | None = None, tr: dict[str, float] | None = None
) -> float:
    return float(_project(st, tr)[1].controls["values"][name])


def _compile_and_render(
    st: dict[str, float] | None = None, tr: dict[str, float] | None = None
) -> tuple[ectx.DecisionContextCompilerInput, Any, dict[str, str], str]:
    cand, surface = _project(st, tr)
    rt, pid = cand["runtime_id"], cand["projected_dynamics"]["source_projection_id"]
    scope = mc.Scope(domain=mc.ScopeDomain.AGENT, agent_id="fixture-persona", persona_id=PERSONA)
    iid = str(cand["interaction_or_tick_ref"]).removeprefix("interaction:").removeprefix("tick:")
    rt_st = tuple(_st(scope, rt, s["state_id"], s["dimension"], s["value"], s["version"])
                  for s in cand["projected_dynamics"]["states"])
    proj = mc.ProjectedMindState(pid, scope, rt, rt_st, mc.SyncFields(scope, rt, pid, 1, "idem-p"))
    sit = mc.Situation(
        "sit-1", scope, rt, (("time.daypart", "afternoon"),), "ref-1", NOW, None, PERSONA, (), ()
    )
    intent = mc.Intent(
        "i-1", scope, rt, "respond", 0.75, None, None, None,
        mc.ReconsiderationPolicy.ON_CONTEXT_CHANGE, ("a-1",), (pid,), mc.IntentStatus.ALLOWED,
        mc.SyncFields(scope, rt, "i-1", 1, "idem-i1"),
    )
    perm = mc.ActionPermission("p-1", scope, rt, "send_message", True, ("ok",), ("direct",))
    pol = mc.ActionPolicyResult("pol-1", scope, rt, "i-1", mc.ActionDecision.ALLOW, perm, ("ok",))
    cfg = ectx.DecisionContextConfig(
        ("time.daypart",), (), (("format", "bullets"),), (), 5, 200, 100, 20, 2000,
        mode="SURFACE_V1",
    )
    inp = ectx.DecisionContextCompilerInput(
        iid, scope, rt, sit, rt_st[0], proj, "tr-1", intent, pol, PERSONA, None, 0, (), (),
        surface=surface, mode="SURFACE_V1", persona_version=cand["persona"]["persona_version"],
        persona_content_digest=cand["persona"]["persona_content_digest"],
    )
    ctx, _ = ectx.DecisionContextCompiler(cfg).compile(inp)
    rend = DeterministicContextRenderer(cfg)
    bundle, text = rend.render_surface_bundle(ctx), rend.render(ctx).text
    assert bundle is not None and rend.verify_provider_information_isolation(text) is True
    return inp, surface, bundle, text


def _manifest_rules() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    by_id = {
        c["component_id"]: c["payload"].get("rules", [])
        for c in json.loads(MANIFEST.read_text(encoding="utf-8"))["components"]
    }
    return by_id["intent_engine"], by_id["action_policy"]


# ── 1. Sadness Surface Modulation & Authority Boundary ──────────────────────


def test_sadness_lowers_initiative_and_warmth_bands_without_leaks() -> None:
    """Sadness lowers initiative (-0.25) & expressive_warmth (-0.20); initiative never leaks."""
    spec = ff.FAST_FUNCTION_V1_REGISTRY.require("agent.affect.sadness")
    assert spec.function_kind == ff.FastFunctionKind.INITIATIVE_SUPPRESSION
    assert spec.status == ff.FastStateStatus.ACTIVE and spec.external_action_capable is False
    assert "PRESSURE != SADNESS_GRANTS_ACTION_PERMISSION" in (
        ff.SADNESS_SUPPRESSES_INITIATIVE_PRESSURE_NOT_PERMISSION_INVARIANT
    )
    inits = [_ctrl("initiative", {"sharing_urge": 0.5, "curiosity": 0.5, "sadness": s})
             for s in (0.1, 0.2, 0.6, 0.9)]
    assert inits[0] > inits[1] > inits[2] > inits[3]
    assert inits[2] - inits[1] == pytest.approx(-0.10, abs=1e-6)
    warmths = [_ctrl("expressive_warmth", {"closeness_craving": 0.5, "anger": 0.2, "sadness": s},
                     {"expressive_warmth_bias": 0.6}) for s in (0.1, 0.2, 0.7, 0.95)]
    assert warmths[0] > warmths[1] > warmths[2] > warmths[3]
    assert warmths[2] - warmths[1] == pytest.approx(-0.10, abs=1e-6)
    assert emap.GUIDANCE_TO_CONTROL["warmth"] == "expressive_warmth"
    assert emap.CONTROL_TO_GUIDANCE["expressive_warmth"] == "warmth"
    cases = (
        ({"closeness_craving": 0.6, "anger": 0.1, "sadness": 0.1}, {"expressive_warmth_bias": 0.8}),
        ({"closeness_craving": 0.6, "anger": 0.1, "sadness": 0.8}, {"expressive_warmth_bias": 0.8}),
        ({"closeness_craving": 0.3, "anger": 0.2, "sadness": 0.8}, {"expressive_warmth_bias": 0.4}),
    )
    assert [emap.map_surface_to_qualitative_guidance(_project(st, tr)[1])["warmth"]
            for st, tr in cases] == ["high", "moderate", "low"]
    inp, _, bundle, text = _compile_and_render(
        {"sadness": 0.85, "closeness_craving": 0.45}, {"expressive_warmth_bias": 0.55}
    )
    assert "warmth:" in text and "warmth" in bundle
    assert "initiative" not in bundle and "initiative" not in text.lower()
    assert "initiative" not in emap.CANDIDATE_EXPRESSION_MAP_V2["consumed_controls"]
    assert "initiative" in sval.ELIGIBLE_INTENT_SURFACE_CONTROLS
    assert all(b not in text.lower() for b in ("sadness", "agent.affect.sadness", "0.85", "0.55"))
    assert inp.situation.evidence_refs == ()
    assert inp.situation.derived_facts == (("time.daypart", "afternoon"),)


def test_sadness_leaves_proactive_intents_unchanged_and_invents_no_actions() -> None:
    """Sadness does not suppress proactive intents or fabricate withdrawal/refusal actions."""
    rules = tuple(
        IntentRule(k, k, 0.1, ((f"agent.affect.{d}", 0.8),), None, 0.0, 0.5, None, None,
                   mc.ReconsiderationPolicy.ON_CONTEXT_CHANGE, ())
        for k, d in (("spontaneous_share", "sharing_urge"), ("proactive_inquiry", "curiosity"),
                     ("reach_out", "longing"))
    )
    engine = DeterministicIntentEngine(rules, "rt-1")
    scope = mc.Scope(domain=mc.ScopeDomain.AGENT, agent_id="p-1", persona_id="persona-a")
    sit = mc.Situation("sit-1", scope, "rt-1", (), "ref-1", NOW, None, "persona-a", (), ())

    def _run(sad: float) -> list[tuple[str, float]]:
        st = tuple(_st(scope, "rt-1", f"s-{d}", f"agent.affect.{d}", v) for d, v in (
            ("sharing_urge", 0.85), ("curiosity", 0.7), ("longing", 0.6), ("sadness", sad)
        ))
        proj = mc.ProjectedMindState(
            f"p-{sad}", scope, "rt-1", st, mc.SyncFields(scope, "rt-1", f"p-{sad}", 1, "idem")
        )
        inp = mc.IntentEngineInput(f"t-{sad}", scope, "rt-1", sit, proj, (), NOW, None)
        return [(c.kind, c.strength) for c in engine.evaluate(inp).candidates]

    assert _run(0.10) == _run(0.90) and _run(0.10)[0][0] == "spontaneous_share"
    assert _ctrl("contact_seeking", {"longing": 0.8, "sadness": 0.1}) == (
        _ctrl("contact_seeking", {"longing": 0.8, "sadness": 0.9})
    )
    assert not hasattr(ipol.DeterministicActionPolicy, "initiative")
    assert not hasattr(ipol.IntentPolicyRule, "initiative")
    assert not hasattr(CognitiveTicker, "_initiative_gate")
    intent_rules, action_rules = _manifest_rules()
    assert all("initiative" not in dict(r.get("surface_control_weights", [])) for r in intent_rules)
    assert {r.get("action_type", "") for r in action_rules}.isdisjoint(
        {"withdraw", "withdrawal", "ignore_user", "silence", "refusal"}
    )


# ── 2. Anger Surface Modulation & Authority Boundary ────────────────────────


def test_anger_confrontation_persona_modulation_dampening_and_directness() -> None:
    """Anger raises confrontation (+0.70 -> directness), dampens contact/warmth, zero leak."""
    spec = ff.FAST_FUNCTION_V1_REGISTRY.require("agent.affect.anger")
    assert spec.function_kind == ff.FastFunctionKind.BOUNDARY_CONFRONTATION
    assert spec.status == ff.FastStateStatus.ACTIVE and spec.external_action_capable is True
    assert "PRESSURE != ANGER_GRANTS_ACTION_PERMISSION" in (
        ff.ANGER_CONTROLS_BOUNDARY_PRESSURE_NOT_PERMISSION_INVARIANT
    )
    confs = [_ctrl("confrontation", {"anger": a}) for a in (0.1, 0.5, 0.9)]
    assert confs[0] < confs[1] < confs[2] and confs[1] - confs[0] == pytest.approx(0.28, abs=1e-6)
    ready = [_ctrl("confrontation", {"anger": 0.3}, {"confrontation_readiness": r})
             for r in (0.2, 0.5, 0.8)]
    assert ready[0] < ready[1] < ready[2] and ready[1] - ready[0] == pytest.approx(0.12, abs=1e-6)
    rest = [_ctrl("confrontation", {"anger": 0.6},
                  {"confrontation_readiness": 0.5, "expressive_restraint": r})
            for r in (0.1, 0.5, 0.9)]
    assert rest[0] > rest[1] > rest[2] and rest[0] - rest[1] == pytest.approx(0.12, abs=1e-6)
    base = {"longing": 0.6, "closeness_craving": 0.5, "sadness": 0.1}
    assert _ctrl("contact_seeking", {**base, "anger": 0.0}) - _ctrl(
        "contact_seeking", {**base, "anger": 0.8}
    ) == pytest.approx(0.16, abs=1e-6)
    assert _ctrl("expressive_warmth", {**base, "anger": 0.0}, {"expressive_warmth_bias": 0.5}) - (
        _ctrl("expressive_warmth", {**base, "anger": 0.8}, {"expressive_warmth_bias": 0.5})
    ) == pytest.approx(0.20, abs=1e-6)
    assert emap.GUIDANCE_TO_CONTROL["directness"] == "confrontation"
    assert emap.CONTROL_TO_GUIDANCE["confrontation"] == "directness"
    assert [emap.evaluate_control_band(v) for v in (0.15, 0.5, 0.85)] == ["low", "moderate", "high"]
    inp, surface, bundle, text = _compile_and_render(
        {"anger": 0.8}, {"confrontation_readiness": 0.6, "expressive_restraint": 0.1}
    )
    assert surface.controls["values"]["confrontation"] == pytest.approx(0.77, abs=1e-5)
    assert bundle["directness"] == "high" and "directness: high" in text
    assert all(b not in text for b in ("agent.affect.anger", "confrontation_readiness",
                                       "expressive_restraint", "0.77"))
    assert "anger" not in text.lower().replace("danger", "")
    assert inp.situation.evidence_refs == ()
    assert inp.situation.derived_facts == (("time.daypart", "afternoon"),)


def test_anger_pressure_is_not_permission_and_root_overlap_rejected() -> None:
    """High confrontation cannot grant ActionPermission, inject facts, or bypass overlap guard."""
    scope = mc.Scope(domain=mc.ScopeDomain.AGENT, agent_id="p-1", persona_id="persona-a")
    policy = ipol.DeterministicActionPolicy(
        ipol.ActionPolicyConfig(rules=(), proactive_cooldown=timedelta(seconds=1800)), "rt-1"
    )
    intent = mc.Intent(
        "intent-b1", scope, "rt-1", "assert_boundary", 0.99, None, None, None,
        mc.ReconsiderationPolicy.ON_CONTEXT_CHANGE, (), (), mc.IntentStatus.ALLOWED,
        mc.SyncFields(scope, "rt-1", "intent-b1", 1, "idem-1"),
    )
    sit = mc.Situation("sit-1", scope, "rt-1", (), "ref-1", NOW, None, "persona-a", (), ())
    res = policy.policy(mc.ActionPolicyInput(
        intent, sit, scope, NOW, mc.PolicyResources(("text_message",))
    ))
    assert res.decision == mc.ActionDecision.DENY
    assert res.permission is not None and res.permission.allowed is False
    assert not hasattr(emap, "ActionPermission")

    shared = sval.get_control_transitive_roots("confrontation") & (
        sval.get_control_transitive_roots("contact_seeking")
    )
    assert {"agent.affect.anger", "persona.behavioral_disposition.expressive_restraint"} <= shared
    with pytest.raises(ValueError, match="ROOT_OVERLAP"):
        sval.validate_intent_rule_surface_overlap({
            "kind": "assert_boundary", "direct_dynamics_weights": {},
            "surface_control_weights": {"contact_seeking": 0.5, "confrontation": 0.5},
            "event_bonus": 0.0,
        })
    intent_rules, action_rules = _manifest_rules()
    assert all(
        "confrontation" not in dict(r.get("surface_control_weights", []))
        and "boundary" not in (r.get("event_kind") or "").lower()
        for r in intent_rules
    )
    assert all(
        not any(w in r.get("action_type", "") for w in ("confrontation", "boundary"))
        for r in action_rules
    )
