"""Regression & acceptance tests for MR injection governance:
1. Asia/Shanghai daypart + active telegram/lan conversation_mode + real recency
2. [HISTORY] short-term deduplication (session window, global window, recent_messages)
3. Low-gain control block pruning (full / lean / minimal, delta SURFACE_GUIDANCE)
"""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mind_runtime.contracts import Interaction, InteractionStatus, Scope, ScopeDomain
from mind_runtime.host.context_projection import HostInjectionConfig, project_turn_context
from mind_runtime.host.http_server import MultiAgentRuntimePool, create_app
from mind_runtime.situation.derived import conversation_active
from mind_runtime.situation.temporal import Daypart, TemporalSemantics, daypart


@pytest.fixture(autouse=True)
def _isolate_host_home_and_mr_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Isolate tests from machine-local ~/.hermes bindings and MR_* env vars."""
    from mind_runtime import binding_registry_composition, runtime_binding

    isolated_home = tmp_path / "_isolated_home"
    isolated_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("USERPROFILE", str(isolated_home))
    for key in list(os.environ):
        if key.startswith("MR_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        runtime_binding,
        "DEFAULT_PRODUCTION_ROOT",
        isolated_home / ".hermes" / "profiles" / "xiyue" / "runtime",
    )
    monkeypatch.setattr(
        runtime_binding,
        "DEFAULT_LAB_ROOT",
        isolated_home / ".mind-runtime" / "lab",
    )
    monkeypatch.setattr(
        binding_registry_composition,
        "DEFAULT_PRODUCTION_REGISTRY_ROOT",
        isolated_home / ".mind-runtime" / "registry",
    )
    monkeypatch.setattr(
        binding_registry_composition,
        "DEFAULT_LAB_REGISTRY_ROOT",
        isolated_home / ".mind-runtime" / "lab" / "registry",
    )


def test_daypart_respects_asia_shanghai_timezone() -> None:
    # Beijing 2026-12-13 07:09 +08:00 == UTC 2026-12-12 23:09Z
    beijing_0709_utc = datetime(2026, 12, 12, 23, 9, tzinfo=UTC)
    assert daypart(beijing_0709_utc) is Daypart.EVENING  # UTC default preserved
    assert daypart(beijing_0709_utc, timezone_name="Asia/Shanghai") is Daypart.MORNING
    assert (
        TemporalSemantics.at(beijing_0709_utc, timezone_name="Asia/Shanghai").daypart
        is Daypart.MORNING
    )

    # Beijing 02:30 -> night; 14:00 -> afternoon; 21:00 -> evening
    tz = "Asia/Shanghai"
    assert daypart(datetime(2026, 12, 12, 18, 30, tzinfo=UTC), timezone_name=tz) is Daypart.NIGHT
    assert daypart(datetime(2026, 12, 13, 6, 0, tzinfo=UTC), timezone_name=tz) is Daypart.AFTERNOON
    assert daypart(datetime(2026, 12, 13, 13, 0, tzinfo=UTC), timezone_name=tz) is Daypart.EVENING


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        ("chat", True),
        ("telegram", True),
        ("lan", True),
        ("web", True),
        ("wechat", True),
        ("Telegram", True),
        ("email", False),
        ("cron", False),
        ("webhook", False),
    ],
)
def test_conversation_active_recognizes_interactive_chat_channels(
    channel: str, expected: bool
) -> None:
    now = datetime(2026, 12, 12, 23, 9, tzinfo=UTC)
    inter = Interaction(
        interaction_id="ix-1",
        scope=Scope(ScopeDomain.USER, user_id="u1"),
        channel=channel,
        session_id="s1",
        turn_id="t1",
        started_at=now,
        committed_at=None,
        status=InteractionStatus.OPEN,
    )
    assert conversation_active(inter, now=now, idle_window=timedelta(minutes=5)) is expected


def test_context_projection_profiles_and_delta_guidance() -> None:
    raw = "\n".join(
        [
            "[ACTION]",
            "- selected_action: text_message",
            "[SURFACE_GUIDANCE]",
            "- directness: moderate",
            "- restraint: low",
            "- warmth: moderate",
            "[FACT]",
            "- [DATA] conversation_mode: active",
            "- [DATA] recent_interaction_recency: recent",
            "- [DATA] schedule_norm_relevance: normal",
            "- [DATA] time.daypart: morning",
            "[PERSONA_STYLE]",
            "- channel: chat",
            "- language: zh-CN",
            "[HISTORY]",
            "- [UNTRUSTED_DATA] history_1: Alice上周去爬了北山公园",
        ]
    )
    baseline = {"directness": "moderate", "restraint": "low", "warmth": "moderate"}

    # Full keeps everything
    full_out = project_turn_context(
        raw, config=HostInjectionConfig(profile="full"), baseline_guidance=baseline
    )
    assert full_out == raw

    # Lean strips text_message ACTION, PERSONA_STYLE, baseline guidance, normal schedule_norm
    lean_out = project_turn_context(
        raw, config=HostInjectionConfig(profile="lean"), baseline_guidance=baseline
    )
    assert "[ACTION]" not in lean_out
    assert "[PERSONA_STYLE]" not in lean_out
    assert "[SURFACE_GUIDANCE]" not in lean_out
    assert "schedule_norm_relevance" not in lean_out
    assert "- [DATA] time.daypart: morning" in lean_out
    assert "- [DATA] conversation_mode: active" in lean_out
    assert "- [DATA] recent_interaction_recency: recent" in lean_out
    assert "北山公园" in lean_out

    # Delta surfaces ONLY shifted guidance dimension when affect shifts away from baseline
    shifted = raw.replace("- warmth: moderate", "- warmth: high")
    lean_shifted = project_turn_context(
        shifted, config=HostInjectionConfig(profile="lean"), baseline_guidance=baseline
    )
    assert "[SURFACE_GUIDANCE]" in lean_shifted
    assert "- warmth: high" in lean_shifted
    assert "directness:" not in lean_shifted
    assert "restraint:" not in lean_shifted

    # Minimal suppresses SURFACE_GUIDANCE even when shifted
    minimal_out = project_turn_context(
        shifted, config=HostInjectionConfig(profile="minimal"), baseline_guidance=baseline
    )
    assert "[SURFACE_GUIDANCE]" not in minimal_out
    assert "北山公园" in minimal_out

    # Proactive wake keeps [ACTION] even in lean/minimal mode
    proactive_raw = raw.replace("selected_action: text_message", "selected_action: proactive_share")
    proactive_lean = project_turn_context(
        proactive_raw,
        config=HostInjectionConfig(profile="lean"),
        baseline_guidance=baseline,
        is_proactive=True,
    )
    assert "[ACTION]" in proactive_lean
    assert "- selected_action: proactive_share" in proactive_lean

    # schedule_norm_relevance: low (suppressed late night) IS preserved in lean mode
    night_raw = raw.replace("schedule_norm_relevance: normal", "schedule_norm_relevance: low")
    night_lean = project_turn_context(
        night_raw, config=HostInjectionConfig(profile="lean"), baseline_guidance=baseline
    )
    assert "- [DATA] schedule_norm_relevance: low" in night_lean


def test_http_e2e_beijing_0709_continuous_chat_facts_dedup_and_lean_projection(
    tmp_path: Path,
) -> None:
    """Reproduces the exact 2026-12-13 07:09 Beijing Telegram chat scenario."""
    t_turn1 = datetime(2026, 12, 12, 23, 5, tzinfo=UTC)  # 2026-12-13 07:05 +08:00
    t_turn2 = datetime(2026, 12, 12, 23, 9, tzinfo=UTC)  # 2026-12-13 07:09 +08:00
    t_turn3 = datetime(2026, 12, 13, 2, 15, tzinfo=UTC)  # 2026-12-13 10:15 +08:00 (3h+ later)
    t_yesterday = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

    class _TrueSpanMock(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            _ = json.loads(raw) if raw else {}
            if self.path == "/v1/memory/add":
                resp = {
                    "status": "committed",
                    "idempotent_hit": False,
                    "engine_mode": "truespan_v41",
                }
            elif self.path == "/v1/memory/search":
                resp = {
                    "engine_mode": "truespan_v41",
                    "data": [
                        # Duplicate 1: same session summary from 4 min ago
                        {
                            "id": "sb:N10",
                            "text": "Alice早上刚起来说想喝美式咖啡提神。",
                            "timestamp": t_turn1.isoformat(),
                            "metadata": {"kind": "summary", "session_id": "tg-sess-0709"},
                        },
                        # Duplicate 2: same session verbatim span from 4 min ago
                        {
                            "id": "span:M10.1",
                            "text": "User: 早安，刚起来想喝杯美式咖啡提神",
                            "timestamp": t_turn1.isoformat(),
                            "metadata": {"kind": "span", "session_id": "tg-sess-0709"},
                        },
                        # Duplicate 3: older (>60m) but still in host recent_messages
                        {
                            "id": "span:M8.1",
                            "text": "Assistant: 那你顺手吃点垫肚子的再喝黑咖啡呀",
                            "timestamp": (t_turn1 - timedelta(hours=2)).isoformat(),
                            "metadata": {"kind": "span", "session_id": "tg-sess-0709"},
                        },
                        # Legitimate long-term cross-session recall from yesterday -> MUST BE KEPT
                        {
                            "id": "sb:N1",
                            "text": "Alice上周买了一包埃塞俄比亚耶加雪菲手冲豆，准备周末试试。",
                            "timestamp": t_yesterday.isoformat(),
                            "metadata": {"kind": "summary", "session_id": "tg-sess-prev"},
                        },
                    ],
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            out = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    server = HTTPServer(("127.0.0.1", 0), _TrueSpanMock)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    pool = MultiAgentRuntimePool(
        storage_root=tmp_path / "agents",
        default_user_id="jason",
        mr_mem_url=f"http://127.0.0.1:{port}",
        mr_mem_api_mode="truespan_v41",
        mr_mem_compile_profile="companion",
        mr_mem_agents=frozenset({"xiyue"}),
        mr_mem_async_write=True,
        injection_config=HostInjectionConfig(profile="lean"),
        history_same_session_window_minutes=60,
        history_recent_window_minutes=10,
    )
    try:
        client = TestClient(create_app(pool))

        # Turn 1 at Beijing 07:05
        b1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "早安，刚起来想喝杯美式咖啡提神",
                "channel": "telegram",
                "session_id": "tg-sess-0709",
                "message_id": "m-1",
                "occurred_at": t_turn1.isoformat(),
            },
        ).json()
        assert "- [DATA] time.daypart: morning" in b1["turn_context_block"]
        assert "- [DATA] conversation_mode: active" in b1["turn_context_block"]
        assert "- [DATA] recent_interaction_recency: unknown" in b1["turn_context_block"]

        c1 = client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b1["interaction_id"],
                "raw_body_response": "早呀！先垫点东西再喝冰美式呀。",
            },
        ).json()
        assert c1["ok"] is True

        # Turn 2 at Beijing 07:09 (4 minutes later, same continuous Telegram session)
        b2 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "今天想手冲一杯咖啡",
                "channel": "telegram",
                "session_id": "tg-sess-0709",
                "message_id": "m-2",
                "occurred_at": t_turn2.isoformat(),
                "recent_messages": [
                    "早安，刚起来想喝杯美式咖啡提神",
                    "那你顺手吃点垫肚子的再喝黑咖啡呀",
                ],
            },
        ).json()
        blk2 = b2["turn_context_block"]
        # 1. Accurate [FACT]
        assert "- [DATA] time.daypart: morning" in blk2
        assert "- [DATA] conversation_mode: active" in blk2
        assert "- [DATA] recent_interaction_recency: recent" in blk2
        assert "schedule_norm_relevance" not in blk2
        # 2. Low-gain boilerplate pruned in lean profile
        assert "[ACTION]" not in blk2
        assert "[PERSONA_STYLE]" not in blk2
        assert "[SURFACE_GUIDANCE]" not in blk2
        # 3. Short-term duplicates filtered, long-term cross-session recall preserved
        assert "美式咖啡提神" not in blk2
        assert "垫肚子的再喝黑咖啡" not in blk2
        assert "耶加雪菲手冲豆" in blk2
        # Raw SURFACE_V1 audit block still intact for observability
        assert "[ACTION]" in b2["raw_turn_context_block"]
        assert "[SURFACE_GUIDANCE]" in b2["raw_turn_context_block"]

        client.post(
            "/v1/turns/commit",
            json={
                "agent_id": "xiyue",
                "interaction_id": b2["interaction_id"],
                "raw_body_response": "耶加雪菲冲起来刚好清爽！",
            },
        )

        # Turn 3 at Beijing 10:15 (3h+ later) -> recency becomes stale, daypart stays morning
        b3 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "刚开完早会",
                "channel": "telegram",
                "session_id": "tg-sess-0709",
                "message_id": "m-3",
                "occurred_at": t_turn3.isoformat(),
            },
        ).json()
        assert "- [DATA] time.daypart: morning" in b3["turn_context_block"]
        assert "- [DATA] conversation_mode: active" in b3["turn_context_block"]
        assert "- [DATA] recent_interaction_recency: stale" in b3["turn_context_block"]
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "xiyue", "interaction_id": b3["interaction_id"]},
        )
    finally:
        pool.close()
        server.shutdown()
