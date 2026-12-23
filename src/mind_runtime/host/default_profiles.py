"""Default persona profiles, affect/intent/policy rule tables, and state definitions for Host."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path

from mind_runtime.contracts import (
    AffectiveDimensionProfile,
    BehavioralDisposition,
    StateDefinition,
    StateDomain,
    StateValueType,
)
from mind_runtime.contracts.intent import ReconsiderationPolicy
from mind_runtime.dynamics.kayla_v0 import kayla_v0_profile
from mind_runtime.dynamics.persona import PersonaProfile
from mind_runtime.expression.context import (
    AffectBand,
    AffectExpressionRule,
    DecisionContextConfig,
)
from mind_runtime.expression.guards import (
    DeterministicExpressionGuardChain,
    ExpressionGuardConfig,
)
from mind_runtime.intents.engine import IntentRule
from mind_runtime.intents.policy import ActionPolicyConfig, IntentPolicyRule
from mind_runtime.state.definitions import StateDefinitionRegistry
from mind_runtime.surface.recipe import ALL_DECLARED_DYNAMICS_ROOTS

_logger = logging.getLogger("mind_runtime.host.http_server")
_AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DISABLE_TOKENS = frozenset({"off", "none", "false", "0", "disabled", "no"})


def _env_optional_positive_int(name: str, default: int | None) -> int | None:
    raw = os.environ.get(name)
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if not cleaned or cleaned in _DISABLE_TOKENS:
        return None
    try:
        parsed = int(cleaned)
    except ValueError:
        _logger.warning("Ignoring invalid %s=%r; keeping default %r", name, raw, default)
        return default
    if parsed < 1:
        _logger.warning("Ignoring non-positive %s=%r; keeping default %r", name, raw, default)
        return default
    return parsed


def _env_nonneg_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        _logger.warning("Ignoring invalid %s=%r; keeping default %d", name, raw, default)
        return default
    return parsed if parsed >= 0 else default


def _env_quiet_hours(name: str, default: tuple[int, int] | None) -> tuple[int, int] | None:
    raw = os.environ.get(name)
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if not cleaned or cleaned in _DISABLE_TOKENS:
        return None
    parts = re.split(r"[,:\-\s]+", cleaned)
    if len(parts) == 2:
        try:
            start_h, end_h = int(parts[0]), int(parts[1])
            if 0 <= start_h <= 23 and 0 <= end_h <= 23 and start_h != end_h:
                return (start_h, end_h)
        except ValueError:
            pass
    _logger.warning("Ignoring invalid %s=%r; keeping default %r", name, raw, default)
    return default


def _proactive_active_window() -> timedelta:
    return timedelta(minutes=_env_nonneg_int("MR_PROACTIVE_ACTIVE_WINDOW_MINUTES", 15))


def _proactive_stale_allowed_ttl() -> timedelta:
    minutes = _env_optional_positive_int("MR_PROACTIVE_STALE_ALLOWED_MINUTES", 10)
    return timedelta(minutes=minutes if minutes is not None else 10)


def validate_agent_id(agent_id: str) -> str:
    """Validate and normalize an agent identifier (safe for filesystem paths)."""
    cleaned = agent_id.strip().lower()
    if not _AGENT_ID_RE.match(cleaned):
        raise ValueError(
            f"invalid agent_id {agent_id!r}: must match ^[a-z0-9][a-z0-9_-]{{0,63}}$"
        )
    return cleaned


def xiyue_v0_profile() -> PersonaProfile:
    """Distinct baseline persona trait profile for Xiyue (separate from Kayla).

    ``recovery_rate`` is in s^-1 (consumed by ContinuousReturnToBaselinePolicy
    as ``exp(-recovery_rate * elapsed_seconds)``), calibrated for realistic
    3h–24h half-lives suited to normal multi-hour gaps between chat sessions.
    """
    return PersonaProfile(
        persona_id="xiyue_v0",
        dimensions=(
            AffectiveDimensionProfile(
                dimension="agent.affect.longing",
                initial_value=0.32,
                baseline=0.62,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.85,
                recovery_rate=0.000008,  # ~24h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.closeness_craving",
                initial_value=0.30,
                baseline=0.45,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.75,
                recovery_rate=0.000012,  # ~16h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.curiosity",
                initial_value=0.22,
                baseline=0.22,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.85,
                recovery_rate=0.000024,  # ~8h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.sharing_urge",
                initial_value=0.20,
                baseline=0.20,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.80,
                recovery_rate=0.000024,  # ~8h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.sadness",
                initial_value=0.12,
                baseline=0.12,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.75,
                recovery_rate=0.000016,  # ~12h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.anger",
                initial_value=0.10,
                baseline=0.10,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.55,
                recovery_rate=0.000032,  # ~6h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.diligence_pressure",
                initial_value=0.25,
                baseline=0.25,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.65,
                recovery_rate=0.000019,  # ~10h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.irritation",
                initial_value=0.15,
                baseline=0.15,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.52,
                recovery_rate=0.000064,  # ~3h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.anxiety",
                initial_value=0.22,
                baseline=0.22,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.68,
                recovery_rate=0.000024,  # ~8h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
            AffectiveDimensionProfile(
                dimension="agent.affect.excitement",
                initial_value=0.34,
                baseline=0.34,
                floor=0.0,
                ceiling=1.0,
                sensitivity=0.85,
                recovery_rate=0.000048,  # ~4h half-life
                growth_profile=(),
                coupling_profile=(),
            ),
        ),
    )


def assistant_default_profile() -> PersonaProfile:
    """Neutral built-in assistant persona profile for generic deployments."""
    base = kayla_v0_profile()
    return PersonaProfile(persona_id="assistant_default", dimensions=base.dimensions)


def _load_personas_from_dir(personas_dir: Path | str) -> dict[str, PersonaProfile]:
    """Load external persona profiles from JSON (or YAML if PyYAML installed) files."""
    root = Path(personas_dir)
    if not root.is_dir():
        return {}
    loaded: dict[str, PersonaProfile] = {}
    for entry in sorted(root.iterdir()):
        if not entry.is_file() or entry.suffix.lower() not in (".json", ".yaml", ".yml"):
            continue
        raw_text = entry.read_text(encoding="utf-8")
        if entry.suffix.lower() == ".json":
            data = json.loads(raw_text)
        else:
            try:
                import yaml  # type: ignore[import-untyped]

                data = yaml.safe_load(raw_text)
            except ImportError:
                _logger.warning("Skipping YAML persona %s: PyYAML not installed", entry.name)
                continue
        if not isinstance(data, dict):
            continue
        agent_key = validate_agent_id(str(data.get("agent_id") or entry.stem))
        persona_id = str(data.get("persona_id") or f"{agent_key}_v0").strip()
        raw_dims = data.get("dimensions")
        if isinstance(raw_dims, list) and raw_dims:
            dims = tuple(
                AffectiveDimensionProfile(
                    dimension=str(d["dimension"]),
                    initial_value=float(d["initial_value"]),
                    baseline=float(d["baseline"]),
                    floor=float(d.get("floor", 0.0)),
                    ceiling=float(d.get("ceiling", 1.0)),
                    sensitivity=float(d.get("sensitivity", 0.7)),
                    recovery_rate=float(d.get("recovery_rate", 0.1)),
                    growth_profile=(),
                    coupling_profile=(),
                )
                for d in raw_dims
            )
        else:
            dims = assistant_default_profile().dimensions
        raw_disp = data.get("behavioral_disposition")
        raw_ver = data.get("profile_version", data.get("version", 1))
        profile_version = int(raw_ver) if isinstance(raw_ver, int) and raw_ver >= 1 else 1
        if isinstance(raw_disp, Mapping):
            disp = BehavioralDisposition(
                attachment_approach=float(raw_disp["attachment_approach"]),
                confrontation_readiness=float(raw_disp["confrontation_readiness"]),
                expressive_restraint=float(raw_disp["expressive_restraint"]),
                expressive_warmth_bias=float(raw_disp["expressive_warmth_bias"]),
            )
            loaded[agent_key] = PersonaProfile(
                persona_id=persona_id,
                dimensions=dims,
                version=profile_version,
                behavioral_disposition=disp,
                schema_version=2,
            )
        else:
            loaded[agent_key] = PersonaProfile(
                persona_id=persona_id,
                dimensions=dims,
                version=profile_version,
            )
    return loaded


def _default_affect_rules() -> tuple[AffectExpressionRule, ...]:
    """Qualitative affect-to-expression bands (no internal numbers exposed)."""
    return (
        AffectExpressionRule(
            dimension="agent.affect.anxiety",
            output_key="affect_unease_tone",
            bands=(
                AffectBand(upper_bound=0.28, label="calm_and_grounded"),
                AffectBand(upper_bound=0.55, label="cautious_and_attentive"),
                AffectBand(upper_bound=1.0, label="guarded_and_reassurance_seeking"),
            ),
            priority=1,
        ),
        AffectExpressionRule(
            dimension="agent.affect.irritation",
            output_key="affect_boundary_tone",
            bands=(
                AffectBand(upper_bound=0.25, label="relaxed_and_patient"),
                AffectBand(upper_bound=0.50, label="measured_and_direct"),
                AffectBand(upper_bound=1.0, label="firm_and_concise"),
            ),
            priority=2,
        ),
        AffectExpressionRule(
            dimension="agent.affect.excitement",
            output_key="affect_energy_tone",
            bands=(
                AffectBand(upper_bound=0.35, label="steady_and_composed"),
                AffectBand(upper_bound=0.60, label="warm_and_engaged"),
                AffectBand(upper_bound=1.0, label="bright_and_enthusiastic"),
            ),
            priority=3,
        ),
        AffectExpressionRule(
            dimension="agent.affect.longing",
            output_key="affect_closeness_tone",
            bands=(
                AffectBand(upper_bound=0.35, label="natural_distance"),
                AffectBand(upper_bound=0.60, label="affectionate_and_present"),
                AffectBand(upper_bound=1.0, label="deeply_attuned"),
            ),
            priority=4,
        ),
        AffectExpressionRule(
            dimension="agent.affect.curiosity",
            output_key="affect_inquiry_tone",
            bands=(
                AffectBand(upper_bound=0.30, label="settled_and_unhurried"),
                AffectBand(upper_bound=0.55, label="inquisitive_and_open"),
                AffectBand(upper_bound=1.0, label="keenly_inquisitive"),
            ),
            priority=5,
        ),
        AffectExpressionRule(
            dimension="agent.affect.sharing_urge",
            output_key="affect_expression_tone",
            bands=(
                AffectBand(upper_bound=0.30, label="quiet_and_receptive"),
                AffectBand(upper_bound=0.55, label="open_and_conversational"),
                AffectBand(upper_bound=1.0, label="forthcoming_and_vivid"),
            ),
            priority=6,
        ),
        AffectExpressionRule(
            dimension="agent.affect.sadness",
            output_key="affect_heaviness_tone",
            bands=(
                AffectBand(upper_bound=0.25, label="light_and_steady"),
                AffectBand(upper_bound=0.55, label="reflective_and_soft"),
                AffectBand(upper_bound=1.0, label="subdued_and_tender"),
            ),
            priority=7,
        ),
    )


def _default_decision_context_config(
    *, allow_mr_mem_projection: bool = False
) -> DecisionContextConfig:
    if allow_mr_mem_projection:
        max_history_items = int(os.environ.get("MR_MEM_MAX_HISTORY_ITEMS", "8"))
        max_item_chars = int(os.environ.get("MR_MEM_MAX_ITEM_CHARS", "24000"))
        max_items = 24
        max_render_chars = int(os.environ.get("MR_MEM_MAX_RENDER_CHARS", "36000"))
    else:
        max_history_items = 4
        max_item_chars = 240
        max_items = 16
        max_render_chars = 2048
    return DecisionContextConfig(
        allowed_situation_facts=(
            "time.daypart",
            "conversation_mode",
            "recent_interaction_recency",
            "schedule_norm_relevance",
        ),
        affect_rules=_default_affect_rules(),
        persona_style_constraints=(("language", "zh-CN"), ("channel", "chat")),
        allowed_history_kinds=(
            ("memory.mr_mem_projection",) if allow_mr_mem_projection else ()
        ),
        max_history_items=max_history_items,
        max_prior_expression_chars=240,
        max_item_chars=max_item_chars,
        max_items=max_items,
        max_render_chars=max_render_chars,
        mode="SURFACE_V1",
    )


def _default_intent_rules() -> tuple[IntentRule, ...]:
    return (
        IntentRule(
            rule_id="g14",
            kind="respond",
            base_strength=0.7,
            dimension_weights=(),
            event_kind=None,
            event_bonus=0.0,
            minimum_strength=0.5,
            due_at_attribute=None,
            expires_after=None,
            reconsideration_policy=ReconsiderationPolicy.ON_CONTEXT_CHANGE,
        ),
        IntentRule(
            rule_id="scheduled-follow-up",
            kind="scheduled_follow_up",
            base_strength=0.2,
            dimension_weights=(),
            event_kind="follow_up_due",
            event_bonus=0.4,
            minimum_strength=0.5,
            due_at_attribute="due_at",
            expires_after=timedelta(hours=4),
            reconsideration_policy=ReconsiderationPolicy.ON_DUE,
        ),
        IntentRule(
            rule_id="proactive-contact",
            kind="reach_out",
            base_strength=0.10,
            dimension_weights=(),
            event_kind=None,
            event_bonus=0.0,
            minimum_strength=0.52,
            due_at_attribute=None,
            expires_after=None,
            reconsideration_policy=ReconsiderationPolicy.ON_CONTEXT_CHANGE,
            surface_control_weights=(("contact_seeking", 1.0),),
        ),
        IntentRule(
            rule_id="proactive-inquiry",
            kind="proactive_inquiry",
            base_strength=0.05,
            dimension_weights=(("agent.affect.curiosity", 1.0),),
            event_kind=None,
            event_bonus=0.0,
            minimum_strength=0.45,
            due_at_attribute=None,
            expires_after=None,
            reconsideration_policy=ReconsiderationPolicy.ON_CONTEXT_CHANGE,
            minimum_initiative=0.22,
        ),
        IntentRule(
            rule_id="proactive-share",
            kind="spontaneous_share",
            base_strength=0.05,
            dimension_weights=(("agent.affect.sharing_urge", 1.0),),
            event_kind=None,
            event_bonus=0.0,
            minimum_strength=0.40,
            due_at_attribute=None,
            expires_after=None,
            reconsideration_policy=ReconsiderationPolicy.ON_CONTEXT_CHANGE,
            minimum_initiative=0.22,
        ),
    )


def _default_action_policy_config() -> ActionPolicyConfig:
    return ActionPolicyConfig(
        rules=(
            IntentPolicyRule(
                intent_kind="respond",
                action_type="text_message",
                proactive=False,
                interrupts_active_conversation=False,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
            IntentPolicyRule(
                intent_kind="scheduled_follow_up",
                action_type="text_message",
                proactive=False,
                interrupts_active_conversation=False,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
            IntentPolicyRule(
                intent_kind="reach_out",
                action_type="proactive_message",
                proactive=True,
                interrupts_active_conversation=True,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
            IntentPolicyRule(
                intent_kind="proactive_inquiry",
                action_type="proactive_question",
                proactive=True,
                interrupts_active_conversation=True,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
            IntentPolicyRule(
                intent_kind="spontaneous_share",
                action_type="proactive_share",
                proactive=True,
                interrupts_active_conversation=True,
                media_counter_fact=None,
                media_limit=None,
                required_resource=None,
            ),
        ),
        proactive_cooldown=timedelta(
            minutes=_env_nonneg_int("MR_PROACTIVE_COOLDOWN_MINUTES", 180)
        ),
        quiet_hours_local=_env_quiet_hours("MR_PROACTIVE_QUIET_HOURS", (23, 8)),
        timezone_name=os.environ.get("MR_USER_TZ", "Asia/Shanghai"),
        max_unanswered_proactive=_env_optional_positive_int(
            "MR_PROACTIVE_MAX_UNANSWERED", 1
        ),
        max_proactive_per_day=_env_optional_positive_int(
            "MR_PROACTIVE_MAX_PER_DAY", 2
        ),
    )


def _default_expression_guard() -> DeterministicExpressionGuardChain:
    return DeterministicExpressionGuardChain(
        config=ExpressionGuardConfig(
            prefix_length=8,
            transport_markers=("【助手】",),
            banned_openings=(
                "刚忙完",
                "刚闲下来",
                "刚闲了",
                "忙完了没",
                "在干嘛",
                "好久不见",
                "最近怎么样",
                "打扰一下",
            ),
            temporal_rules=(),
        )
    )


def _default_state_definitions() -> StateDefinitionRegistry:
    reg = StateDefinitionRegistry()
    all_keys = dict.fromkeys(
        (
            "agent.affect.longing",
            "agent.affect.irritation",
            "agent.affect.anxiety",
            "agent.affect.excitement",
            *ALL_DECLARED_DYNAMICS_ROOTS,
        )
    )
    for key in all_keys:
        reg.register(
            StateDefinition(
                key=key,
                domain=StateDomain.AGENT,
                value_type=StateValueType.SCALAR,
                dynamics_policy="decay",
                default_validity_policy=None,
                bounds=(0.0, 1.0),
            )
        )
    return reg
