# ADR-0036: Memory authority consolidates on MR-Mem; standalone LCE stays a research and reproduction library

- **Date:** 2026-12-05
- **Status:** Accepted 2026-12-05; amended the same day (LCE is kept, not archived; see Amendment)
- **Would supersede:** ADR-0026 (optional LCE binding), once step 4 lands
- **Would amend:** ADR-0020 and ADR-0021 (per-binding storage isolation), ADR-0023, ADR-0024,
  ADR-0028, ADR-0029 (its LCE relation section), ADR-0033, ADR-0034 (where memory is stored and read;
  the authority rules themselves stay), `docs/architecture/MR_LCE_TEMPORAL_AUTHORITY_CONTRACT.md`
  (the production contract of the binding this plan removes) and the AGENTS.md line "LCE remains
  optional"

## Context

### Where memory lives today

| Repository | What it owns (checked 2026-12-05) |
|---|---|
| MR-Mem | Raw evidence (sole authority), Semantic Blocks, and a **redesigned** LCE Path A / Thread layer (`src/mr_mem/lce/`). MR-Mem itself still depends on standalone LCE: the `lce` extra pins `lce-core @ 5228475`; `integrations/lce_path_a.py` takes its Baseline store from it, and `mr_mem_aml/__main__.py` (`config.lce_enabled`) plus `test_path_a_ingest.py` / `test_path_a_read.py` use it. It also ships a WorkBench host adapter (`integrations/workbench_host.py`). |
| LCE-Longitudinal-Cognition-Engine | Derived structure only: Line graph, Baselines, Path B discovery (trajectory, convergence, surface, inspiration). Open PRs #38 and #50 fix Path A/B contracts. |
| Mind-Runtime | (a) Its own canonical Memory store, `src/mind_runtime/memory/` (ADR-0022/0023/0024/0033). (b) Fact authority in `src/mind_runtime/facts/` (FactIngestService). (c) A standalone-LCE binding, `integrations/lce*.py` (ADR-0026), pinned in CI at `f6a4bc8` (ADR-0026 addendum; originally `5894a23`). (d) Two MR-Mem bindings: the HTTP `MrMemClient` (`integrations/mr_mem_core*.py`, used read **and** write: `add()`/`flush()` are called from `mr_mem_delivery.py`) and an in-process seam in `xiyue/semantic_delta_gateway.py` (at the repository root, not under `src/`), made exclusive by a flag in `xiyue/mr_seam.py`. (e) Per-binding storage isolation (ADR-0020): each Runtime binding gets its own SQLite files, including `lce_root` (`runtime_binding.py`); WHERE-filter isolation is a forbidden shortcut (F2). |

### Where the staged plan stands

MR-Mem's memory package was extracted from Mind-Runtime so it could be iterated on as its own module.
Wiring it back into Mind-Runtime was **deliberately deferred**: MR-Mem is still changing quickly, and a
solo developer's time goes further iterating one module than re-wiring a moving target. Mind-Runtime's
modular design was built for this: its original memory store sits behind its own interfaces, so it can
be cut out and MR-Mem wired in once MR-Mem is stable. Meanwhile Mind-Runtime keeps its original store and
its direct binding to standalone LCE (a separate research repository that was shown to work without
MR-Mem). This ADR is the plan for that pending wiring step, not a correction of the split.

### What waiting costs

- While the wiring waits, the old store and MR-Mem drift. Four Mind-Runtime draft PRs (#28, #48, #53,
  #66) and two LCE PRs (#38, #50) were spent moving memory responsibility between the pieces.
- Three LCE pins exist at once (`5228475` in MR-Mem, `5894a23` and `f6a4bc8` in Mind-Runtime docs/CI),
  plus an MR-Mem pin in Mind-Runtime CI (`mr-mem[aml] @ bb0d296`) that steps P and 1 have to bump.
- Every memory contract change needs a matching change in up to three repositories and their adapters.

### Product positioning (owner, 2026-12-05)

Mind-Runtime is the productized package and should work out of the box. MR-Mem is the MR system's
memory module: optional for Mind-Runtime, and also usable on its own. The shared "MR" name marks that
continuity. This ADR therefore moves memory **code** into the MR-Mem module, not memory **out of the
product**: a default Mind-Runtime install still has memory.

### The test applied

A design review asked which boundaries would be cut if the repositories had to be halved. The test:
**a boundary is worth a repository when it follows data authority.** Agent-WorkBench (task facts) owns
facts nobody else owns and talks to memory through a host adapter. LCE fails: by its own contract it owns
no facts, so it is not a **runtime** boundary for Mind-Runtime. Its reason to be a repository is a
different one: it is the standalone, reproducible implementation of the rule that derived structure must
not contaminate memory as new evidence, kept so other developers can reproduce it without MR-Mem or
Mind-Runtime. Mind-Runtime's original memory **store** is the pre-MR-Mem implementation kept in place
until the wiring step; once MR-Mem is wired in, keeping it would make it a second copy of storage. Mind-Runtime's **governance**
does not fail: Evidence admission, `facts/` and CommittedMemory rules are Mind-Runtime decisions that
MR-Mem never sees. That part stays.

## Decision

1. **MR-Mem is the MR system's memory module and the single home of memory storage and derived
   structure.** It ships with Mind-Runtime's default install and runs in-process there, so memory works
   out of the box; it can also run standalone (its own service or library) for other hosts. Raw evidence, Semantic
   Blocks, Line/Thread/Path A, and (after porting) Path B as an experimental module behind a flag. An
   import rule inside MR-Mem replaces the repository boundary: LCE modules may read Semantic Blocks and
   may not write raw evidence.
2. **Standalone LCE stays a research and reproduction library.** It keeps the self-contained
   implementation of the anti-self-contamination rule (derived structure never becomes evidence), its
   anti-leakage verification, no-future evaluation and negative results, so another developer can
   reproduce them with one install. It is **not** a runtime dependency of Mind-Runtime: the production
   path goes through MR-Mem. MR-Mem's redesigned copy and LCE may differ in code; they must not differ on
   that rule, which both repositories test.
3. **Mind-Runtime keeps governance and stops owning storage.** `facts/` stays the factual authority.
   Admission rules (Evidence/Observation, "retrieval is not authority", Scope checks, ACTIVE-only reads)
   stay in Mind-Runtime and are stored as metadata keyed by MR-Mem `memory_id`. Mind-Runtime talks to
   MR-Mem through **one** seam contract (read and write): in-process by default, HTTP when MR-Mem runs as
   its own service; both transports pass the same contract tests. Without the MR-Mem module, Mind-Runtime
   still starts and runs with long-term memory off; `facts/` and governance keep working.

The AGENTS.md boundaries do not change: model output is not self-authorizing, retrieval is not
authority, LCE cannot write canonical state, derived structure is rebuildable.

## Prerequisite (step P, before anything is removed)

The current HTTP seam cannot carry Mind-Runtime's semantics: it has no Scope (USER scope is hardcoded),
no get-by-id, and no lifecycle field. ADR-0024 Stage B therefore cannot run against it. Step P:

- extends the MR-Mem API with Scope, get-by-id and lifecycle (including MR-Mem's `INVALIDATED`);
- turns the two MR-Mem bindings into one seam contract with two transports (in-process default, HTTP
  for standalone MR-Mem) and one shared contract-test suite;
- **decides binding isolation.** Today a shared MR-Mem service separates bindings only by a hashed
  session prefix (`mr_mem_delivery.py`), which is the WHERE-filter isolation ADR-0020 forbids. The
  default is one MR-Mem database per Runtime binding (same disjoint-root rule as ADR-0020); an ADR-0020
  amendment is required for anything weaker;
- starts MR-Mem in CI (its flags are off by default and CI does not start it today), because the
  step P gate already needs it;
- adds a read counter on the old `memory/` store, which the step 4 gate relies on.

## Migration plan (each step is its own PR; nothing is deleted by this ADR)

| Step | Change | Gate before the next step | Rollback |
|---|---|---|---|
| 0 | This ADR; freeze new features in `memory/` storage and `integrations/lce*.py` | Owner accepts | Revert the ADR |
| P | MR-Mem seam gets Scope, get-by-id, lifecycle; one MR-Mem binding chosen | ADR-0024 Stage B tests pass against MR-Mem | Seam is additive; old callers unchanged |
| 1 | MR-Mem ports everything `integrations/lce.py`, `lce_inspiration.py` and `lce_projection.py` import from standalone LCE (among others the Baseline store, cognition worktree, accepted-understanding read API, `LceCore`, projection core and contracts), with Path B as an experimental module. Then MR-Mem drops its `lce` extra, `integrations/lce_path_a.py`, the `mr_mem_aml` LCE option and the tests that import `LcePathA` | MR-Mem tests cover what `lce.py`, `lce_inspiration.py` and `lce_projection.py` use today; MR-Mem installs with no `lce-core` | Re-add the extra |
| 2 | Mind-Runtime replaces the ADR-0026 read path: `memory/retrieval_composition.py` (`open_lce_read_binding`), `shadow/runtime_loop.py` (LCE compiler and inspiration wiring), `host/xiyue_adapter.py`, and the labels in `cognition/modes.py` (`lce_consolidation` / LCE status, a rename only) read Baselines/inspiration from MR-Mem. The adapter guard that refuses the MR-Mem core alongside the legacy Memory/LCE composition is relaxed for the cut-over | Runtime-loop tests pass with Baselines served by MR-Mem (not merely "LCE uninstalled", which already passes today because the binding is optional) | Flag back to the ADR-0026 binding; the guard returns with it |
| 3 | Rebuild memory in a **fresh** MR-Mem database from raw sources, as the Hot-Start frozen invariant requires (`docs/architecture/MR_HOT_START_SOURCE_CURATION_FROZEN_INVARIANT.md`); no copy of `memory.sqlite` rows. Until step 4, writes go to both stores (dual-write). Once parity passes, canonical-memory **reads** switch to MR-Mem behind a flag (today `xiyue_adapter.py` uses the legacy composition unless `mr_mem` is set), so the step-4 read counter can reach zero. Deliverable: a replay-from-raw tool for the old store, used by the step-4 rollback | Per-field parity report against the old store. `memory_id` uses the same `mr-memory-v1` recipe on both sides, which hashes origin runtime, Scope, observation, evidence refs and extractor version, so IDs are equal **only if** the rebuild keeps those inputs; where it does not (new semantic compilation), the report lists an explicit old→new mapping. Lifecycle is compared state by state, with `INVALIDATED` reported separately | Old store is still written (dual-write) and wired behind a flag, so flipping back loses nothing |
| 4 | Stop dual-write; remove `memory/` **storage** modules, `memory/retrieval_composition.py` and `integrations/lce*.py`. First move what the surviving seam imports: `mr_mem_core_history.py` imports `memory.retrieval` and `_query_text` from `retrieval_composition.py`, which imports `integrations.lce` at module top. Non-storage modules the pipeline imports (`memory.pending`, `memory.threading` from `pipeline/orchestrator.py`) move or stay. Drop `lce_root` from `runtime_binding.py` and the `MR_LCE_ENABLED` / `MR_LCE_INSPIRATION_ENABLED` flags in `xiyue/mr_seam.py` | An import-graph check shows no import of the removed modules; the step-P read counter shows zero reads of the old store for two weeks of real use | Revert the step-4 PR; since dual-write has stopped, writes made after it are replayed from raw into the old store |
| 5 | LCE README states its role: standalone research and reproduction library; the production memory path is MR-Mem. LCE #38 and #50 are judged on their own merits in LCE, and any defect they fix is checked against MR-Mem's copy too | The anti-self-contamination tests pass in both LCE and MR-Mem | Revert the README change |

## Consequences

- One place to change memory storage contracts; the adapter PR triangle goes away.
- Mind-Runtime's default install includes MR-Mem in-process, so it still works out of the box; one
  MR-Mem database per Runtime binding. Running MR-Mem as a separate service is optional. CI runs the
  seam contract tests against both transports from step P on.
- Mind-Runtime without the MR-Mem module runs with long-term memory off instead of failing; this is a
  tested configuration.
- Mind-Runtime still owns its governance code and `facts/`; it is smaller, not empty.
- LCE keeps standing on its own as a library others can install and reproduce. The cost is two
  implementations of one rule; it is bounded by testing that rule on both sides, not by keeping the code
  identical.

## What would make this wrong

- LCE and MR-Mem start to disagree on the anti-self-contamination rule itself. Then one of them is wrong,
  and the shared test is missing or too weak.
- Bundling MR-Mem in-process cannot meet the out-of-the-box bar (install size, start-up time, one
  database per binding). Then the product needs a lighter built-in default, and the module split is
  revisited.
- Step P shows MR-Mem cannot carry Scope or lifecycle without importing Mind-Runtime's governance. Then
  the seam is wrong, and the store split is a symptom of a missing contract, not of too many repositories.
- Step 3 parity fails on fields that only Mind-Runtime can compute; those stay as Mind-Runtime metadata
  over MR-Mem IDs, not as a second store.

## Review record

Two independent reviewers, each new to the change, checked every claim against the code.

Round 1 rejected the first draft. Its findings are in this version:
wrong LCE pin; `MrMemClient` is not read-only; a second MR-Mem binding was missing; `facts/` remains
the factual authority; the HTTP seam lacks Scope/get-by-id/lifecycle (now step P); step 2's gate already
passed; step 3 conflicted with the Hot-Start frozen invariant and wrongly assumed ID mapping; step 4
would have deleted modules the pipeline imports; MR-Mem itself still depends on standalone LCE; no
rollback per step; PRs #38/#50 closed without checking coverage.

Round 2 rejected the second draft with three blockers, now addressed: nothing moved Baselines into
MR-Mem although step 2 reads them from there (step 1 now ports the Baseline store, worktree and read
API); step 4 would break the surviving seam through `retrieval_composition` (now moved first); the
plan conflicted with ADR-0020 binding isolation (now decided in step P, ADR-0020/0021 amended). Also
fixed: ID equality depends on unchanged recipe inputs; rollbacks lost writes (now dual-write); other
`lce` users in MR-Mem; CI and the read counter were needed earlier; the xiyue adapter guard and
`cognition/modes.py` were missing; an unsourced date.

Round 3 found nothing blocking. Applied: step 3 now switches canonical reads to MR-Mem (otherwise the
step-4 gate could never pass); step 1 lists everything imported from LCE; the temporal-authority
contract, ADR-0029 and ADR-0034 added to the amend list; the `mr_seam.py` LCE flags, the replay tool
and the MR-Mem CI pin are named.

## Amendment (2026-12-05)

Amended on the day of acceptance to clarify three points. The rest of the decision (storage on MR-Mem,
governance in Mind-Runtime, one seam, Mind-Runtime no longer binding standalone LCE at runtime) is
unchanged.

1. **Standalone LCE stays an active research and reproduction library**, not an archive: it keeps the
   self-contained implementation of guarding model memory against self-contamination, so other
   developers can reproduce it. Decision 2, step 5, the consequences and the lesson reflect this.
2. **Keeping Mind-Runtime's original memory store was a deliberate staging choice.** MR-Mem is still
   being iterated on, so wiring it back was deferred until it settles. The context and lesson describe
   that staged plan.
3. **Mind-Runtime is the out-of-the-box product; MR-Mem is its optional memory module that also works
   standalone.** MR-Mem ships in-process with the default install, both transports share one contract,
   and Mind-Runtime runs with memory off when the module is absent (Decisions 1 and 3, step P, the
   consequences).

## Lesson recorded

Extracting a module and wiring it back later is a sound plan for a solo developer, as long as the
wiring step is written down with its gates, so the waiting period has an end. Keeping cross-repo
contracts in sync is the price of that waiting period, and it grows with every month of drift. Split
runtime boundaries by data authority, and retire the original once the extracted module is wired in.
A research library that outside developers can reproduce from is a consumer in its own right
and may stay a separate repository, as long as the production path does not depend on it.

## 2026-12-15 Status Note

Recorded without altering the historical 2026-12-05 decision body above:

- **MR-Mem baseline & `lce-core` decoupling**: `Jasonatafricanow/MR-Mem` has reached `v0.4.2` (`6d33af64`, pinned in `.github/workflows/quality.yml` `mrmem-core`) and removed its runtime `lce-core` dependency (`lce = []` in `MR-Mem/pyproject.toml`). Mind Runtime's production TrueSpan integration (`src/mind_runtime/integrations/mr_mem_core.py`, `truespan_inline_adapter.py`, `truespan_inspiration.py`) has zero `lce-core` dependency and connects to `MR-Mem v0.4.2` via two explicit modalities: inline `<mr_mem_proposal>` (`Stage 3–5` fast path) and full-managed `truespan_v41` HTTP sidecar (`/v1/memory/{add,search,sleep}`, `time_from / time_to / include_spans / include_noop`, 5-edge causal DAG closure protection, `is_sealed = 1` physical forget sealing, and `TrueSpanInspirationPort` atomic leases + 24h `CONSUMED -> DISMISSED` rebuttal ledger).
- **Multi-agent write boundary**: In `MR-Mem v0.4.2`, `contradicts` dual-active reconciliation is single-agent / single-tenant only; multi-agent Mind Runtime deployments enforce write isolation via `MR_MEM_AGENTS` and disjoint per-agent `user_id` namespaces (`agent:<id>:*` backed by `per_user` SQLite isolation) and restrict cross-agent sharing to read-only or `read_tier="abstract_only"`.
- **Remaining migration steps**: Mind Runtime retains its lightweight in-core `memory/` store and transitional `integrations/lce*.py` behind opt-in flags until Step P/3/4 parity and deprecation gates are formally executed. In all modes, Mind Runtime's core invariants remain unchanged: default install requires no vector database, retrieved memories are context candidates only (never write authority), and `facts/` remains Mind Runtime's factual authority.
