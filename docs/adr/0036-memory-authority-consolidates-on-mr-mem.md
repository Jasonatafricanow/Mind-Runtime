# ADR-0036: Memory authority consolidates on MR-Mem; standalone LCE becomes a research archive

- **Date:** 2026-12-05
- **Status:** Proposed (accepted when merged by the owner)
- **Would supersede:** ADR-0026 (optional LCE binding)
- **Would amend:** ADR-0023 and ADR-0024 (where Memory lives; the authority rules themselves stay)

## Context

Memory work is spread over three repositories:

| Repository | What it owns today | Signs of cross-repo cost (2026-12-05) |
|---|---|---|
| MR-Mem | Raw evidence (sole authority), Semantic Blocks, and since 2026-10-14 the ported LCE Path A / Thread layer (`src/mr_mem/lce/`: `line_graph`, `path_a`, `rejection`) | Upstream of the other two |
| LCE-Longitudinal-Cognition-Engine | Derived structure only: Line graph, Baselines, and the Path B discovery code (trajectory, convergence, surface, inspiration) that was not ported | Open PRs #38 (2026-09-28) and #50 (2026-10-01) fix Path A/B contracts that MR-Mem now owns its own copy of |
| Mind-Runtime | Its own canonical Memory store (`src/mind_runtime/memory/`, 22 files, ~3,700 lines; ADR-0022/0023/0024/0033) **and** an adapter to standalone LCE pinned at commit `5894a23`, lce-core 0.1.0 (`integrations/lce*.py`, ~1,800 lines; ADR-0026) **and** an MR-Mem client (`integrations/mr_mem_core*.py`) | Open PRs #28, #48, #53, #66 all move memory responsibility between these pieces |

LCE's own contract says raw evidence is the only authority and LCE owns no facts. It was built as a
separate repository so it could be shown to work without MR-Mem, which it did. After the port, two copies
of LCE drift independently, and Mind-Runtime binds the older one.

This was raised in a design review ("which boundaries would you cut if you had to halve the repos?").
The test applied: **a boundary is worth a repository when it follows data authority.** Agent-WorkBench
(task facts) and Statebar (current user state) pass: each owns facts nobody else owns, and neither needs
adapter code in the memory repositories. LCE and Mind-Runtime's memory layer fail: neither owns facts that MR-Mem does not.

## Decision

1. **MR-Mem is the single home of memory.** Raw evidence, Semantic Blocks, Line/Thread/Path A, and
   (after porting) Path B as an experimental module behind a flag. Package boundaries and an import rule
   inside MR-Mem replace the repository boundary: the LCE modules may read Semantic Blocks and may not
   write raw evidence.
2. **Standalone LCE becomes a research archive.** Its README points to MR-Mem for maintained code; its
   anti-leakage verification and failure records stay as the research evidence. PRs #38 and #50 are
   closed as superseded once Path B is ported. No new features land there.
3. **Mind-Runtime consumes memory through one read-only seam to MR-Mem.** The existing
   `MrMemClient` is that seam. Mind-Runtime keeps its own rules on top (Evidence/Observation admission,
   "retrieval is not authority", Scope checks, ACTIVE-only reads); it stops owning a second store and a
   second LCE binding.

The AGENTS.md boundaries do not change: model output is not self-authorizing, retrieval is not
authority, LCE cannot write canonical state, derived structure is rebuildable.

## Migration plan (each step is its own PR, nothing is deleted by this ADR)

| Step | Change | Gate before the next step |
|---|---|---|
| 0 | This ADR; freeze new features in `memory/` and `integrations/lce*.py` | Owner accepts |
| 1 | MR-Mem ports Path B (trajectory, convergence, surface, inspiration) as an experimental module | MR-Mem tests cover what `lce_inspiration.py` / `lce_projection.py` use today |
| 2 | Mind-Runtime replaces the ADR-0026 binding with MR-Mem reads; LCE README marked archived; LCE #38/#50 closed | Runtime-loop tests pass with LCE uninstalled |
| 3 | One-off, verified export of Mind-Runtime `memory.sqlite` into MR-Mem with stable ID mapping | Row-count and content-hash parity report; the old file is kept read-only as a backup |
| 4 | Remove `src/mind_runtime/memory/` storage and `integrations/lce*.py` | Two weeks of real use with no reads from the old store |

## Consequences

- One place to change memory contracts; the adapter PR triangle between the three repos goes away.
- Mind-Runtime can no longer run memory without MR-Mem. Acceptable: it already calls MR-Mem in the host path.
- The "LCE stands on its own" claim moves from a live repository to an archived, reproducible record.

## What would make this wrong

- A second consumer of LCE that is not MR-Mem appears (then LCE regains a reason to be a package).
- Mind-Runtime needs memory semantics MR-Mem cannot express (lifecycle states, structured Scope with
  agent fields). Step 3's parity report is where that would show up; if it does, MR-specific governance
  stays in Mind-Runtime as metadata over MR-Mem IDs, not as a second store.

## Lesson recorded

The repositories were split so each project could be explained on its own. For a system maintained by
one person, keeping cross-repo contracts in sync cost more than the modularity returned. Prefer package
boundaries inside one repository, and split only when a second consumer exists.
