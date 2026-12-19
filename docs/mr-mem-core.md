# Current MR-Mem Core Integration (`MR-Mem v0.4.4`)

This composition connects Mind Runtime to the standalone [`Jasonatafricanow/MR-Mem`](https://github.com/Jasonatafricanow/MR-Mem) service through its HTTP contract (`src/mind_runtime/integrations/mr_mem_core.py`) or in-process seam.
Verified core baseline pinned in `.github/workflows/quality.yml`: **`MR-Mem v0.4.4`** (`d95d221139eeeb64b3f782a561d005e3c0e0448e`).
It replaces neither Mind Runtime state authority (`facts/`, `state/`, `intents/`) nor MR-Mem's retrieval and compilation algorithms.

## Integration Modalities & Configuration

Mind Runtime remains a lightweight host baseline with zero mandatory vector-database dependencies. Retrieved memory items are **context candidates only** and never possess direct write authority over Mind Runtime canonical facts, state, or intents.

Two integration modalities are supported against `MR-Mem v0.4.4`:

1. **Inline Host-Driven Mode (`Stage 3–5` `<mr_mem_proposal>` / `SemanticDelta` admission)**:
   - Used when Mind Runtime's Body LLM emits structured `<mr_mem_proposal>` trailers alongside a conversational turn (`src/mind_runtime/integrations/truespan_inline_adapter.py`) or commits verified `SemanticDelta` candidates.
   - Runtime code strips the hidden trailer before user display, forwards raw messages + `inline_proposal` via `MrMemClient.truespan_add(...)`, and lets MR-Mem run deterministic set-bijection validation, lifecycle settlement, and `O(Δ)` indexing with zero extra compilation LLM calls on the fast path (degrading cleanly to incremental compilation on malformed proposals).
2. **Full-Managed `TrueSpan` HTTP Sidecar Mode (`MR_MEM_API_MODE=truespan_v41`)**:
   - Used when MR-Mem operates as a standalone sidecar service (`POST /v1/memory/{add,search,sleep}` and `/v1/memory/inspirations/{reserve,consume,release,dismiss}`).
   - Set `MR_MEM_CORE_ENABLED=true`, `MR_MEM_API_MODE=truespan_v41`, `MR_MEM_URL` to the service origin, `MR_USER_ID` (or per-agent namespaces) to the logical user/scope, and `MR_MEM_TOKEN_ENV` to the environment variable holding the bearer token (`MR_MEM_TIMEOUT_S` defaults to `30` in `http_server.py`; `MrMemClient.timeout` defaults to `120.0`).
   - Recommended default: keep `MR_MEM_TRUESPAN_DECISION_MODE=off` (also defaulted by `MultiAgentRuntimePool` and `MrMemClient` host wiring) to avoid >3s cross-network decision-gate retrieval timeouts and `mrBeginTurn` skip spikes; pre-compaction flushes pass `defer_compile=True` on `/v1/memory/add` so raw spans commit to SQLite WAL in milliseconds and become immediately recallable via `/v1/memory/session_search`.
   - **Canonical Host -> MR -> MR-Mem Exit (`:8881` -> `:8883`)**: External hosts should treat Mind-Runtime HTTP (`:8881`) as the sole canonical exit to MR-Mem instead of calling MR-Mem directly or pushing overlapping 40-message sliding windows:
     - `MR_TRUESPAN_INSPIRATION_ENABLED=1` (defaulted in `Dockerfile` and `mind-runtime-server` when `MR_MEM_API_MODE=truespan_v41`) activates `TrueSpanInlineMemoryEngine` (zero-LLM `<mr_mem_proposal>` fast path) together with `TrueSpanInspirationBackgroundWorker` (`tick_refresh_mode="queue_only"`).
     - `POST /v1/agents/{agent_id}/memory/write`: canonical explicit write exit (replaces direct host `mr_mem_write` / `<memory>` writes), constructing deterministic `inline_proposal` items so MR-Mem commits on the zero-LLM fast path (`compiler_llm_calls == 0`).
     - `POST /v1/agents/{agent_id}/memory/compact-flush`: canonical incremental pre-compaction flush exit backed by durable per-agent SQLite watermarks (`<agent_dir>/memory_watermarks.sqlite`), skipping turns already committed via `/v1/turns/commit` or prior flushes, forwarding only unseen turns with `defer_compile=True`, failing closed (HTTP 503) without advancing watermarks on transport errors, and registering `[COMPACTED_SPAN_WINDOW]` for automatic warm-layer recall.
     - `POST /v1/agents/{agent_id}/memory/search`, `POST /v1/agents/{agent_id}/memory/session-search`, `POST /v1/agents/{agent_id}/memory/sleep`, and `GET /v1/agents/{agent_id}/memory/watermarks`: canonical read, verbatim raw-span recall, sleep/inspiration consolidation, and watermark inspection exits with per-agent isolation and scoped bearer capability enforcement.
   - Keep legacy in-core memory writers (`MR_MEMORY_ENABLED`, `MR_LCE_ENABLED`, `MR_LCE_INSPIRATION_ENABLED`, `SEMANTIC_DELTA_V1_ENABLED`) off when running the external `MR-Mem` reader; the external reader and legacy writers remain mutually exclusive. Note that the legacy `temporary Thread -> accepted LCE Baseline` projection delete-and-swap window applies solely to the Gen-1 transitional `lce_projection.py` path; Gen-2 `truespan_v41` persists canonical `spans + semantic_blocks` with read-only isolated `stretches` derived tables and has no `Thread` delete-and-replace window.
   - If a `DecisionContext` configuration is supplied, `allowed_history_kinds` must explicitly include `memory.mr_mem_projection`; composition rejects a missing allowlist entry rather than silently dropping history. The production `SURFACE_V1` renderer carries admitted history to Body.

### Multi-Agent Scope Isolation (`MR_MEM_AGENTS`)

`MR-Mem v0.4.2` scopes `contradicts` dual-active reconciliation strictly to single-agent / single-tenant stores and does **not** provide multi-agent quorum consensus over a shared writable pool. When running `MultiAgentRuntimePool`:

- Use `MR_MEM_AGENTS` (comma-separated agent allowlist) to restrict which agents attach to MR-Mem, and assign each writing agent an isolated `user_id` / namespace (e.g., `agent:<id>:*`) backed by physically separate `per_user` SQLite stores.
- Cross-agent reads must use read-only tokens or `read_tier="abstract_only"` projections so one agent cannot silently overwrite or create false consensus in another agent's canonical memory.

### Programmatic Composition

```python
from mind_runtime.host.xiyue_adapter import default_adapter
from mind_runtime.integrations.mr_mem_core import MrMemClient

core = MrMemClient(
    "http://127.0.0.1:8882",
    user_id="agent:xiyue:default",
    api_mode="truespan_v41",
    compile_profile="companion",
)
adapter = default_adapter(user_id="agent:xiyue:default", mr_mem=core)

# Durable write (with optional inline_proposal from Body):
core.truespan_add(
    request_id="stable-batch-id",
    session_id="native-session-id",
    messages=[{"role": "user", "content": "Original source text", "timestamp": "2026-12-15T10:00:00Z"}],
)

# Full TrueSpan v0.4.4 search (semantic, bitemporal cutoff, or episodic time-window):
res = core.truespan_search(
    "Original source text",
    as_of="2026-12-15T12:00:00Z",
    include_spans=True,
    include_standing=True,
    overview_mode="auto",
)
window_res = core.truespan_search(
    "",
    time_from="2026-12-14",
    time_to="2026-12-15",
    include_spans=True,
    include_noop=True,
)
core.health()
assert adapter.memory is core
```

## `TrueSpan v0.4.4` Protocol Capabilities (`truespan_v41`)

`MrMemClient` (`src/mind_runtime/integrations/mr_mem_core.py`) implements the current `truespan_v41` contract (while preserving `api_mode="legacy"` for backward compatibility with `/add` and `/search`):

1. **Rich Query, Bitemporal Cutoff & Episodic Time-Window Replay (`truespan_search`)**:
   - Supports `as_of` bitemporal visibility cutoffs, `time_from` / `time_to` (including symmetric `YYYY-MM-DD` bounds) for empty-query chronological replay, `include_spans`, `include_noop` (strictly rejected unless `time_from` or `time_to` is provided), `filter_session_id`, `overview_mode` (`"auto" | "always" | "off"`), `include_standing`, `include_proposal_context`, `include_inspiration_piggyback`, and `compile_profile`.
2. **Host-Side 5-Edge Causal DAG Closure Protection (`_select_truespan_rows`)**:
   - TrueSpan emits `summaries` in chronological order (`N1 -> N_last`). `_select_truespan_rows` respects `abstained=True` (returning `[]`), ranks candidate blocks by `z_score` (plus optional `decision_prob` and relative-time recency tie-break), performs bidirectional BFS across all 5 causal/state edges (`updates`, `updated_by`, `after`, `continued_by`, `conflict_with`) up to `top_k` so host truncation never severs multi-turn cause/effect or supersession chains, appends `[CONFLICT_WITH: ...]` markers on dual-active conflicts, and restores chronological order for LLM readability.
3. **Physical Forget Sealing & On-Demand `[FORGET]` Tombstones**:
   - Under `truespan_v41`, `forgets` marks user source spans and adjacent assistant echoes `is_sealed = 1` so sealed spans are physically excluded across normal retrieval, `raw_fallback_z`, and time-window replay (`include_noop=True` never surfaces sealed spans). When a query targets a sealed forget topic, MR-Mem returns zero-verbatim third-person `[FORGET]` tombstones (`spans: []`).
   - Context references returned to `HistoricalContextPort` remain explicitly scoped **result locators**, not self-authorizing raw Evidence. A broken enabled core fails the turn's history read fail-closed (`MrMemUnavailable`); it is never silently downgraded to empty memory.
4. **Proactive Inspiration Narrow Contract (`TrueSpanInspirationPort`)**:
   - `src/mind_runtime/integrations/truespan_inspiration.py` defines transport-agnostic `TrueSpanInspirationPort` (`HttpTrueSpanInspirationPort` and `InProcessTrueSpanInspirationPort`) and `TrueSpanInspirationBackgroundWorker` (zero `lce-core` dependency; default `MR_TRUESPAN_INSPIRATION_ENABLED` off and `tick_refresh_mode="queue_only"` with 0 LLM calls on routine ticks).
   - Follows **Opportunity ≠ Permission**: inspiration material is reserved only after `IntentEngine(minimum_initiative)` and `DeterministicActionPolicy(ALLOW)` authorize proactive contact.
   - Atomic `wake_id` lease lifecycle: `reserve_inspiration` (`POST /v1/memory/inspirations/reserve`) -> pre-delivery atomic H1 support verification (`verify_for_delivery` via `verify_only=True`, aborting outbound send if concurrent `forgets`/`updates` flipped the material to `INVALIDATED_BY_SUPPORT`) -> `consume_inspiration_for_wake` (`COMMIT`) or `release_inspiration_for_wake` (`REJECT/ABORT`), with timeout reclamation and idempotent replay across restarts.
   - **24-hour post-delivery rebuttal negative ledger**: after a proactive inspiration is consumed, the next user turn within the follow-up window receives a compact rebuttal hint (`build_proactive_inspiration_dismiss_hint`). If the user rejects the inference, `<mr_mem_proposal>` carries `dismissed_inspiration_ids` and Mind Runtime calls `dismiss_inspiration` (`CONSUMED -> DISMISSED`), permanently blacklisting the underlying `pair_sig` in MR-Mem without mutating canonical `facts/`.
5. **Administrative Operations**:
   - `POST /admin/flush` (legacy mode) is instance-wide; `core.flush()` refuses unless `exclusive_instance=True` or `MR_MEM_EXCLUSIVE_INSTANCE=true`.
   - `core.purge(session_id=..., record_ids=...)` invokes `/admin/purge` with the dedicated admin token (`admin_token_env`) for cascading erasure bound to `user_id`.
   - `core.truespan_sleep(...)` triggers `/v1/memory/sleep` zero-LLM consolidation and optional inspiration discovery.

## Optional Hermes Durable-History Delivery (Legacy `/add` Journal Path)

For gateways still using the legacy Hermes durable-history hook (`xiyue/apply_core_memory_patch.py`):

```text
python xiyue/apply_core_memory_patch.py --check --gateway-run-py <gateway/run.py>
python xiyue/apply_core_memory_patch.py --apply --gateway-run-py <gateway/run.py>
```

Enable `MR_MEM_NATIVE_HTTP_ENABLED=true` and provide:

- `MR_MEM_NATIVE_JOURNAL`: absolute path of a dedicated metadata SQLite journal;
- `MR_MEM_NATIVE_BASELINE`: explicit nonnegative native message-ID cutoff excluding already processed history (`0` permits a full backfill).

Before MR reads, the hook verifies enrolled sessions against registered source fingerprints; only after a successful MR commit does it ship unseen rows above the baseline. Pending batches are frozen before HTTP and replayed idempotently after lost receipts or restarts.

Note on this legacy Hermes journal adapter: unlike `truespan_v41`'s `forgets` sealing and `/v1/memory/purge`, the legacy `/add` delivery journal itself does not execute automatic edit/delete reconciliation; if an already enrolled native row is edited, deleted, or hidden in the host SQLite DB, the hook deliberately **blocks the next history read** with `NativeSourceChanged` until explicit reconciliation is performed.

## Verification

- `tests/host/test_mr_mem_core.py` and `tests/host/test_mr_mem_core_history.py`: HTTP receipt validation, `truespan_v41` `time_from / time_to / include_noop` passthrough, `_select_truespan_rows` 5-edge DAG closure, `abstained` handling, budgets, and transport failure fail-closed behavior.
- `tests/host/test_mr_mem_delivery.py`: incremental-only Hermes delivery, lost receipts, and `NativeSourceChanged` source-change blocking.
- `tests/host/test_truespan_inline_proposal_adapter.py`: `<mr_mem_proposal>` stripping, piggyback static prefix, and rebuttal dismissal hints.
- `tests/host/test_truespan_proactive_inspiration_e2e.py`: `TrueSpanInspirationPort` atomic lease lifecycle, restart recovery, and `CONSUMED -> DISMISSED` negative-ledger round-trip.
- `tests/host/test_truespan_v043_race_interlock.py`: `reserve_next -> concurrent forgets/updates -> consume_for_wake` atomic H1 delivery interlock across proactive wake and `pre_turn` piggyback paths.
- `tests/host/test_truespan_readout_and_compaction_handshake.py`: full TrueSpan readout preservation, `abstained=True` tombstone gating, `defer_compile=True` compaction handshake, and verbatim `session_search` recall.
- `tests/host/test_canonical_mrmem_exit_and_inline_switch.py`: paired real MR-Mem HTTP E2E tests for `MR_TRUESPAN_INSPIRATION_ENABLED=1` zero-LLM inline turn commits, canonical `/memory/write` (`mr_mem_write` / `<memory>`), durable watermark `/memory/compact-flush` across restarts, fail-closed barrier, and scoped agent isolation.
- `xiyue/tests/test_current_mr_mem_core.py`: paired real `MR-Mem v0.4.4` core and HTTP server end-to-end checks without external model calls or private data.
