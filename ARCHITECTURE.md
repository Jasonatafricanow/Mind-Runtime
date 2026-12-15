# Mind Runtime architecture (one-page map)

A short map for someone about to change the code: how the packages depend on each other, the contracts
hosts rely on, and the mistakes already made once. Authority order for anything here is the one in
[AGENTS.md](AGENTS.md): current code, then tests and runtime config, then accepted
[ADRs](docs/adr), then historical design records. The scope freeze is
[MR_ARCHITECTURE_LOCK_v1_1.md](docs/architecture/MR_ARCHITECTURE_LOCK_v1_1.md).

Checked against `main` on 2026-12-15 (paired with `MR-Mem v0.4.3`).

## 1. Core module dependencies

Everything is under `src/mind_runtime/` unless noted. Arrows mean "imports".

```mermaid
flowchart TB
  HOST["host/<br/>HTTP server, Hermes adapter"] --> PIPE
  HOST --> COG
  PIPE["pipeline/<br/>turn orchestration, checkpoints"] --> MEM & FACTS & STATE & EXPR & SURF & INT2["intents/"] & DEL["delivery/"]
  COG["cognition/"] --> PIPE
  MEM["memory/<br/>canonical store (transitional),<br/>retrieval, providers"] --> FACTS
  MEM <--> INT["integrations/<br/>lce*.py (transitional),<br/>mr_mem_core*.py"]
  INT -. "optional" .-> LCE[("standalone LCE")]
  INT -. "HTTP" .-> MRM[("MR-Mem service")]
  FACTS["facts/<br/>factual authority"] --> CON
  STATE["state/"] --> CON
  EXPR["expression/ · surface/"] --> CON
  CON["contracts/"]
  OW["observation_window/<br/>(read-only)"] --> STATE & FACTS & CON
  XY["xiyue/ (repo root)<br/>Hermes seam + patches"] -.-> HOST
```

| Package | Owns | Notes |
|---|---|---|
| [`contracts/`](src/mind_runtime/contracts) | Shared types | Imported by almost everything; imports nothing inside the repo |
| [`facts/`](src/mind_runtime/facts) | Factual authority (`FactIngestService`) | Stays in MR after the memory move (ADR-0036) |
| [`state/`](src/mind_runtime/state), [`dynamics/`](src/mind_runtime/dynamics), [`homeostasis/`](src/mind_runtime/homeostasis), [`emotional_transition/`](src/mind_runtime/emotional_transition) | Runtime state and its transitions | `dynamics` ↔ `emotional_transition` import each other |
| [`pipeline/`](src/mind_runtime/pipeline) | One turn: admission → staging → commit/abort, checkpoints, trace | The widest fan-out in the tree |
| [`memory/`](src/mind_runtime/memory) | Canonical memory store, bounded retrieval (BM25, RRF, optional HyDE), Thread projection, optional Qdrant/FastEmbed | Store is **transitional**, see §3 |
| [`integrations/`](src/mind_runtime/integrations) | `lce*.py` (direct LCE binding, ADR-0026, transitional), `mr_mem_core*.py` + `mr_mem_delivery.py` (`MR-Mem v0.4.2` `truespan_v41` & legacy HTTP client), `truespan_inline_adapter.py` (`<mr_mem_proposal>`), `truespan_inspiration.py` (`TrueSpanInspirationPort`) | `memory/retrieval_composition.py` imports `integrations.lce` at module top, and `integrations/lce.py` imports `memory.*`; `truespan_*.py` has zero `lce-core` dependency |
| [`host/`](src/mind_runtime/host) | FastAPI host server, Hermes/xiyue adapter, per-agent runtime pool | Imports most packages; nothing imports it back |
| [`shadow/`](src/mind_runtime/shadow) | Background runtime loop (LCE compiler and inspiration wiring) | Second widest fan-out |
| [`src/observation_window/`](src/observation_window) | Read-only query API and UI over state, facts, traces | Must never become a write path |
| [`xiyue/`](xiyue) (repo root, not under `src/`) | Hermes integration seam, feature flags (`mr_seam.py`), patch scripts | |

Install: the core needs only FastAPI, uvicorn, psutil and dateutil ([`pyproject.toml`](pyproject.toml));
`[memory-vector]` adds Qdrant + FastEmbed. LCE and MR-Mem are **not** package dependencies; they are
optional, behind flags.

## 2. Interface contracts

**Host HTTP API** ([`host/http_server.py`](src/mind_runtime/host/http_server.py)). Auth is
`Authorization: Bearer <token>` when a token is configured.

| Route | Body | Contract |
|---|---|---|
| `GET /health` | — | Agent list and status |
| `POST /v1/turns/begin` | `agent_id`, `message`, `channel`, `session_id`, `message_id` | Returns `interaction_id`, `turn_id`, `prompt_block` (bounded context + Body IR instruction). One active turn per agent: a second begin gets `409 agent_turn_in_progress`. |
| `POST /v1/turns/commit` | `agent_id`, `interaction_id`, `raw_body_response` | Stages the model's `<mr_ir>` proposals, runs the expression guard on the prose, then commits atomically. Unknown or expired turns return `ok: false` with a `reason`, never a partial commit. |
| `POST /v1/turns/abort` | `agent_id`, `interaction_id`, `reason` | A committed turn cannot be aborted. |

**Model → state.** The model only *proposes* changes (Body semantic IR); runtime code decides and
writes. Retrieval returns candidates by stable Memory ID; Scope, lifecycle and content are revalidated
before anything reaches context (ADR-0029).

**Memory seam (dual modality against `MR-Mem v0.4.2`).** Mind Runtime remains a lightweight host baseline (zero mandatory vector-database dependencies); retrieved memories are candidate context only and never carry write authority. Two modalities connect to standalone [`Jasonatafricanow/MR-Mem`](https://github.com/Jasonatafricanow/MR-Mem) (`v0.4.2`, see [docs/mr-mem-core.md](docs/mr-mem-core.md)):
1. **Inline `Stage 3–5` admission**: Host Body emits `<mr_mem_proposal>` ([`integrations/truespan_inline_adapter.py`](src/mind_runtime/integrations/truespan_inline_adapter.py)) or `SemanticDelta` ([`xiyue/semantic_delta_gateway.py`](xiyue/semantic_delta_gateway.py)); runtime strips the trailer and delegates deterministic validation and state settlement to MR-Mem.
2. **Full-managed `TrueSpan` HTTP sidecar (`MR_MEM_API_MODE=truespan_v41`)**: [`integrations/mr_mem_core.py`](src/mind_runtime/integrations/mr_mem_core.py) provides `/v1/memory/{add,search,sleep}` (with `time_from / time_to / include_spans / include_noop / as_of / overview_mode` and 5-edge causal DAG BFS protection in `_select_truespan_rows`), while [`integrations/truespan_inspiration.py`](src/mind_runtime/integrations/truespan_inspiration.py) provides `TrueSpanInspirationPort` (atomic `wake_id` lease + 24h `CONSUMED -> DISMISSED` rebuttal negative ledger, zero `lce-core` dependency).

Multi-agent deployments must isolate write namespaces via `MR_MEM_AGENTS` and per-agent `user_id` (`agent:<id>:*` / `per_user` SQLite stores) and restrict cross-agent sharing to read-only or `read_tier="abstract_only"` to prevent cross-agent false-consensus pollution. Retiring the transitional in-core `memory/` store and `integrations/lce*.py` follows [ADR-0036](docs/adr/0036-memory-authority-consolidates-on-mr-mem.md).

**Observation Window** ([`observation_window/web/api.py`](src/observation_window/web/api.py)): `GET`
routes only, per binding under `/api/runtime-bindings/{binding_id}/…`.

## 3. Pitfalls already hit

| What went wrong | Fix / record | Guard now |
|---|---|---|
| After a restart the in-memory terminal record was gone, so a replayed commit could be processed again and a committed turn could be aborted. | [#64](https://github.com/Jasonatafricanow/Mind-Runtime/pull/64): begin/commit/abort consult the durable commit marker; replay → `ALREADY_PROCESSED`, abort of a committed turn → `cannot_abort_committed`. | [`tests/host/test_host_replay_after_restart.py`](tests/host/test_host_replay_after_restart.py) |
| A late commit/abort for turn A could act on turn B once B was current; post-commit publication failures looked like canonical write failures. | [#38](https://github.com/Jasonatafricanow/Mind-Runtime/pull/38): terminal operations bound to the requested turn identity, replay namespaced by runtime/scope, post-commit issues surface as `DEGRADED`, the orchestrator itself rejects `COMMITTED → ABORTED`. | [`tests/host/test_host_adapter.py`](tests/host/test_host_adapter.py) |
| Hermes chat broke when MR was disabled, and a stale readiness record from another gateway process could be trusted. | [#42](https://github.com/Jasonatafricanow/Mind-Runtime/pull/42): `MR_ENABLED=false` skips the adapter entirely; readiness bound to the owning gateway's epoch; enabled import errors fail closed. | [`tests/host/test_xiyue_runtime_bundle_v1.py`](tests/host/test_xiyue_runtime_bundle_v1.py) |
| `main` was red for a while: the Ruff no-regression gate caught an un-imported `Sequence` hidden by `from __future__ import annotations`. | [#71](https://github.com/Jasonatafricanow/Mind-Runtime/pull/71) | [`scripts/check_ruff_baseline.py`](scripts/check_ruff_baseline.py), [`scripts/check_mypy_baseline.py`](scripts/check_mypy_baseline.py) |
| Memory responsibility was moved back and forth between MR, MR-Mem and LCE in six draft PRs (MR #28/#48/#53/#66, LCE #38/#50), and three LCE pins drifted apart. | [ADR-0036](docs/adr/0036-memory-authority-consolidates-on-mr-mem.md) ([#72](https://github.com/Jasonatafricanow/Mind-Runtime/pull/72), amended in [#73](https://github.com/Jasonatafricanow/Mind-Runtime/pull/73)): one staged plan with a gate and rollback per step. | Change memory storage through the ADR-0036 steps, not ad hoc. |

**Deliberate transitional double track (not a mistake to "fix" in passing).** `memory/` (the in-core
store) and `integrations/lce*.py` (the direct LCE binding) predate MR-Mem becoming its own module. MR
keeps them until MR-Mem's compile and readout settle, then wires MR-Mem in (in-process by default) per
ADR-0036. LCE stays a standalone research and reproduction library; it is not being archived. Note that
the legacy `temporary Thread -> accepted LCE Baseline` projection delete-and-swap window exists solely
on the Gen-1 transitional `lce_projection.py` path; Gen-2 `truespan_v41` persists canonical
`spans + semantic_blocks` alongside read-only isolated `stretches` derived tables and has no `Thread`
delete-and-replace window.

## 4. Rules a change must keep

From [AGENTS.md](AGENTS.md), unchanged by ADR-0036:

- model output is not self-authorizing canonical state, and retrieval is not authority;
- assistant output is not automatically external evidence; projected or uncommitted state is not canonical;
- MR does not own planning, tool execution or carrier execution;
- LCE cannot write MR canonical state; derived embeddings, relations, caches and summaries are rebuildable;
- Observation Window stays read-only;
- each runtime binding has its own storage root ([ADR-0020](docs/adr/0020-runtime-identity-binding-storage-isolation.md)); WHERE-filter isolation is a forbidden shortcut;
- architecture-critical change order: evidence → ADR or contract update → executable verification → code.

Not implemented, so do not rely on it: cross-process single-writer coordination.

## 中文说明

本文是 Mind Runtime 的一页架构地图（2026-12-15 对齐 `MR-Mem v0.4.2`）：第 1 节是包之间的依赖（`host` 和 `shadow` 依赖面最宽，`contracts` 不依赖任何内部包，默认零向量库强依赖），第 2 节是宿主 HTTP 回合接口（begin / commit / abort）及与独立仓库 `MR-Mem v0.4.2` 的双模态记忆接缝（`Stage 3–5` 内联 `<mr_mem_proposal>` 与 `truespan_v41` HTTP 侧车 + `TrueSpanInspirationPort`，多 Agent 通过 `MR_MEM_AGENTS` 与独立作用域隔离写权限防伪共识污染），第 3 节是已经踩过的坑和对应 PR。`memory/` 内置存储和 `integrations/lce*.py` 是有意保留的过渡双轨，按 [ADR-0036](docs/adr/0036-memory-authority-consolidates-on-mr-mem.md) 分步收口；LCE 保留为独立研究库。
