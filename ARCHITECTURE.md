# Mind Runtime architecture (one-page map)

A short map for someone about to change the code: how the packages depend on each other, the contracts
hosts rely on, and the mistakes already made once. Authority order for anything here is the one in
[AGENTS.md](AGENTS.md): current code, then tests and runtime config, then accepted
[ADRs](docs/adr), then historical design records. The scope freeze is
[MR_ARCHITECTURE_LOCK_v1_1.md](docs/architecture/MR_ARCHITECTURE_LOCK_v1_1.md).

Checked against `main` on 2026-12-05.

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
| [`integrations/`](src/mind_runtime/integrations) | `lce*.py` (direct LCE binding, ADR-0026), `mr_mem_core*.py` + `mr_mem_delivery.py` (HTTP client to MR-Mem) | `memory/retrieval_composition.py` imports `integrations.lce` at module top, and `integrations/lce.py` imports `memory.*` |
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

**Memory seam.** Today two MR-Mem bindings exist: the HTTP `MrMemClient`
([`integrations/mr_mem_core.py`](src/mind_runtime/integrations/mr_mem_core.py)) and an in-process seam in
[`xiyue/semantic_delta_gateway.py`](xiyue/semantic_delta_gateway.py). ADR-0036 step P merges them into
one seam contract with two transports (in-process default, HTTP for standalone MR-Mem).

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
ADR-0036. LCE stays a standalone research and reproduction library; it is not being archived.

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

本文是 Mind Runtime 的一页架构地图：第 1 节是包之间的依赖（`host` 和 `shadow` 依赖面最宽，`contracts`
不依赖任何内部包），第 2 节是宿主 HTTP 回合接口（begin / commit / abort）和记忆接缝的约定，第 3 节是已经
踩过的坑和对应 PR。`memory/` 内置存储和 `integrations/lce*.py` 是有意保留的过渡双轨，按
[ADR-0036](docs/adr/0036-memory-authority-consolidates-on-mr-mem.md) 分步切换到 MR-Mem；LCE 保留为独立研究库。
