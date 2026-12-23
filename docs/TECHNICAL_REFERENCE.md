# Mind Runtime — Technical Reference & Governance Record

> This document holds the complete deployment configuration, subsystem architecture, memory projection internals, historical delivery gates, and repository map moved out of the top-level [README](../README.md) so the README stays focused on user pain points, advantages, and quickstart.

---

## 1. Full Docker Deployment & Configuration Reference

Build and run using the root `Dockerfile` (non-root user `mindruntime`, persistent storage volume `/data/mind-runtime`, port `8881`, built-in `GET /health` healthcheck):

```bash
docker build -t mind-runtime:0.3.4 .
docker run -d --name mind-runtime \
  -p 127.0.0.1:8881:8881 \
  -v mind-runtime-data:/data/mind-runtime \
  -e MR_HTTP_REQUIRE_ADMIN_TOKEN=1 \
  -e MR_HTTP_TOKEN="<token>" \
  -e MR_HTTP_ADMIN_TOKEN="<admin-token>" \
  -e MR_USER_ID="default" \
  -e MR_USER_TZ="Asia/Shanghai" \
  -e MR_MEM_URL="http://mr-mem:8765" \
  -e MR_MEM_API_MODE="truespan_v41" \
  -e MR_MEM_TOKEN_ENV="MRMEM_AML_TOKEN" \
  -e MRMEM_AML_TOKEN="<mrmem-token>" \
  mind-runtime:0.3.4
```

### Environment Variables & Security Matrix

| Environment variable | Default / Example | Purpose |
|---|---|---|
| `MR_HTTP_REQUIRE_ADMIN_TOKEN` | `1` (in Docker) | Enforce separation between standard API calls and privileged admin endpoints |
| `MR_HTTP_TOKEN` | *(required for auth)* | Bearer token for normal runtime & proactive host calls |
| `MR_HTTP_ADMIN_TOKEN` | *(required when enforced)* | Dedicated bearer token for administrative endpoints |
| `MR_PERSONAS_DIR` | *(empty)* | Optional external mounted directory of persona configs (zero private personas ship in this repo) |
| `MR_MEM_URL` | *(empty)* | Optional HTTP URL of a standalone [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) (`v0.4.6`) service |
| `MR_MEM_API_MODE` | `truespan_v41` (Docker) / `legacy` (library) | Selects Gen-2 `TrueSpan` (`/v1/memory/*`) or legacy (`/add`, `/search`) sidecar contract |
| `MR_MEM_TRUESPAN_DECISION_MODE` | `off` | Controls TrueSpan retrieval decision gate (`off` default prevents >3s timeout spikes) |
| `MR_MEM_AGENTS` | *(empty = all)* | Optional comma-separated agent allowlist; isolate multi-agent writes per `agent:<id>:*` namespace to prevent cross-agent false consensus |
| `MR_MEM_TOKEN_ENV` | `MRMEM_AML_TOKEN` | Environment variable name holding the MR-Mem bearer token |
| `MR_TRUESPAN_INSPIRATION_ENABLED` | `1` (Docker & `truespan_v41` CLI) / `0` (direct pool) | Activates `TrueSpanInlineMemoryEngine` (`<mr_mem_proposal>` zero-LLM inline compilation) and `TrueSpanInspirationBackgroundWorker` (sleep & proactive inspiration linkage) |
| `MR_TRUESPAN_INSPIRATION_TICK_REFRESH_MODE` | `queue_only` | Tick refresh throttle (`queue_only` makes 0 LLM calls on routine ticks; `throttled_daydream` runs cooldown-gated daydream refresh) |
| `MR_USER_ID` | `user` (compose: `default`) | Logical user namespace for storage and memory queries |
| `MR_USER_TZ` | `Asia/Shanghai` | User timezone used for temporal windows and scheduling |
| `MR_STORAGE_ROOT` | `/data/mind-runtime` | Persistent SQLite storage root |

---

## 2. Runtime Shape & Core Subsystems

```mermaid
flowchart TB
  I["user / host input"] --> E["interaction + evidence"]
  E --> C["runtime checks /<br/>state transition logic"]
  C --> DB[("facts / state / intents /<br/>delivery / checkpoints<br/>SQLite")]
  C --> M["bounded memory retrieval"]
  C --> T["telemetry / trace"]
  C --> D["decision context"] --> H["model / agent host"]
  H -. "proposes changes;<br/>runtime code writes state" .-> C
```

The model can interpret input and propose changes, but persistent state is written by runtime code. Retrieved items are context candidates; retrieval alone does not modify stored state.

### Cross-Restart Proactive Delivery Ledger

Proactive outbound messages follow an explicit transactional lifecycle across `POST /v1/proactive/begin`, `POST /v1/proactive/guard`, `POST /v1/proactive/commit`, and `POST /v1/proactive/abort`. Delivery receipts and intent states are persisted in SQLite (`intents.sqlite` and delivery ledger); after a container restart, recovered pending intents are settled idempotently to terminal states (`COMPLETED` or `SUPERSEDED`) when callbacks arrive, preventing duplicate proactive sends or permanently orphaned intents.

### Persistent State & Runtime Bindings

SQLite-backed storage tracks facts, runtime state, intents and scheduling, delivery/retry records, checkpoints, and longitudinal state records under:

```text
src/mind_runtime/facts/
src/mind_runtime/state/
src/mind_runtime/intents/
src/mind_runtime/delivery/
src/mind_runtime/pipeline/checkpoints.py
```

`runtime_binding.py` and `binding_registry.py` give each runtime an explicit identity and storage namespace. Bindings are checked before use rather than inferred from arbitrary paths; multi-binding setups use separate registry entries and storage paths.

### Turn Admission, Commit & Restart Recovery

- `runtime_admission.py` and the orchestrator implement process-local admission plus commit/abort behavior for a turn, preventing one process from treating partially completed work as committed state. Cross-process single-writer coordination is not implemented.
- Restart validation (`src/mind_runtime/validation/restart.py`, `src/mind_runtime/state/persistence.py`, `src/mind_runtime/pipeline/checkpoints.py`) covers loading persisted state/checkpoints and reconstructing runtime bindings deterministically.

### Observation Window

`src/observation_window/` exposes runtime state, binding information, traces, and health/query surfaces for inspection. It is read-only with respect to MR state: the UI/query layer never becomes a second write path.

---

## 3. Memory Architecture, `MR-Mem v0.4.6` Integration & Projections

Mind Runtime ships as a lightweight host baseline with **zero mandatory vector-database dependencies**, enforcing one invariant across every memory transport: **retrieved memories are candidate context only and never possess write authority over Mind Runtime canonical facts, state, or intents.**

Standalone [`Jasonatafricanow/MR-Mem`](https://github.com/Jasonatafricanow/MR-Mem) (`v0.4.6`) connects through two explicit modalities (see [mr-mem-core.md](mr-mem-core.md)):

- **Inline `Stage 3–5` admission (`<mr_mem_proposal>` / `SemanticDelta`)**: When the host Body LLM emits structured `<mr_mem_proposal>` trailers alongside a reply, runtime code strips the trailer before user output and submits raw turns + `inline_proposal` via `truespan_add` so MR-Mem performs deterministic validation and state settlement with zero extra compilation LLM calls on the fast path, reporting `admitted_fast_path / admitted_auto_repair / fallback_total / by_reason` under `GET /health` `telemetry.inline_proposal`.
- **Full-managed `TrueSpan` HTTP sidecar (`MR_MEM_API_MODE=truespan_v41`)**: Supplies full `/v1/memory/{add,search,sleep}` readout (with `as_of`, `time_from / time_to / include_spans / include_noop`, 5-edge causal DAG closure preservation in `_select_truespan_rows`, `is_sealed = 1` physical forget sealing, and on-demand `[FORGET]` tombstones) plus the narrow-contract `TrueSpanInspirationPort` (atomic `wake_id` lease with pre-delivery `H1` support revalidation that aborts delivery on concurrent `forgets`/`updates` invalidation, and 24h `CONSUMED -> DISMISSED` rebuttal negative ledger, disabled by default).
- **Multi-agent false-consensus isolation**: Multi-agent deployments must scope writes via `MR_MEM_AGENTS` and per-agent `user_id` namespaces (`agent:<id>:*` / `per_user` SQLite isolation); cross-agent sharing must remain read-only or `read_tier="abstract_only"` because `MR-Mem v0.4.6` does not implement multi-agent consensus over shared writable pools.

### Layered Retrieval & Projection Model

```text
raw text / Evidence / Observation
        -> canonical Memory
        -> temporary Thread projection
        -> accepted LCE Baseline projection
```

- The default retrieval implementation works without a vector database; optional Qdrant/FastEmbed adapters sit behind provider interfaces under `src/mind_runtime/memory/providers/`.
- The retrieval seam supports a dependency-free BM25 arm, Reciprocal Rank Fusion across lexical/semantic providers, and optional HyDE query expansion (kept off the normal path and invoked only when primary hybrid recall is sparse; see ADR-0029). Ranking only orders stable Memory IDs; canonical scope, lifecycle, and content are revalidated by MR before reaching context.
- StateBar remains a separate short-lived current-state authority. Inside the Memory subsystem, canonical Memory is the factual substrate; Thread and LCE are derived views over stable Memory identities.
- When LCE is enabled and a mature Thread is successfully compiled into an accepted Baseline, MR deletes that temporary Thread projection instead of maintaining the same logic twice; failed or disabled compilation leaves the Thread intact and never rolls back canonical Memory.
- Historical-context composition prefers accepted Baselines, may expose at most a bounded relevant active Thread projection, then fills remaining budget with canonical Memory detail. See [`docs/architecture/MEMORY_ARCHITECTURE_V1.md`](architecture/MEMORY_ARCHITECTURE_V1.md), ADR-0028, and ADR-0033.

### Optional LCE Integration

`src/mind_runtime/integrations/lce.py` provides an optional adapter while keeping LCE separately installed (never vendored into MR Core). Canonical Memory authority stays in MR while supporting explicit-ID Core consolidation, no-model mature-Thread compilation, latent Path B projection over a read-only canonical Memory source adapter, and accepted-cognition readback into `HistoricalContext` (ADR-0026, ADR-0033).

### Transitional Memory Paths (Deliberate)

[`MR-Mem`](https://github.com/Jasonatafricanow/MR-Mem) (`v0.4.6`) is the standalone semantic memory engine and optional memory module for Mind Runtime, while LCE remains the standalone research and reproduction library. Two paths in this repository predate MR-Mem stabilizing as a separate module: the in-core canonical memory store (`src/mind_runtime/memory/`) and the direct LCE adapter (`src/mind_runtime/integrations/lce*.py`). In production `truespan_v41` deployments, Mind Runtime talks to `MR-Mem v0.4.6` via `MrMemClient` and `TrueSpanInspirationPort` (with `MR_MEMORY_ENABLED` and `MR_LCE_ENABLED` off); retiring the remaining in-core legacy store and direct LCE binding follows the staged gates recorded in [ADR-0036](adr/0036-memory-authority-consolidates-on-mr-mem.md).

### Hot Start / Historical Rebuild Invariant

The [frozen Hot-Start Source Curation invariant](architecture/MR_HOT_START_SOURCE_CURATION_FROZEN_INVARIANT.md) governs historical semantic rebuild and recovery. Immutable native raw records must first receive `COMPILE`, `CONTEXT_ONLY`, or `IGNORE` eligibility before context assembly and per-source `SemanticDelta` compilation. Operational logs do not gain cognition eligibility merely by appearing in a transcript; assistant/tool context does not establish a user commitment; short user replies retain semantic eligibility. Rebuild targets a fresh MR-Mem canonical database and preserves original event time without replaying Affect, Homeostasis, Decision, or Expression. This is a frozen input/admission specification; it does not claim that the full historical rebuild path is production-enabled.

---

## 4. Verified Status & Historical Delivery Gates

The public repository separates deterministic/local verification from claims that still require live external evidence:

| Area | Public status | Evidence |
| --- | --- | --- |
| Persistent state, bindings, commit/abort, restart recovery | Implemented and regression-tested | `src/mind_runtime/`, `tests/`, restart validation |
| Deterministic certification | Implemented | `certification/`, validation tests, current CI |
| Observation Window | Implemented as a read-only inspection surface | `src/observation_window/` |
| Layered Memory projections / LCE integration | Canonical-Memory authority, mature-Thread Path A upgrade, external-source Path B with decentralized evidence convergence, combined accepted-cognition readback | `src/mind_runtime/memory/`, `src/mind_runtime/integrations/lce*.py`, ADR-0033 |
| Live shadow validation | Incomplete / externally blocked | certification and architecture records |
| General-purpose longitudinal cognition inside MR | Not a product claim | longitudinal research remains separate or bounded |

### Historical Delivery Slice (Governance Compatibility Record)

```text
D7 -> D7R -> D8 -> D9 -> D10 -> D11S -> D11L -> D11 completion -> D11P

Input / Evidence
-> Factual Context
-> Deterministic Emotional Transition
-> Intent / Scheduler
-> Decision Context / Expression
```

| Gate | Historical repository status |
| --- | --- |
| D7R | Complete |
| D8 | Complete |
| D9 | Complete |
| D10 | Complete |
| D11S | Complete |
| D11L | Blocked |
| D11 | Incomplete |
| D11P | Blocked |

The frozen D11 split is `D10 -> D11S -> D11L -> D11 completion -> D11P`.

---

## 5. Integration Boundary: Always-On WorkBench Proposal

The [WorkBench design rationale and complete architecture](integrations/WORKBENCH_DESIGN_RATIONALE.md) and [integration note](integrations/WORKBENCH_ALWAYS_ON_HANDOFF.md) clarify that an existing Agent Host owns Runs, Sessions, and suspended tool calls; WorkBench owns business tasks, event inbox, and timers; MR retains cognitive WakeSignals/DecisionContext; MR-Mem owns semantic memory. This is **not** a new MR planner or carrier and does not alter the frozen v1.1 architecture.

---

## 6. Repository Layout & Static-Analysis Notes

```text
src/mind_runtime/
  facts/                persisted facts
  state/                runtime state + persistence
  memory/               storage/retrieval/providers
  intents/              intent lifecycle + scheduling
  delivery/             retry/reconcile/delivery state
  pipeline/             turn orchestration/checkpoints/trace
  validation/           restart/horizon/model-swap checks
  integrations/         optional external adapters

src/observation_window/  read-only inspection/query surface

tests/                   unit, contract, recovery, integration, regression tests
certification/           deterministic certification inputs
docs/                    ADRs, reports, historical design records
```

The repository uses pytest, Ruff, mypy, coverage, deterministic fixtures, restart tests, and certification inputs. Some static-analysis findings are historical debt tracked separately in CI rather than a claim that the entire tree is currently lint/type-clean. See [ARCHITECTURE.md](../ARCHITECTURE.md) and [PROJECT-HISTORY.md](../PROJECT-HISTORY.md).
