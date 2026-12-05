# ADR-0036: Memory authority consolidates on MR-Mem; standalone LCE becomes a research archive

- **Date:** 2026-12-05
- **Status:** Proposed (accepted when merged by the owner)
- **Would supersede:** ADR-0026 (optional LCE binding), once step 4 lands
- **Would amend:** ADR-0023, ADR-0024, ADR-0028, ADR-0033 (where memory is stored and read; the
  authority rules themselves stay) and the AGENTS.md line "LCE remains optional"

## Context

### Where memory lives today

| Repository | What it owns (checked 2026-12-05) |
|---|---|
| MR-Mem | Raw evidence (sole authority), Semantic Blocks, and since 2026-10-14 a **redesigned** LCE Path A / Thread layer (`src/mr_mem/lce/`). MR-Mem itself still depends on standalone LCE: the `lce` extra pins `lce-core @ 5228475`, and `integrations/lce_path_a.py` uses it. It also ships a WorkBench host adapter (`integrations/workbench_host.py`). |
| LCE-Longitudinal-Cognition-Engine | Derived structure only: Line graph, Baselines, Path B discovery (trajectory, convergence, surface, inspiration). Open PRs #38 and #50 fix Path A/B contracts. |
| Mind-Runtime | (a) Its own canonical Memory store, `src/mind_runtime/memory/` (ADR-0022/0023/0024/0033). (b) Fact authority in `src/mind_runtime/facts/` (FactIngestService). (c) A standalone-LCE binding, `integrations/lce*.py` (ADR-0026), pinned in CI at `f6a4bc8` (ADR-0026 addendum; originally `5894a23`). (d) Two MR-Mem bindings: the HTTP `MrMemClient` (`integrations/mr_mem_core*.py`, used read **and** write: `add()`/`flush()` are called from `mr_mem_delivery.py`) and an in-process seam in `xiyue/semantic_delta_gateway.py`, made exclusive by a flag in `xiyue/mr_seam.py`. |

### Root cause

MR-Mem's memory package was extracted from Mind-Runtime, and the original was left in place. LCE was
then kept as a third repository so it could be shown to work without MR-Mem (it did). The result is a
fork in two places: two memory stores, and two LCE implementations that drift independently, with
Mind-Runtime bound to the older one.

### Cost evidence

- Four open Mind-Runtime PRs (#28, #48, #53, #66) and two LCE PRs (#38, #50) move memory responsibility
  between these pieces instead of adding behavior.
- Three LCE pins exist at once (`5228475` in MR-Mem, `5894a23` and `f6a4bc8` in Mind-Runtime docs/CI).
- Every memory contract change needs a matching change in up to three repositories and their adapters.

### The test applied

A design review asked which boundaries would be cut if the repositories had to be halved. The test:
**a boundary is worth a repository when it follows data authority.** Agent-WorkBench (task facts) owns
facts nobody else owns and talks to memory through a host adapter. LCE fails: by its own contract it owns
no facts. Mind-Runtime's memory **store** fails as a second copy of storage. Mind-Runtime's **governance**
does not fail: Evidence admission, `facts/` and CommittedMemory rules are Mind-Runtime decisions that
MR-Mem never sees. That part stays.

## Decision

1. **MR-Mem is the single home of memory storage and derived structure.** Raw evidence, Semantic
   Blocks, Line/Thread/Path A, and (after porting) Path B as an experimental module behind a flag. An
   import rule inside MR-Mem replaces the repository boundary: LCE modules may read Semantic Blocks and
   may not write raw evidence.
2. **Standalone LCE becomes a research archive.** Its README points to MR-Mem; its anti-leakage
   verification and failure records stay as research evidence. No new features land there.
3. **Mind-Runtime keeps governance and stops owning storage.** `facts/` stays the factual authority.
   Admission rules (Evidence/Observation, "retrieval is not authority", Scope checks, ACTIVE-only reads)
   stay in Mind-Runtime and are stored as metadata keyed by MR-Mem `memory_id`. Mind-Runtime talks to
   MR-Mem through **one** seam (read and write), not two.

The AGENTS.md boundaries do not change: model output is not self-authorizing, retrieval is not
authority, LCE cannot write canonical state, derived structure is rebuildable.

## Prerequisite (step P, before anything is removed)

The current HTTP seam cannot carry Mind-Runtime's semantics: it has no Scope (USER scope is hardcoded),
no get-by-id, and no lifecycle field. ADR-0024 Stage B therefore cannot run against it. Step P extends
the MR-Mem API with Scope, get-by-id and lifecycle (including MR-Mem's `INVALIDATED`), and picks one of
the two MR-Mem bindings as the only one.

## Migration plan (each step is its own PR; nothing is deleted by this ADR)

| Step | Change | Gate before the next step | Rollback |
|---|---|---|---|
| 0 | This ADR; freeze new features in `memory/` storage and `integrations/lce*.py` | Owner accepts | Revert the ADR |
| P | MR-Mem seam gets Scope, get-by-id, lifecycle; one MR-Mem binding chosen | ADR-0024 Stage B tests pass against MR-Mem | Seam is additive; old callers unchanged |
| 1 | MR-Mem ports Path B as an experimental module; then MR-Mem drops its own `lce` extra and `integrations/lce_path_a.py` | MR-Mem tests cover what `lce_inspiration.py` / `lce_projection.py` use today; MR-Mem installs with no `lce-core` | Re-add the extra |
| 2 | Mind-Runtime replaces the ADR-0026 read path: `memory/retrieval_composition.py` (`open_lce_read_binding`), `shadow/runtime_loop.py` (LCE compiler and inspiration wiring) and `host/xiyue_adapter.py` read Baselines/inspiration from MR-Mem | Runtime-loop tests pass with Baselines served by MR-Mem (not merely "LCE uninstalled", which already passes today because the binding is optional) | Flag back to the ADR-0026 binding |
| 3 | Rebuild memory in a **fresh** MR-Mem database from raw sources, as the Hot-Start frozen invariant requires (`docs/architecture/MR_HOT_START_SOURCE_CURATION_FROZEN_INVARIANT.md`); no copy of `memory.sqlite` rows | Per-field parity report against the old store. `memory_id` uses the same `mr-memory-v1` recipe on both sides, so IDs are expected to be **equal**, not mapped; lifecycle is compared state by state, with `INVALIDATED` reported separately | Old store kept read-only and still wired behind a flag |
| 4 | Remove `memory/` **storage** modules and `integrations/lce*.py`. Non-storage modules that the pipeline imports (`memory.pending`, `memory.threading` from `pipeline/orchestrator.py`; `memory.retrieval` from `mr_mem_core_history.py`) move or stay | An import-graph check shows no import of the removed modules; a read counter on the old store shows zero reads for two weeks of real use | Restore from the step-4 PR revert |
| 5 | LCE README marked archived; LCE #38 and #50 closed **after** each defect they fix is confirmed covered (or not applicable) in MR-Mem | Checklist in the closing comment | Reopen |

## Consequences

- One place to change memory storage contracts; the adapter PR triangle goes away.
- Mind-Runtime memory depends on a running MR-Mem service. The MR-Mem flags are off by default and CI
  does not start MR-Mem today; CI must start it (or use the in-process binding) before step 2.
- Mind-Runtime still owns its governance code and `facts/`; it is smaller, not empty.
- The "LCE stands on its own" claim moves from a live repository to an archived, reproducible record.

## What would make this wrong

- A second consumer of LCE that is not MR-Mem appears (then LCE regains a reason to be a package).
- Step P shows MR-Mem cannot carry Scope or lifecycle without importing Mind-Runtime's governance. Then
  the seam is wrong, and the store split is a symptom of a missing contract, not of too many repositories.
- Step 3 parity fails on fields that only Mind-Runtime can compute; those stay as Mind-Runtime metadata
  over MR-Mem IDs, not as a second store.

## Review record

Round 1 (independent reviewer, 2026-12-05) rejected the first draft. Its findings are in this version:
wrong LCE pin; `MrMemClient` is not read-only; a second MR-Mem binding was missing; `facts/` remains
the factual authority; the HTTP seam lacks Scope/get-by-id/lifecycle (now step P); step 2's gate already
passed; step 3 conflicted with the Hot-Start frozen invariant and wrongly assumed ID mapping; step 4
would have deleted modules the pipeline imports; MR-Mem itself still depends on standalone LCE; no
rollback per step; PRs #38/#50 closed without checking coverage.

## Lesson recorded

The repositories were split so each project could be explained on its own, and an extraction left the
original in place. For a system maintained by one person, keeping cross-repo contracts in sync cost more
than the modularity returned. Split by data authority, delete the original when extracting, and prefer
package boundaries inside one repository until a second consumer exists.
