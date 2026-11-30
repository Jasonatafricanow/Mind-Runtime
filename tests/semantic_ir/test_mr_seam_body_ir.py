"""Behavioral tests for xiyue/mr_seam.py ADR-0034 Body <mr_ir> seam hooks and Hermes patch."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

import pytest
from xiyue import apply_mr_patch, mr_seam

from mind_runtime.host.xiyue_adapter import MrTurnHandle, XiyueMRAdapter
from mind_runtime.semantic_ir import BODY_IR_INSTRUCTION, BodySemanticIRConsumer


class _StubStageTarget:
    def stage_body_semantic_ir(
        self,
        *,
        interaction_id: str,
        impulses: object,
        longitudinal_proposals: object,
        evidence_id: str,
        now: datetime | None = None,
    ) -> tuple[tuple[tuple[str, float], ...], bool]:
        return (("agent.affect.anxiety", 0.11),), False


def test_body_semantic_ir_defaults_off_and_opt_in_skips_online_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # B2: Default MUST be False so unpatched legacy Hermes gateways never leak <mr_ir>.
    monkeypatch.delenv("MR_BODY_SEMANTIC_IR_ENABLED", raising=False)
    assert mr_seam.body_semantic_ir_enabled() is False
    assert mr_seam.render_bounded(None) is None

    # Explicit opt-in disables online side models and injects BODY_IR_INSTRUCTION.
    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "true")
    monkeypatch.delenv("MR_SEMANTIC_PROVIDER", raising=False)
    monkeypatch.delenv("GLM_API_KEY", raising=False)
    monkeypatch.delenv("APPRAISAL_API_KEY", raising=False)

    comp = mr_seam._load_production_composition()
    assert comp["semantic_provider"] is None
    assert comp["appraisal_producer"] is None
    assert comp["persona"] is not None
    assert mr_seam.render_bounded(None) == BODY_IR_INSTRUCTION


def test_process_body_response_strips_tag_and_stages_when_opted_in(
    monkeypatch: pytest.MonkeyPatch,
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

    # Default (off): pass-through untouched
    monkeypatch.delenv("MR_BODY_SEMANTIC_IR_ENABLED", raising=False)
    prose_off, res_off = mr_seam.process_body_response(None, None, raw)
    assert prose_off == raw
    assert res_off is None

    # Opted in: strips tag and delegates to adapter
    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "true")
    adapter = XiyueMRAdapter(
        _StubPort(),  # type: ignore[arg-type]
        runtime_id="xiyue",
        semantic_ir_consumer=BodySemanticIRConsumer(orchestrator=_StubStageTarget()),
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

    # Opted in but adapter is None: still strips <mr_ir> cleanly
    prose_no_adapter, res_none = mr_seam.process_body_response(None, None, raw)
    assert prose_no_adapter == "收到，先忙工作，晚饭改天再约。"
    assert res_none is None


def test_hermes_patch_template_passes_real_git_apply_check_and_upgrade(tmp_path: Path) -> None:
    """B1 regression: rendered template must pass real `git apply --check` (no corrupt patch)."""
    repo_root = Path(__file__).resolve().parents[2]
    rendered = apply_mr_patch._render_template(repo_root, tmp_path / "site-packages")

    # Verify in-lease ordering + commit_turn bool guard -> on_turn_commit / on_turn_abort.
    proc_idx = rendered.index("_mr_seam.process_body_response")
    commit_idx = rendered.index("if _active_adapter.commit_turn(_mr_handle):")
    on_commit_idx = rendered.index("_mr_seam.on_turn_commit")
    commit_failed_idx = rendered.index('reason="commit_failed"')
    assert proc_idx < commit_idx < on_commit_idx < commit_failed_idx

    # Reconstruct a minimal synthetic gateway/run.py matching every context line & hunk line number.
    hunk_re = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
    lines = rendered.splitlines(keepends=True)
    target_lines: list[str] = []
    i = 0
    while i < len(lines):
        m = hunk_re.match(lines[i])
        if not m:
            i += 1
            continue
        old_start = int(m.group(1))
        while len(target_lines) < old_start - 1:
            target_lines.append("# filler\n")
        i += 1
        while (
            i < len(lines)
            and not lines[i].startswith("@@ ")
            and not lines[i].startswith("diff ")
        ):
            line = lines[i]
            if line.startswith(" "):
                target_lines.append(line[1:])
            elif line.startswith("-"):
                target_lines.append(line[1:])
            i += 1

    work_dir = tmp_path / "hermes_fixture"
    gw_file = work_dir / "gateway" / "run.py"
    gw_file.parent.mkdir(parents=True)
    gw_file.write_text("".join(target_lines), encoding="utf-8", newline="")
    patch_file = work_dir / "rendered.patch"
    patch_file.write_text(rendered, encoding="utf-8", newline="")

    proc = subprocess.run(
        ["git", "apply", "--check", str(patch_file)],
        cwd=work_dir,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"git apply --check failed: {proc.stderr}"

    # Verify _rewrite_current upgrades BOTH plain and Core-patched gateways (both orders).
    from xiyue import apply_core_memory_patch

    base_gateway = (
        "def run():\n"
        "    if True:\n"
        "        if True:\n"
        "            if True:\n"
        "                if True:\n"
        "                    if True:\n"
        "                        _mr_handle, _mr_verdict = _mr_seam.begin_turn_clean(\n"
        "                            None)\n"
        "                        if final_response:\n"
        "                            _active_adapter.commit_turn(_mr_handle)\n"
    )
    # Order A: Core patch first, then MR upgrade
    core_then_mr = apply_mr_patch._rewrite_current(
        apply_core_memory_patch.render(base_gateway, repo_root),
        repo_root,
        tmp_path / "site-packages",
    )
    assert core_then_mr.count("_mr_seam.process_body_response(") == 1
    assert core_then_mr.count("_core_sync(") == 2
    assert core_then_mr.index("_mr_seam.process_body_response(") < core_then_mr.index("commit_turn")

    # Order B: MR upgrade first, then Core patch
    mr_then_core = apply_core_memory_patch.render(
        apply_mr_patch._rewrite_current(base_gateway, repo_root, tmp_path / "site-packages"),
        repo_root,
    )
    assert mr_then_core.count("_mr_seam.process_body_response(") == 1
    assert mr_then_core.count("_core_sync(") == 2
    assert mr_then_core.index("_mr_seam.process_body_response(") < mr_then_core.index("commit_turn")


def test_process_body_response_records_ow_telemetry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StubPort:
        pass

    recorded: list[dict[str, object]] = []

    class _FakeJournal:
        def record(self, **kwargs: object) -> None:
            recorded.append(kwargs)

    monkeypatch.setenv("MR_BODY_SEMANTIC_IR_ENABLED", "true")
    monkeypatch.setattr(mr_seam, "get_trace_journal", lambda *a, **kw: _FakeJournal())
    adapter = XiyueMRAdapter(
        _StubPort(),  # type: ignore[arg-type]
        runtime_id="xiyue",
        semantic_ir_consumer=BodySemanticIRConsumer(orchestrator=_StubStageTarget()),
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
    assert recorded[0]["status"] == "STAGED"
    payload = recorded[0]["payload"]
    assert isinstance(payload, dict)
    assert payload["mode"] == "body_semantic_ir"
    assert payload["staged"] is True
    assert payload["durable_unit_count"] == 1
