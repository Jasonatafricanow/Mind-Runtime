# Mind Runtime

[![quality](https://github.com/Jasonatafricanow/Mind-Runtime/actions/workflows/quality.yml/badge.svg?branch=main)](https://github.com/Jasonatafricanow/Mind-Runtime/actions/workflows/quality.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.12-3776AB?logo=python&logoColor=white)
![Storage](https://img.shields.io/badge/storage-SQLite-003B57?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/tests-3%2C524%20collected-2e7d4f)

[LLM Guide (llms.txt)](llms.txt)

**A persistent cognitive runtime where the LLM proposes changes, and deterministic Python code decides what actually commits to SQLite — across turns, crashes, and container restarts.**

<p align="center">
  <img src="docs/images/mind-runtime-architecture.svg" width="880" alt="Prompt-only agent state drift vs Mind Runtime deterministic commit, proactive ledger, and read-only Observation Window">
</p>

Long-running AI agents break in predictable ways when state lives inside prompt history or unconstrained tool calls: a hallucinated memory overwrites ground truth, a mid-turn crash leaves half-committed side effects, and a container reboot triggers duplicate proactive pings. **Mind Runtime** separates **model reasoning** from **state authority** with SQLite-backed facts, intents, delivery ledgers, and a read-only Observation Window.

---

## Why Mind Runtime

| Pain Point in Prompt-Driven Agents | What Mind Runtime Enforces | How You Can Verify It |
| :--- | :--- | :--- |
| **LLMs silently overwrite facts & state** | **Model proposes, code commits.** Retrieved memories are candidate context only; runtime guards validate every write before SQLite commits. | `src/mind_runtime/facts/`, `state/`, `pipeline/` |
| **Mid-turn crashes corrupt state** | **Atomic admission + commit/abort.** Turns either settle cleanly or roll back; restart validation deterministically reloads bindings and checkpoints. | `src/mind_runtime/validation/restart.py` |
| **Restarts cause duplicate proactive sends** | **Transactional proactive delivery ledger** (`begin` → `guard` → `commit` / `abort`) settles recovered intents idempotently (`COMPLETED` / `SUPERSEDED`). | `src/mind_runtime/delivery/`, `intents/` |
| **Heavy vector DB required just to run** | **Zero mandatory vector-DB baseline** (SQLite + dependency-free BM25/RRF); plugs cleanly into standalone [`MR-Mem v0.4.6`](https://github.com/Jasonatafricanow/MR-Mem) via zero-LLM `<mr_mem_proposal>` or full `TrueSpan` HTTP sidecar. | `docs/mr-mem-core.md`, `MR_MEM_API_MODE=truespan_v41` |
| **Black-box agent internals** | **Read-only Observation Window & telemetry** expose live bindings, causal traces, and `GET /health` metrics without creating a second write path. | `src/observation_window/` |

---

## 30-Second Quickstart

### 1. Run the verification suite locally

```bash
python -m pip install -e ".[dev]"
python -m pytest -q    # 3,524 collected unit, contract, recovery & certification tests
```

### 2. Start the standalone HTTP runtime (`:8881`)

```bash
pip install .
MR_HTTP_REQUIRE_ADMIN_TOKEN=1 \
MR_HTTP_TOKEN="<token>" \
MR_HTTP_ADMIN_TOKEN="<admin-token>" \
  mind-runtime-server --host 127.0.0.1 --port 8881
```

<details>
<summary><strong>Docker Deployment (non-root container + MR-Mem TrueSpan sidecar)</strong></summary>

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

Full 14-variable configuration & security matrix: [docs/TECHNICAL_REFERENCE.md](docs/TECHNICAL_REFERENCE.md#1-full-docker-deployment--configuration-reference).

</details>

---

## Key Architectural Advantages

- **Dual-Modality `MR-Mem v0.4.6` Memory Integration**: Supports both zero-extra-LLM inline `<mr_mem_proposal>` compilation (stripped cleanly before user output, tracked via `GET /health` `telemetry.inline_proposal`) and full managed `TrueSpan` HTTP sidecar readout (`as_of`, 5-edge causal DAG closure, physical `forgets` sealing, and optional pre-delivery `H1` revalidation). Multi-agent setups isolate writes per `agent:<id>:*` namespace (`MR_MEM_AGENTS`) to prevent cross-agent false consensus.
- **Explicit Runtime Bindings**: `runtime_binding.py` and `binding_registry.py` bind every instance to a verified identity and storage namespace instead of inferring paths implicitly.
- **Layered, Non-Authoritative Projections**: Canonical Memory remains the single factual substrate; short-lived StateBar state, temporary Thread caches, and optional external [LCE](https://github.com/Jasonatafricanow/LCE-Longitudinal-Cognition-Engine) Baselines stay strictly derived views that never overwrite ground truth.
- **Separated Token Privileges**: Admin operations require a dedicated `MR_HTTP_ADMIN_TOKEN` isolated from routine host/proactive calls, and zero private persona configs ship in the repository (`MR_PERSONAS_DIR` is mounted externally).

---

## Honest Scope & Boundaries

Mind Runtime verifies **deterministic local state authority, restart recovery, proactive delivery ledgers, and certification gates** (`quality` CI green across 5/5 jobs). It deliberately does **not** claim:

- Cross-process multi-writer coordination (admission is process-local SQLite);
- Live external-provider shadow validation across arbitrary third-party hosts;
- A general-purpose longitudinal cognition engine inside MR Core (research remains separated in LCE; legacy in-core memory retirement follows [ADR-0036](docs/adr/0036-memory-authority-consolidates-on-mr-mem.md)).

---

## Documentation

| Document | What You'll Find |
| :--- | :--- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | One-page module dependency map, host contracts, and known pitfalls |
| [docs/TECHNICAL_REFERENCE.md](docs/TECHNICAL_REFERENCE.md) | Full env-var matrix, Mermaid runtime diagram, memory projections, Hot-Start invariant, D7–D11 historical gate ledger, and repo layout |
| [docs/mr-mem-core.md](docs/mr-mem-core.md) | `MR-Mem v0.4.6` dual-modality sidecar & inline proposal contract |
| [docs/adr/0036-memory-authority-consolidates-on-mr-mem.md](docs/adr/0036-memory-authority-consolidates-on-mr-mem.md) | Staged retirement plan for transitional in-core memory paths |
| [docs/integrations/WORKBENCH_DESIGN_RATIONALE.md](docs/integrations/WORKBENCH_DESIGN_RATIONALE.md) | Clean ownership split between Agent Host, WorkBench, Mind Runtime, and MR-Mem |
| [PROJECT-HISTORY.md](PROJECT-HISTORY.md) | Chronological project sequence and artifact lineage |

---

## Companion Suite (Full-Stack Deployment)

Part of a modular 7-repository personal agent suite. Each service runs standalone, or together via Docker Compose in [Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench) (`deploy/compose.stack.yaml`):

- **Core stack**: [Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench) (task SQL authority, dashboard, outbox, companion daemon) · **[Mind-Runtime](https://github.com/Jasonatafricanow/Mind-Runtime)** (wake intent & proactive ledger) · [MR-Mem](https://github.com/Jasonatafricanow/MR-Mem) (semantic memory & MCP)
- **Insights profile (`--profile insights`)**: [facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp) · [Atlas](https://github.com/Jasonatafricanow/Atlas)
- **Health profile (`--profile health`)**: [Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp) · [Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)

Python 3.12+ · SQLite · FastAPI · pytest · mypy · Ruff · MIT License ([LICENSE](LICENSE))
