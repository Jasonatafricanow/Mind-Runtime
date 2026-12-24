"""Tests for mounted OW multi-agent switcher and online pre_turn as_of cache reuse."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from mind_runtime.host.http_server import (
    MultiAgentRuntimePool,
    _pre_turn_as_of,
    _rewrite_ow_html,
    create_app,
)
from mind_runtime.integrations.truespan_inline_adapter import TrueSpanTurnContext


def test_ow_mounted_pool_selector_shim_runs_in_node_and_preserves_theme() -> None:
    """Execute the injected mounted nav shim + runtime_selector.js together in Node."""
    selector_js = (
        Path(__file__).parents[2]
        / "src"
        / "observation_window"
        / "web"
        / "static"
        / "runtime_selector.js"
    ).read_text(encoding="utf-8")
    rewritten = _rewrite_ow_html(
        "<html><head><title>OW</title></head><body><div id='runtime-selector'></div></body></html>",
        "/ow/xiyue",
        nonce="testnonce123",
        agent_id="xiyue",
        available_agents=("kayla", "xiyue"),
    )
    m = re.search(r'<script nonce="testnonce123">(.*?)</script>', rewritten, re.DOTALL)
    assert m is not None
    shim_js = m.group(1)

    harness = f"""
    const listeners = {{}};
    let assignedUrl = null;
    let fetchCalls = 0;
    function makeEl(tag) {{
      const el = {{
        tagName: tag.toUpperCase(),
        className: '',
        textContent: '',
        value: '',
        selected: false,
        disabled: false,
        dataset: {{}},
        attrs: {{}},
        classes: new Set(['runtime-selector-unavailable']),
        children: [],
        _handlers: {{}},
        setAttribute(k, v) {{ this.attrs[k] = v; }},
        removeAttribute(k) {{ delete this.attrs[k]; }},
        classList: {{
          remove(c) {{ el.classes.delete(c); }},
          add(c) {{ el.classes.add(c); }},
          contains(c) {{ return el.classes.has(c); }},
        }},
        appendChild(child) {{ this.children.push(child); return child; }},
        addEventListener(ev, fn) {{ this._handlers[ev] = fn; }},
        querySelector(sel) {{
          if (sel === 'select') {{
            for (const c of this.children) {{
              if (c.tagName === 'SELECT') return c;
              const inner = c.querySelector ? c.querySelector(sel) : null;
              if (inner) return inner;
            }}
          }}
          return null;
        }},
      }};
      return el;
    }}
    const container = makeEl('div');
    global.window = global;
    global.location = {{
      href: 'http://nas.local:8780/ow/xiyue/moments?theme=light&interaction_id=ix-99#top',
      assign(u) {{ assignedUrl = u; }},
    }};
    global.fetch = () => {{
      fetchCalls += 1;
      throw new Error('must not hit /api/runtime-bindings');
    }};
    global.document = {{
      createElement: makeEl,
      getElementById(id) {{ return id === 'runtime-selector' ? container : null; }},
      addEventListener(ev, fn) {{ (listeners[ev] ||= []).push(fn); }},
    }};
    (function() {{
      {shim_js}
    }})();
    (function() {{
      {selector_js}
    }})();
    (async () => {{
      const boot = await window.OWRuntimeSelector.bootstrap({{ mode: 'LEGACY', bindingId: null }});
      const sel = container.querySelector('select');
      const opts = sel.children.map(o => ({{
        value: o.value, label: o.textContent, selected: o.selected
      }}));
      sel.value = 'kayla';
      sel._handlers.change();
      console.log(JSON.stringify({{
        boot,
        fetchCalls,
        disabled: sel.disabled,
        unavailableClass: container.classList.contains('runtime-selector-unavailable'),
        opts,
        assignedUrl,
      }}));
    }})().catch(err => {{ console.error(err); process.exit(1); }});
    """
    proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout.strip())
    assert out["fetchCalls"] == 0
    assert out["boot"]["status"] == "READY"
    assert out["disabled"] is False
    assert out["unavailableClass"] is False
    assert out["opts"] == [
        {"value": "kayla", "label": "Kayla (kayla)", "selected": False},
        {"value": "xiyue", "label": "溪月 (xiyue)", "selected": True},
    ]
    assert out["assignedUrl"] == "/ow/kayla/moments?theme=light#top"



def test_ow_mounted_html_and_pool_agents_expose_both_agents_with_csp_nonce(
    tmp_path: Path,
) -> None:
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", mr_mem_in_process=False)
    try:
        client = TestClient(create_app(pool))
        # Materialize both xiyue and kayla slots
        assert client.get("/ow/xiyue/api/overview").status_code == 200
        assert client.get("/ow/kayla/api/overview").status_code == 200

        # /ow/{agent_id}/api/pool-agents lists both agents deterministically
        res_pool = client.get("/ow/xiyue/api/pool-agents")
        assert res_pool.status_code == 200
        body = res_pool.json()
        assert body["current_agent_id"] == "xiyue"
        assert [a["agent_id"] for a in body["agents"]] == ["kayla", "xiyue"]

        # Both /ow/xiyue/ and /ow/kayla/ embed the nonced pool switcher shim
        for aid in ("xiyue", "kayla"):
            page = client.get(f"/ow/{aid}/")
            assert page.status_code == 200
            csp = page.headers.get("content-security-policy", "")
            m = re.search(r"'nonce-([A-Za-z0-9_-]+)'", csp)
            assert m is not None
            nonce = m.group(1)
            assert "<script>" not in page.text
            assert page.text.count(f'<script nonce="{nonce}">') >= 2
            assert f'var curAgent="{aid}",poolAgents=["kayla", "xiyue"];' in page.text
            assert "Object.defineProperty(window,'OWRuntimeSelector'" in page.text
            assert "switchAgentUrl" in page.text
    finally:
        pool.close()


def test_ow_pool_switcher_respects_scoped_token_agent_isolation(tmp_path: Path) -> None:
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", mr_mem_in_process=False)
    try:
        app = create_app(
            pool,
            bearer_token="root-secret-token",
            scoped_tokens={
                "xiyue-only-token": {"agents": ["xiyue"], "capabilities": ["chat"]},
            },
        )
        client = TestClient(app)
        root_hdr = {"Authorization": "Bearer root-secret-token"}
        xiyue_hdr = {"Authorization": "Bearer xiyue-only-token"}

        assert client.get("/ow/xiyue/api/overview", headers=root_hdr).status_code == 200
        assert client.get("/ow/kayla/api/overview", headers=root_hdr).status_code == 200

        # Scoped xiyue-only token must NOT see kayla in pool-agents or HTML shim
        res_scoped = client.get("/ow/xiyue/api/pool-agents", headers=xiyue_hdr)
        assert res_scoped.status_code == 200
        assert [a["agent_id"] for a in res_scoped.json()["agents"]] == ["xiyue"]

        page_scoped = client.get("/ow/xiyue/", headers=xiyue_hdr)
        assert page_scoped.status_code == 200
        assert 'poolAgents=["xiyue"]' in page_scoped.text
        assert '"kayla"' not in page_scoped.text

        # Wildcard token sees both
        res_root = client.get("/ow/xiyue/api/pool-agents", headers=root_hdr)
        assert res_root.status_code == 200
        assert [a["agent_id"] for a in res_root.json()["agents"]] == ["kayla", "xiyue"]
    finally:
        pool.close()


def test_pre_turn_as_of_omits_live_timestamps_and_keeps_backdated_time_travel() -> None:
    now = datetime(2026, 12, 24, 5, 0, 0, tzinfo=UTC)
    # Omitted occurred_at -> None (online frontier)
    assert _pre_turn_as_of(None, now, now_utc=now) is None
    # Live / slightly queued occurred_at within 5m grace -> None (cache hit)
    assert _pre_turn_as_of(now, now, now_utc=now) is None
    queued = now - timedelta(seconds=30)
    assert _pre_turn_as_of(queued, queued, now_utc=now) is None
    # Future clock skew -> None
    future = now + timedelta(seconds=10)
    assert _pre_turn_as_of(future, future, now_utc=now) is None
    # Explicitly backdated > 5m -> preserved for historical time-travel
    historical = now - timedelta(minutes=10)
    assert _pre_turn_as_of(historical, historical, now_utc=now) == historical


def test_begin_turn_omits_as_of_on_online_truespan_pre_turn(tmp_path: Path) -> None:
    pool = MultiAgentRuntimePool(storage_root=tmp_path / "agents", mr_mem_in_process=False)
    try:
        client = TestClient(create_app(pool))
        slot = pool.get_slot("xiyue")
        seen_as_of: list[Any] = []

        class _StubInlineEngine:
            def pre_turn(self, **kwargs: Any) -> TrueSpanTurnContext:
                seen_as_of.append(kwargs.get("as_of"))
                return TrueSpanTurnContext(
                    session_id=str(kwargs.get("session_id", "s1")),
                    compile_profile="companion",
                    abstained=False,
                    summaries=(),
                    spans=(),
                    standing_blocks=(),
                    forget_tombstones=(),
                    macro_overview=None,
                    conflict_pairs=(),
                    open_frontier=(),
                    wakeup_candidates=(),
                    canonical_facets=(),
                    body_piggyback_instruction="",
                    body_piggyback_static_prefix="",
                    body_piggyback_dynamic_tail="",
                    raw_search={},
                )

            def close(self) -> None:
                pass

        slot.truespan_inline_engine = _StubInlineEngine()  # type: ignore[assignment]

        live_now = datetime.now(UTC)
        r1 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "刚吃完午饭",
                "channel": "telegram",
                "session_id": "s1",
                "message_id": "m-live-1",
                "occurred_at": live_now.isoformat(),
            },
        )
        assert r1.status_code == 200
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "xiyue", "interaction_id": r1.json()["interaction_id"]},
        )

        hist = live_now - timedelta(hours=2)
        r2 = client.post(
            "/v1/turns/begin",
            json={
                "agent_id": "xiyue",
                "message": "两小时前的事",
                "channel": "telegram",
                "session_id": "s1",
                "message_id": "m-hist-2",
                "occurred_at": hist.isoformat(),
            },
        )
        assert r2.status_code == 200
        client.post(
            "/v1/turns/abort",
            json={"agent_id": "xiyue", "interaction_id": r2.json()["interaction_id"]},
        )

        assert seen_as_of == [None, hist]
    finally:
        pool.close()
