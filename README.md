# Mind Runtime

[![quality](https://github.com/Jasonatafricanow/Mind-Runtime/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Jasonatafricanow/Mind-Runtime/actions/workflows/quality.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.12-3776AB?logo=python&logoColor=white)
![Storage](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)

**A runtime that keeps an agent's facts, state and intentions across turns and restarts, with code, not the model, deciding what becomes state.**

- **The model proposes, runtime code commits.** Retrieved memories are context candidates only; persistent facts, state and intents are written by runtime checks.
- **Turns either commit or abort.** Admission plus commit/abort keeps half-finished work from becoming state, and restart validation checks recovery.
- **Inspectable.** A read-only Observation Window and telemetry show what the runtime believes and why.

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

---

Mind Runtime is a Python runtime for keeping agent state across turns and process restarts.

The repository currently implements persistent facts/state/intents/checkpoints, runtime identity and storage isolation, bounded memory retrieval, turn commit/abort handling, restart validation, telemetry, and a read-only Observation Window.

## Quickstart & Docker Deployment

### Local install & server

Install the standalone package and start the HTTP runtime server (default `:8881`, health probe `GET /health`):

```bash
pip install .
MR_HTTP_REQUIRE_ADMIN_TOKEN=1 \
MR_HTTP_TOKEN="<token>" \
MR_HTTP_ADMIN_TOKEN="<admin-token>" \
  mind-runtime-server --host 127.0.0.1 --port 8881
```

### Docker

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

## Configuration & Security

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

### Cross-restart proactive delivery ledger

Proactive outbound messages follow an explicit transactional lifecycle across `POST /v1/proactive/begin`, `POST /v1/proactive/guard`, `POST /v1/proactive/commit`, and `POST /v1/proactive/abort`. Delivery receipts and intent states are persisted in SQLite (`intents.sqlite` and delivery ledger); after a container restart, recovered pending intents are settled idempotently to terminal states (`COMPLETED` or `SUPERSEDED`) when callbacks arrive, preventing duplicate proactive sends or permanently orphaned intents.

## Runtime shape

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

## Main components

### Persistent state

SQLite-backed storage is used for:

- facts;
- runtime state;
- intents and scheduling;
- delivery/retry records;
- checkpoints;
- longitudinal state records.

Relevant code lives under:

```text
src/mind_runtime/facts/
src/mind_runtime/state/
src/mind_runtime/intents/
src/mind_runtime/delivery/
src/mind_runtime/pipeline/checkpoints.py
```

### Runtime bindings

`runtime_binding.py` and `binding_registry.py` give each runtime an explicit identity and storage namespace.

Bindings are checked before use rather than inferred from arbitrary paths. Multi-binding setups use separate registry entries and storage paths.

### Memory and retrieval (`MR-Mem v0.4.6` dual-modality integration)

Mind Runtime ships as a lightweight host baseline with **zero mandatory vector-database dependencies**, and enforces one invariant across every memory transport: **retrieved memories are candidate context only and never possess write authority over Mind Runtime canonical facts, state, or intents.**

Standalone [`Jasonatafricanow/MR-Mem`](https://github.com/Jasonatafricanow/MR-Mem) (`v0.4.6`) connects through two explicit modalities (details in [docs/mr-mem-core.md](docs/mr-mem-core.md)):

- **Inline `Stage 3–5` admission (`<mr_mem_proposal>` / `SemanticDelta`)**: When the host Body LLM emits structured `<mr_mem_proposal>` trailers alongside a reply, runtime code strips the trailer before user output and submits raw turns + `inline_proposal` via `truespan_add` so MR-Mem performs deterministic validation and state settlement with zero extra compilation LLM calls on the fast path, reporting `admitted_fast_path / admitted_auto_repair / fallback_total / by_reason` under `GET /health` `telemetry.inline_proposal`.
- **Full-managed `TrueSpan` HTTP sidecar (`MR_MEM_API_MODE=truespan_v41`)**: Supplies full `/v1/memory/{add,search,sleep}` readout (with `as_of`, `time_from / time_to / include_spans / include_noop`, 5-edge causal DAG closure preservation in `_select_truespan_rows`, `is_sealed = 1` physical forget sealing, and on-demand `[FORGET]` tombstones) plus the narrow-contract `TrueSpanInspirationPort` (atomic `wake_id` lease with pre-delivery `H1` support revalidation that aborts delivery on concurrent `forgets`/`updates` invalidation, and 24h `CONSUMED -> DISMISSED` rebuttal negative ledger, disabled by default).
- **Multi-agent false-consensus isolation**: Multi-agent deployments must scope writes via `MR_MEM_AGENTS` and per-agent `user_id` namespaces (`agent:<id>:*` / `per_user` SQLite isolation); cross-agent sharing must remain read-only or `read_tier="abstract_only"` because `MR-Mem v0.4.6` does not implement multi-agent consensus over shared writable pools.

The memory layer separates stored records from retrieval.

```text
stored memory
   |
   v
retrieval provider
   |
   v
bounded context candidates
   |
   v
turn context
```

The default implementation works without a vector database. Qdrant/FastEmbed adapters are optional and live behind provider interfaces under `src/mind_runtime/memory/providers/`.

The retrieval seam also supports a dependency-free BM25 arm, Reciprocal Rank Fusion across lexical/semantic providers, and optional HyDE query expansion. The preferred policy keeps HyDE off the normal path and invokes it only when primary hybrid recall is sparse. These mechanisms only rank stable Memory IDs; canonical Scope/lifecycle/content are still revalidated by MR before anything reaches context. See ADR-0029.

MR treats durable memory as one authority with layered projections:

```text
raw text / Evidence / Observation
        -> canonical Memory
        -> temporary Thread projection
        -> accepted LCE Baseline projection
```

StateBar remains a separate short-lived current-state authority. Inside the
Memory subsystem, canonical Memory is the factual substrate; Thread and LCE are
derived views over the same stable Memory identities. Retrieval/vector state is
also derived and never becomes authority.

The post-commit Thread updater reuses semantic work already performed for the
turn. A Thread is a temporary cache for an online line that may still develop,
not a second history. When LCE is enabled and a mature Thread is successfully
compiled into an accepted Baseline, MR deletes that temporary Thread
projection instead of maintaining the same logic twice. The Baseline lineage
and canonical Memory support retain the durable trace.
Failed or disabled compilation leaves the Thread intact and never rolls back
canonical Memory.

Unstructured history is now available to the bound LCE Path B runtime for
nearline or future idle/sleep/dream discovery. The same historical-context composition is the single outward read
boundary: it prefers accepted Baselines, may expose at most a bounded relevant
active Thread projection, then fills remaining budget with canonical Memory
detail. Raw Evidence/source text is retained primarily for provenance,
falsification, rebuild, and retrieval fallback. See
`docs/architecture/MEMORY_ARCHITECTURE_V1.md`, ADR-0028, and ADR-0033.

### Hot Start / historical rebuild

The [frozen Hot-Start Source Curation invariant](docs/architecture/MR_HOT_START_SOURCE_CURATION_FROZEN_INVARIANT.md)
governs historical semantic rebuild and recovery. Immutable native raw records
must first receive COMPILE, CONTEXT_ONLY, or IGNORE eligibility before context
assembly and per-source SemanticDelta compilation. Operational logs do not gain
cognition eligibility merely by appearing in a transcript; assistant/tool context
does not establish a user commitment. Short user replies retain their semantic
eligibility. Rebuild targets a fresh MR-Mem canonical database and preserves the
original event time without replaying Affect, Homeostasis, Decision, or Expression.

This is a frozen input/admission specification; it does not claim that the full
historical rebuild path is implemented or production-enabled.

### Turn admission and commit

`runtime_admission.py` and the orchestrator implement process-local admission plus commit/abort behavior for a turn.

This prevents one process from treating partially completed work as committed state. Cross-process single-writer coordination is not implemented.

### Restart recovery

Restart validation covers loading persisted state/checkpoints and reconstructing runtime bindings deterministically.

Relevant code:

```text
src/mind_runtime/validation/restart.py
src/mind_runtime/state/persistence.py
src/mind_runtime/pipeline/checkpoints.py
```

### Observation Window

`src/observation_window/` exposes runtime state, binding information, traces, and health/query surfaces for inspection.

It is read-only with respect to MR state: the UI/query layer does not become another write path.

### LCE integration

MR has an optional LCE integration under `src/mind_runtime/integrations/lce.py`.
LCE remains a separate repository and is not vendored into MR Core.

The integration keeps canonical Memory authority in MR while supporting
explicit-ID Core consolidation, no-model mature-Thread compilation through
LCE's current draft lineage, latent Path B projection over a read-only canonical
Memory source adapter, and accepted-cognition readback into HistoricalContext. When production LCE composition is
enabled, the normal post-commit Thread path performs that compilation
automatically and retires the lower-level Thread projection after Baseline
acceptance.

Accepted cognition is preferred over ordinary Memory retrieval inside the same
bounded history budget, so previously compiled longitudinal logic does not need
to be reconstructed every turn.

LCE remains separately installed rather than vendored. Its current external
projection seam lets MR supply canonical Memory as the sole factual source while
LCE persists only derived Semantic Blocks, vectors, Lines, authority signals,
Worktrees and Baselines. Path B therefore reuses the current LCE algorithms
without creating a second factual database. See ADR-0026 and ADR-0033.

## Verified status

The current public repository separates deterministic/local verification from claims that still require live external evidence.

| Area | Public status | Evidence |
| --- | --- | --- |
| Persistent state, bindings, commit/abort, restart recovery | Implemented and regression-tested | `src/mind_runtime/`, `tests/`, restart validation |
| Deterministic certification | Implemented | `certification/`, validation tests, current CI |
| Observation Window | Implemented as a read-only inspection surface | `src/observation_window/` |
| Layered Memory projections / LCE integration | Canonical-Memory authority, mature-Thread Path A upgrade, external-source Path B with decentralized evidence convergence, combined accepted-cognition readback | `src/mind_runtime/memory/`, `src/mind_runtime/integrations/lce*.py`, ADR-0033 |
| Live shadow validation | Incomplete / externally blocked | certification and architecture records |
| General-purpose longitudinal cognition inside MR | Not a product claim | longitudinal research remains separate or bounded |

Detailed historical gate names remain in the architecture/certification records; they are implementation history, not required vocabulary for understanding the current runtime.

For machine-verifiable compatibility with the repository's historical governance tests, the
compressed delivery slice is retained here without making it the primary reviewer vocabulary:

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


## Current implementation boundaries

The repository contains code for:

- persistent facts and state;
- binding/namespace isolation;
- canonical memory storage, bounded retrieval, attention/surfacing governance, and temporary Thread projections;
- optional semantic vector retrieval;
- intent lifecycle and scheduling;
- expression/context guards;
- telemetry and causal tracing;
- restart/recovery validation;
- read-only Observation Window;
- an optional LCE adapter.

The following are not complete production claims:

- cross-process writer coordination;
- live external-provider validation in every environment;
- a finished general-purpose longitudinal cognition engine inside MR;
- automatic deployment hardening for arbitrary multi-host setups.

Research experiments that do not belong in the runtime are kept separate or moved to LCE.

**Transitional memory paths (deliberate).** [`MR-Mem`](https://github.com/Jasonatafricanow/MR-Mem) (`v0.4.2`) is the standalone semantic memory engine and optional memory module for Mind Runtime, while LCE remains the standalone research and reproduction library. Two paths in this repository predate MR-Mem stabilizing as a separate module: the in-core canonical memory store (`src/mind_runtime/memory/`) and the direct LCE adapter (`src/mind_runtime/integrations/lce*.py`). In production `truespan_v41` deployments, Mind Runtime already talks to `MR-Mem v0.4.2` via `MrMemClient` and `TrueSpanInspirationPort` (with `MR_MEMORY_ENABLED` and `MR_LCE_ENABLED` off); retiring the remaining in-core legacy store and direct LCE binding follows the staged gates recorded in [ADR-0036](docs/adr/0036-memory-authority-consolidates-on-mr-mem.md) (see its `2026-12-15 Status Note`).

## Verification

Install and run the local test suite:

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

The repository also uses Ruff, mypy, coverage, deterministic fixtures, restart tests, and certification inputs.

Some static-analysis findings are historical debt rather than a claim that the entire tree is currently lint/type-clean. CI work tracks these separately from runtime tests.

## Repository layout

One-page map (module dependencies, host contracts, pitfalls already hit): [ARCHITECTURE.md](ARCHITECTURE.md).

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

## Stack

Python 3.12+ · SQLite · FastAPI · pytest · mypy · Ruff · optional Qdrant/FastEmbed

## Project history

The public Git history is a cleaned publication baseline rather than the complete local development history. See [PROJECT-HISTORY.md](PROJECT-HISTORY.md) for the project sequence and the code/ADR/test artifacts that record it.

## Integration boundary: always-on workbench (proposal, 2026-11-16)

The [WorkBench design rationale and complete architecture](docs/integrations/WORKBENCH_DESIGN_RATIONALE.md) and [integration note](docs/integrations/WORKBENCH_ALWAYS_ON_HANDOFF.md) clarifies that an existing Agent Host owns Runs, Sessions and suspended tool calls; WorkBench owns business tasks, event inbox and timers; MR retains cognitive WakeSignals/DecisionContext, while MR-Mem owns semantic memory. This is **not** a new MR planner or carrier. The note is provisional and does not alter the frozen v1.1 architecture.

## Companion Suite (Full-Stack Deployment)

This repository is part of a modular 7-repository personal agent suite. Each component runs standalone, or together via the public Docker Compose stack in [Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench) (`deploy/compose.stack.yaml`):

- **Core stack**: [Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench) (task SQL authority, dashboard, outbox dispatcher, companion daemon) · **[Mind-Runtime](https://github.com/Jasonatafricanow/Mind-Runtime)** (wake intent & proactive ledger) · [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) (semantic memory & MCP)
- **Insights profile (`--profile insights`)**: [facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp) · [Atlas](https://github.com/Jasonatafricanow/Atlas)
- **Health profile (`--profile health`)**: [Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp) · [Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)
