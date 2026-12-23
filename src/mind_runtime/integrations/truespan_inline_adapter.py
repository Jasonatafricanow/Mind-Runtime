"""ADR-0036 TrueSpan v4.3 inline-proposal host memory adapter (pre-turn + post-turn).

Zero-dependency guarantee:
- Works over HTTP via ``MrMemClient`` even when ``mr-mem`` is not installed in the environment.
- In-process ``TrueSpanV41Service`` imports happen lazily inside ``from_in_process()``.
- Aligns with ``HostMemoryEngine`` lifecycle (bound ``user_id``/``Scope``, ``close()``,
  context-manager protocol) while keeping Body's ``<mr_mem_proposal>`` and ``<mr_ir>``
  internal tags 100% hidden from end users and raw stored spans.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from mind_runtime.contracts import Scope, ScopeDomain
from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.semantic_ir.parser import extract_body_ir

_logger = logging.getLogger("mind_runtime.integrations.truespan_inline_adapter")

_PROPOSAL_TAG_RE = re.compile(
    r"<mr_mem_proposal>\s*(.*?)\s*</mr_mem_proposal>",
    re.DOTALL | re.IGNORECASE,
)
_UNCLOSED_OPEN_TAG_RE = re.compile(r"<mr_mem_proposal\b[\s\S]*$", re.IGNORECASE)
_STRAY_CLOSE_TAG_RE = re.compile(r"</mr_mem_proposal>", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*([\s\S]*?)\s*```\s*$", re.IGNORECASE)
_STATIC_PREFIX_MARKER = "<!-- MR_MEM_BODY_PROPOSAL_STATIC_PREFIX_END -->"

COMPACTED_SPAN_WINDOW_RE = re.compile(
    r'\[COMPACTED_SPAN_WINDOW\s+'
    r'session="(?P<session>[^"]*)"\s+'
    r'time="(?P<time_from>[^"]*?)\.\.(?P<time_to>[^"]*?)"\s+'
    r'msg_range="(?P<msg_from>[^"]*?)\.\.(?P<msg_to>[^"]*?)"\]'
)

_NEAR_TERM_BACKREF_RE = re.compile(
    r"(?:刚才|刚刚|上面|前面(?:说|提|聊|给|写|发|跑|那)|先前|方才|原话|逐字|原文|"
    r"几点(?:之)?前|刚折|刚聊|"
    r"那个(?:命令|参数|报错|路径|配置|脚本|链接|数字|名字|口令|方案|指令|原话|选项)|"
    r"之前(?:那个|说的|提到的|发给)|"
    r"\b(?:earlier|just\s+now|just\s+said|above|previous(?:ly)?|verbatim|"
    r"exact\s+(?:words?|command|flag|flags|error|quote|param|params|parameter|parameters)|"
    r"that\s+(?:command|flag|param|parameter|error|script|snippet)|"
    r"what\s+did\s+(?:i|we|you)\s+say)\b)",
    re.IGNORECASE,
)

DEFAULT_WARM_SESSION_MAX_CHARS: int = 2400
DEFAULT_COMPACT_KEEP_HOT_TURNS: int = 4
MIN_COMPACT_KEEP_HOT_TURNS: int = 2


_EXPLICIT_STANDING_KINDS = frozenset(
    {"standing", "long_term", "long-term", "rule", "preference", "boundary", "长期"}
)
_OCCURRED_AT_HINT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EXPLICIT_WRITE_MAX_SOURCE_CHARS = 600


def render_warm_session_context(warm_windows: Sequence[Mapping[str, Any]]) -> str:
    """Render warm-layer verbatim session turns into a `[WARM_SESSION_CONTEXT]` block."""
    if not warm_windows:
        return ""
    warm_lines: list[str] = ["[WARM_SESSION_CONTEXT]"]
    for win in warm_windows:
        if not isinstance(win, Mapping):
            continue
        wsess = str(win.get("session_id") or "").strip()
        mrange = win.get("msg_range")
        m_str = (
            f"{mrange[0]}..{mrange[1]}"
            if isinstance(mrange, (list, tuple)) and len(mrange) == 2
            else ""
        )
        trange = win.get("time_range")
        t_str = (
            f"{trange[0]}..{trange[1]}"
            if isinstance(trange, (list, tuple)) and len(trange) == 2
            else ""
        )
        hdr_parts = [p for p in (f"session={wsess}" if wsess else "", m_str, t_str) if p]
        if hdr_parts:
            warm_lines.append(f"({', '.join(hdr_parts)})")
        for turn in win.get("turns") or ():
            if not isinstance(turn, Mapping):
                continue
            mid = str(turn.get("msg_id") or "").strip()
            spk = str(turn.get("speaker") or turn.get("role") or "").strip()
            txt = str(turn.get("text") or "").strip()
            if txt:
                prefix = f"[{mid}] {spk}: " if mid else f"{spk}: "
                warm_lines.append(prefix + txt)
    return "\n".join(warm_lines) if len(warm_lines) > 1 else ""


@dataclass(frozen=True, slots=True)
class ExplicitMemoryEntry:
    """One host-confirmed explicit memory entry (e.g. from `mr_mem_write` or `<memory>`)."""

    text: str
    standing: bool = False
    kind: str = ""
    facets: tuple[str, ...] = ()
    occurred_at_hint: str | None = None
    source_message: str | None = None
    action: str = "new"
    target_id: str | None = None


@dataclass(frozen=True, slots=True)
class TrueSpanExplicitWriteReceipt:
    """Commit receipt for canonical explicit memory writes via MR-Mem inline fast path."""

    status: str
    request_id: str
    session_id: str
    written_count: int
    admission_path: str
    compiler_used: str
    compiler_llm_calls: int
    idempotent_hit: bool
    window_id: str
    window_sha256: str
    touched_ids: tuple[str, ...]
    fallback_reason: str | None = None
    repaired_block_ids: tuple[str, ...] = ()


def build_explicit_write_payload(
    entries: Sequence[ExplicitMemoryEntry],
    *,
    session_id: str,
    occurred_at: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Build `(messages, inline_proposal)` for zero-LLM explicit memory ingestion."""
    eff_dt = (occurred_at or datetime.now(UTC)).astimezone(UTC)
    messages: list[dict[str, Any]] = []
    proposal_items: list[dict[str, Any]] = []

    for idx, entry in enumerate(entries):
        clean_text = " ".join(
            extract_body_ir(strip_body_inline_proposal(entry.text).clean_reply).prose.split()
        ).strip()
        if not clean_text:
            continue
        action = (entry.action or "new").strip().lower()
        if action not in {"new", "updates", "contradicts", "forgets"}:
            raise ValueError(
                f"Unsupported explicit write action {entry.action!r}; "
                "expected new|updates|contradicts|forgets"
            )
        raw_src = (
            " ".join(
                extract_body_ir(
                    strip_body_inline_proposal(entry.source_message).clean_reply
                ).prose.split()
            ).strip()
            if isinstance(entry.source_message, str) and entry.source_message.strip()
            else ""
        )
        msg_content = (
            raw_src[:_EXPLICIT_WRITE_MAX_SOURCE_CHARS].strip()
            if raw_src
            else clean_text[:_EXPLICIT_WRITE_MAX_SOURCE_CHARS].strip()
        )
        msg_ts = (eff_dt + timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
        msg_idx = len(messages)
        messages.append(
            {
                "role": "user",
                "speaker": "User",
                "content": msg_content,
                "timestamp": msg_ts,
                "session_id": session_id,
            }
        )
        eff_standing = bool(entry.standing) or (
            (entry.kind or "").strip().lower() in _EXPLICIT_STANDING_KINDS
        )
        p_item: dict[str, Any] = {
            "action": action,
            "anchors": [f"msg:{msg_idx}"],
            "text": clean_text,
            "standing": eff_standing,
        }
        clean_facets = [f.strip() for f in entry.facets if isinstance(f, str) and f.strip()][:6]
        if clean_facets:
            p_item["facets"] = clean_facets
        if (
            isinstance(entry.occurred_at_hint, str)
            and _OCCURRED_AT_HINT_RE.match(entry.occurred_at_hint.strip())
        ):
            p_item["occurred_at_hint"] = entry.occurred_at_hint.strip()
        if isinstance(entry.target_id, str) and entry.target_id.strip():
            p_item["target_id"] = entry.target_id.strip().upper()
        proposal_items.append(p_item)

    if not messages or not proposal_items:
        raise ValueError("explicit memory write requires at least one nonempty entry")
    return messages, {"v": 1, "items": proposal_items}


@dataclass(frozen=True, slots=True)
class CompactedSpanWindow:
    """Machine-readable anchor for a compacted span interval persisted in MR-Mem."""

    session_id: str
    time_from: str = ""
    time_to: str = ""
    msg_from: str = ""
    msg_to: str = ""
    window_id: str = ""
    window_sha256: str = ""

    def format_header(self) -> str:
        return (
            f'[COMPACTED_SPAN_WINDOW session="{self.session_id}" '
            f'time="{self.time_from}..{self.time_to}" '
            f'msg_range="{self.msg_from}..{self.msg_to}"]'
        )


@dataclass(frozen=True, slots=True)
class CompactionHandshakeResult:
    """Outcome of a flush-barrier hot-to-cold compaction handshake."""

    compacted: bool
    deferred: bool
    reason: str
    kept_messages: tuple[dict[str, Any], ...]
    compacted_summary: str | None = None
    window: CompactedSpanWindow | None = None
    flushed_count: int = 0
    error: str | None = None


def parse_compacted_span_windows(text: str) -> tuple[CompactedSpanWindow, ...]:
    """Extract all ``[COMPACTED_SPAN_WINDOW ...]`` anchor headers embedded in text."""
    if not isinstance(text, str) or "[COMPACTED_SPAN_WINDOW" not in text:
        return ()
    found: list[CompactedSpanWindow] = []
    for m in COMPACTED_SPAN_WINDOW_RE.finditer(text):
        found.append(
            CompactedSpanWindow(
                session_id=m.group("session").strip(),
                time_from=m.group("time_from").strip(),
                time_to=m.group("time_to").strip(),
                msg_from=m.group("msg_from").strip(),
                msg_to=m.group("msg_to").strip(),
            )
        )
    return tuple(found)


def format_compacted_summary(summary_body: str, window: CompactedSpanWindow) -> str:
    """Stamp a compacted summary with its machine-readable ``[COMPACTED_SPAN_WINDOW]`` line."""
    header = window.format_header()
    hint = (
        "（提示：若折叠摘要缺失逐字细节、具体参数或原话措辞，"
        "可直接按上述坐标调用 memory_session_search 展开原话。）"
    )
    body = (summary_body or "").strip()
    if body:
        return f"{header}\n{hint}\n{body}"
    return f"{header}\n{hint}"


def detect_near_term_backref(user_message: str) -> bool:
    """Return True when the user message contains a near-term back-reference cue."""
    if not isinstance(user_message, str) or not user_message.strip():
        return False
    return bool(_NEAR_TERM_BACKREF_RE.search(user_message))


def _message_text(msg: Mapping[str, Any]) -> str:
    raw = msg.get("content")
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list):
        parts = [
            str(p.get("text") or "")
            for p in raw
            if isinstance(p, Mapping) and p.get("type") == "text" and isinstance(p.get("text"), str)
        ]
        return "\n".join(parts).strip()
    return str(raw or "").strip()


def _normalize_iso_ts(raw: Any, fallback: datetime) -> str:
    if isinstance(raw, datetime):
        return raw.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        secs = float(raw) / 1000.0 if abs(float(raw)) > 1e11 else float(raw)
        return datetime.fromtimestamp(secs, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return fallback.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _turn_fingerprint(role: str, content: str) -> str:
    norm = f"{role.strip().lower()}\x00{' '.join(content.split())}"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def _default_compaction_summary(messages: Sequence[Mapping[str, Any]]) -> str:
    lines: list[str] = []
    for msg in messages:
        role = str(msg.get("role") or "user").strip()
        txt = " ".join(_message_text(msg).split())
        if not txt:
            continue
        snippet = txt if len(txt) <= 80 else (txt[:79].rstrip() + "…")
        lines.append(f"- {role}: {snippet}")
    return "\n".join(lines[:12]) if lines else "（已折叠历史对话摘要）"


@dataclass(frozen=True, slots=True)
class StrippedInlineProposal:
    """Result of stripping hidden ``<mr_mem_proposal>`` tags from raw Body output."""

    clean_reply: str
    proposal: dict[str, Any] | None
    present: bool
    parse_error: str | None = None


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _reject_non_json_constant(token: str) -> Any:
    raise ValueError(f"non-JSON constant: {token!r}")


def strip_body_inline_proposal(raw_reply: str) -> StrippedInlineProposal:
    """Extract and strip ``<mr_mem_proposal>`` tags with zero-dependency fallback."""
    try:
        from mr_mem_aml.truespan.body_proposal import extract_and_strip_body_proposal

        extracted = extract_and_strip_body_proposal(raw_reply)
        return StrippedInlineProposal(
            clean_reply=extracted.clean_reply,
            proposal=extracted.proposal_dict,
            present=extracted.present,
            parse_error=extracted.parse_error,
        )
    except ImportError:
        pass

    text = raw_reply if isinstance(raw_reply, str) else str(raw_reply or "")
    matches = list(_PROPOSAL_TAG_RE.finditer(text))
    if matches:
        last_payload = matches[-1].group(1).strip()
        cleaned = _PROPOSAL_TAG_RE.sub("", text)
        cleaned = _UNCLOSED_OPEN_TAG_RE.sub("", cleaned)
        cleaned = _STRAY_CLOSE_TAG_RE.sub("", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
        fence = _JSON_FENCE_RE.match(last_payload)
        raw_json = fence.group(1).strip() if fence else last_payload
        try:
            parsed = json.loads(
                raw_json,
                object_pairs_hook=_reject_duplicate_keys,
                parse_constant=_reject_non_json_constant,
            )
            if not isinstance(parsed, dict):
                raise ValueError("inline_proposal JSON root must be an object")
            return StrippedInlineProposal(
                clean_reply=cleaned,
                proposal=parsed,
                present=True,
                parse_error=None,
            )
        except (ValueError, RecursionError) as exc:
            return StrippedInlineProposal(
                clean_reply=cleaned,
                proposal=None,
                present=True,
                parse_error=str(exc),
            )

    if _UNCLOSED_OPEN_TAG_RE.search(text):
        cleaned = _UNCLOSED_OPEN_TAG_RE.sub("", text)
        cleaned = _STRAY_CLOSE_TAG_RE.sub("", cleaned).rstrip()
        return StrippedInlineProposal(
            clean_reply=cleaned,
            proposal=None,
            present=True,
            parse_error="unclosed_proposal_tag",
        )

    if _STRAY_CLOSE_TAG_RE.search(text):
        cleaned = _STRAY_CLOSE_TAG_RE.sub("", text).rstrip()
        return StrippedInlineProposal(
            clean_reply=cleaned,
            proposal=None,
            present=True,
            parse_error="stray_close_proposal_tag",
        )

    return StrippedInlineProposal(
        clean_reply=text,
        proposal=None,
        present=False,
        parse_error=None,
    )


def build_proactive_inspiration_dismiss_hint(material_id: str) -> str:
    """Single-line (<= 35 tok) rebuttal instruction for the turn after a proactive inspiration."""
    clean_id = (material_id or "").strip()
    if not clean_id:
        return ""
    return (
        f'否定上轮推演时在<mr_mem_proposal>填"dismissed_inspiration_ids":["{clean_id}"]'
    )


def _split_static_prefix(instruction: str) -> tuple[str, str]:
    if _STATIC_PREFIX_MARKER in instruction:
        head, tail = instruction.split(_STATIC_PREFIX_MARKER, 1)
        return head + _STATIC_PREFIX_MARKER, tail.lstrip("\n")
    return instruction, ""


def _build_local_fallback_instruction(
    compile_profile: str,
    open_frontier: tuple[dict[str, Any], ...],
    wakeup_candidates: tuple[dict[str, Any], ...],
    canonical_facets: tuple[str, ...],
) -> str:
    """Compact fallback piggyback instruction when an older remote server omits it."""
    prof = "work" if compile_profile.strip().lower() == "work" else "companion"
    lines = [
        f"[MR-Mem Proposal|{prof}]",
        "Append hidden trailer after reply (stripped; never mention):",
        '<mr_mem_proposal>{"v":1,"items":[{"action":"new|extend|updates|contradicts|'
        'forgets|noop","target_id":"N<k>","anchors":["user"],"text":"..."}]}</mr_mem_proposal>',
        "Rules: user lang; keep entities/files/symbols; NO raw numbers/dates in text; "
        "extend=OPEN_FRONTIER N<k>; updates!=contradicts; "
        "forgets=prior N<k> (SELF only if same-turn); "
        "standing=true only for durable health/diet/boundary/work rules (false=episodic); "
        "noop=all-green/ack only.",
        _STATIC_PREFIX_MARKER,
    ]
    if open_frontier:
        lines.append("OPEN_FRONTIER:")
        for item in open_frontier[:3]:
            gid = str(item.get("global_id") or "").strip()
            txt = str(item.get("text") or "").strip()[:48]
            if gid or txt:
                lines.append(f"- {gid}: {txt}" if gid else f"- {txt}")
    if wakeup_candidates:
        lines.append("AWAKENED:")
        for item in wakeup_candidates[:5]:
            gid = str(item.get("global_id") or "").strip()
            txt = str(item.get("text") or "").strip()[:48]
            if gid or txt:
                lines.append(f"- {gid}: {txt}" if gid else f"- {txt}")
    if canonical_facets:
        lines.append("FACETS: " + ", ".join(canonical_facets[:6]))
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class TrueSpanTurnContext:
    """Pre-turn memory readout + inline-proposal context injected into Body."""

    user_id: str
    session_id: str
    compile_profile: str
    next_msg_idx: int
    open_frontier: tuple[dict[str, Any], ...]
    wakeup_candidates: tuple[dict[str, Any], ...]
    canonical_facets: tuple[str, ...]
    summaries: tuple[dict[str, Any], ...]
    spans: tuple[dict[str, Any], ...]
    conflict_pairs: tuple[tuple[str, str], ...]
    body_piggyback_instruction: str
    body_piggyback_static_prefix: str
    body_piggyback_dynamic_tail: str
    inspiration_piggyback: dict[str, str] | None = None
    standing_blocks: tuple[dict[str, Any], ...] = ()
    forget_tombstones: tuple[dict[str, Any], ...] = ()
    macro_overview: dict[str, Any] | None = None
    abstained: bool = False
    warm_session_windows: tuple[dict[str, Any], ...] = ()
    compacted_windows: tuple[CompactedSpanWindow, ...] = ()
    raw_search: Mapping[str, Any] | None = None

    def render_body_context(self, *, include_history_spans: bool = True) -> str:
        """Render partitioned readout sections + warm session context + inline proposal trailer."""
        blocks: list[str] = []

        # 1. [STANDING] (suppressed when abstained=True)
        if not self.abstained and self.standing_blocks:
            st_lines: list[str] = ["[STANDING]"]
            for st in self.standing_blocks:
                gid = str(st.get("global_id") or "").strip()
                txt = str(st.get("text") or "").strip()
                if not txt:
                    continue
                if txt.startswith("[STANDING]"):
                    txt = txt[len("[STANDING]") :].strip()
                row = f"- ({gid}) {txt}" if gid else f"- {txt}"
                quotes = st.get("spans") or ()
                if isinstance(quotes, (list, tuple)) and quotes:
                    q_parts = [
                        f"{q.get('speaker', 'User')}: {q.get('full_text', '')}".strip()
                        for q in quotes
                        if isinstance(q, Mapping) and str(q.get("full_text") or "").strip()
                    ]
                    if q_parts:
                        row = f"{row} ({' | '.join(q_parts)})"
                st_lines.append(row)
            if len(st_lines) > 1:
                blocks.append("\n".join(st_lines))

        # 2. [FORGET] tombstones (ALWAYS preserved when non-empty, including abstained=True!)
        if self.forget_tombstones:
            fg_lines: list[str] = ["[FORGET]"]
            for ft in self.forget_tombstones:
                gid = str(ft.get("global_id") or "").strip()
                txt = str(ft.get("text") or "").strip()
                if not txt:
                    continue
                if txt.startswith("[FORGET]"):
                    txt = txt[len("[FORGET]") :].strip()
                fg_lines.append(f"- ({gid}) {txt}" if gid else f"- {txt}")
            if len(fg_lines) > 1:
                blocks.append("\n".join(fg_lines))

        # 3. [MACRO_OVERVIEW] (suppressed when abstained=True)
        if not self.abstained and isinstance(self.macro_overview, Mapping):
            rendered_macro = str(self.macro_overview.get("rendered_text") or "").strip()
            if not rendered_macro:
                tl = self.macro_overview.get("timeline") or ()
                tl_lines = [
                    f"- [{ml.get('timestamp', '')}] {ml.get('text', '')}".strip()
                    for ml in tl
                    if isinstance(ml, Mapping) and str(ml.get("text") or "").strip()
                ]
                rendered_macro = "\n".join(tl_lines)
            if rendered_macro:
                blocks.append(f"[MACRO_OVERVIEW]\n{rendered_macro}")

        # 4. [HISTORY] (suppressed when abstained=True)
        if not self.abstained and include_history_spans and (self.summaries or self.spans):
            hist_lines: list[str] = ["[HISTORY]"]
            for s in self.summaries:
                gid = str(s.get("global_id") or "").strip()
                txt = str(s.get("text") or "").strip()
                if not txt:
                    continue
                upd_by = [str(u).strip() for u in (s.get("updated_by") or ()) if str(u).strip()]
                cf_with = [str(c).strip() for c in (s.get("conflict_with") or ()) if str(c).strip()]
                tags: list[str] = []
                if upd_by:
                    tags.append(f"[UPDATED_BY: {', '.join(upd_by)}]")
                if cf_with:
                    tags.append(f"[CONFLICT_WITH: {', '.join(cf_with)}]")
                tag_suffix = f" {' '.join(tags)}" if tags else ""
                hist_lines.append(
                    f"- ({gid}) {txt}{tag_suffix}" if gid else f"- {txt}{tag_suffix}"
                )
            for sp in self.spans:
                sid = str(sp.get("span_id") or "").strip()
                spk = str(sp.get("speaker") or sp.get("role") or "").strip()
                txt = str(sp.get("full_text") or "").strip()
                if txt:
                    prefix = f"[{sid}] {spk}: " if sid else f"{spk}: "
                    hist_lines.append(prefix + txt)
            if len(hist_lines) > 1:
                blocks.append("\n".join(hist_lines))

        # 5. [WARM_SESSION_CONTEXT] (auto-padded verbatim turns from active compacted windows)
        if self.warm_session_windows and not (self.abstained and self.forget_tombstones):
            warm_block = render_warm_session_context(self.warm_session_windows)
            if warm_block:
                blocks.append(warm_block)

        if self.body_piggyback_instruction.strip():
            blocks.append(self.body_piggyback_instruction.strip())
        return "\n\n".join(blocks)


@dataclass(frozen=True, slots=True)
class TrueSpanPostTurnReceipt:
    """Post-turn commit receipt returned after submitting raw turn + inline proposal."""

    status: str
    admission_path: str
    compiler_used: str
    compiler_llm_calls: int
    idempotent_hit: bool
    window_id: str
    window_sha256: str
    touched_ids: tuple[str, ...]
    fallback_reason: str | None
    clean_reply: str
    proposal_present: bool
    proposal_parse_error: str | None = None
    repaired_block_ids: tuple[str, ...] = ()


class TrueSpanInlineMemoryEngine:
    """ADR-0036 dual-transport host memory adapter aligned with ``HostMemoryEngine``.

    Supports:
    - ``pre_turn(...)``: fetches ``wakeup_candidates + open_frontier`` and renders the
      ``< 350``-token piggyback instruction for Body context injection.
    - ``post_turn(...)``: strips ``<mr_mem_proposal>`` (and optionally ``<mr_ir>``) from
      Body's raw reply, and submits the raw ``{user, assistant}`` turn + ``inline_proposal``
      in one call to MR-Mem ``/v1/memory/add``.
    - ``sleep(...)`` / ``health()`` / ``close()`` + context manager protocol.
    """

    def __init__(
        self,
        *,
        user_id: str,
        agent_id: str = "default",
        compile_profile: str | None = None,
        client: MrMemClient | None = None,
        in_process_service: Any | None = None,
        owns_service: bool = False,
    ) -> None:
        if not user_id.strip():
            raise ValueError("user_id must be nonempty")
        if (client is None) == (in_process_service is None):
            raise ValueError("Specify exactly one of client (HTTP) or in_process_service")
        self.user_id = user_id.strip()
        self.agent_id = agent_id.strip() or "default"
        self.scope = Scope(domain=ScopeDomain.USER, user_id=self.user_id)
        self.compile_profile = compile_profile.strip() if compile_profile else None
        self._client = client
        self._service = in_process_service
        self._owns_service = bool(owns_service)
        self._active_compacted_windows: dict[str, list[CompactedSpanWindow]] = {}
        self._committed_turn_keys: dict[str, set[str]] = {}

    @classmethod
    def from_http(
        cls,
        client: MrMemClient,
        *,
        agent_id: str = "default",
        compile_profile: str | None = None,
    ) -> TrueSpanInlineMemoryEngine:
        return cls(
            user_id=client.user_id,
            agent_id=agent_id,
            compile_profile=compile_profile,
            client=client,
        )

    @classmethod
    def from_in_process(
        cls,
        sqlite_path: Path | str,
        *,
        user_id: str,
        agent_id: str = "default",
        compile_profile: str | None = None,
        scope_compile_profiles: Mapping[str, str] | None = None,
        encode_fn: Any | None = None,
        compile_fn: Any | None = None,
        compiler_model: str | None = None,
    ) -> TrueSpanInlineMemoryEngine:
        from mr_mem_aml.truespan.service import TrueSpanV41Service

        service = TrueSpanV41Service(
            sqlite_path=sqlite_path,
            compile_profile=compile_profile or "companion",
            scope_compile_profiles=scope_compile_profiles,
            encode_fn=encode_fn,
            compile_fn=compile_fn,
            compiler_model=compiler_model,
        )
        return cls(
            user_id=user_id,
            agent_id=agent_id,
            compile_profile=compile_profile,
            in_process_service=service,
            owns_service=True,
        )

    @property
    def transport(self) -> str:
        return "http" if self._client is not None else "in_process"

    def register_compacted_window(
        self,
        session_id: str,
        window_or_summary: CompactedSpanWindow | str,
    ) -> tuple[CompactedSpanWindow, ...]:
        """Register active compacted window coordinate(s) for near-term warm recall."""
        eff_session = session_id.strip() or f"default:{self.agent_id}"
        parsed = (
            (window_or_summary,)
            if isinstance(window_or_summary, CompactedSpanWindow)
            else parse_compacted_span_windows(window_or_summary)
        )
        if not parsed:
            return tuple(self._active_compacted_windows.get(eff_session, ()))
        bucket = self._active_compacted_windows.setdefault(eff_session, [])
        existing_keys = {
            (w.session_id, w.time_from, w.time_to, w.msg_from, w.msg_to) for w in bucket
        }
        for w in parsed:
            key = (w.session_id, w.time_from, w.time_to, w.msg_from, w.msg_to)
            if key not in existing_keys:
                bucket.append(w)
                existing_keys.add(key)
        return tuple(bucket)

    def active_compacted_windows(self, session_id: str) -> tuple[CompactedSpanWindow, ...]:
        eff_session = session_id.strip() or f"default:{self.agent_id}"
        return tuple(self._active_compacted_windows.get(eff_session, ()))

    def session_search(
        self,
        *,
        query: str = "",
        match_mode: str = "hybrid",
        session_id: str | None = None,
        time_from: str | None = None,
        time_to: str | None = None,
        msg_from: str | int | None = None,
        msg_to: str | int | None = None,
        recent_turns: int | None = None,
        context_turns: int = 1,
        roles: Sequence[str] | None = None,
        as_of: datetime | str | None = None,
        scope: str | None = None,
        limit: int = 12,
        max_chars: int = 8000,
    ) -> dict[str, Any]:
        """Query MR-Mem native `/v1/memory/session_search` over unsealed raw spans."""
        as_of_str: str | None = None
        if isinstance(as_of, datetime):
            as_of_str = as_of.astimezone(UTC).isoformat()
        elif isinstance(as_of, str) and as_of.strip():
            as_of_str = as_of.strip()

        role_list = [str(r).strip() for r in roles if str(r).strip()] if roles is not None else None
        if self._client is not None:
            return self._client.truespan_session_search(
                query=query,
                match_mode=match_mode,
                session_id=session_id,
                time_from=time_from,
                time_to=time_to,
                msg_from=msg_from,
                msg_to=msg_to,
                recent_turns=recent_turns,
                context_turns=context_turns,
                roles=role_list,
                as_of=as_of_str,
                scope=scope,
                limit=limit,
                max_chars=max_chars,
            )

        assert self._service is not None
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query,
            "match_mode": match_mode,
            "context_turns": int(context_turns),
            "limit": int(limit),
            "max_chars": int(max_chars),
        }
        if session_id is not None and session_id.strip():
            payload["session_id"] = session_id.strip()
        if time_from is not None and time_from.strip():
            payload["time_from"] = time_from.strip()
        if time_to is not None and time_to.strip():
            payload["time_to"] = time_to.strip()
        if msg_from is not None:
            payload["msg_from"] = msg_from
        if msg_to is not None:
            payload["msg_to"] = msg_to
        if recent_turns is not None:
            payload["recent_turns"] = int(recent_turns)
        if role_list:
            payload["roles"] = role_list
        if as_of_str is not None:
            payload["as_of"] = as_of_str
        if scope is not None and scope.strip():
            payload["scope"] = scope.strip()
        res: dict[str, Any] = self._service.session_search(payload)
        return res

    @staticmethod
    def body_session_search_tool_spec() -> dict[str, Any]:
        """Tool declaration exposed to Agent Body for verbatim raw-span recall."""
        return {
            "name": "memory_session_search",
            "description": (
                "在未封存的原始会话历史（含日常未入块细节与近期刚折叠对话）中执行"
                "逐字子串、关键词、时间窗或消息坐标回溯并带出紧邻问答上下文，"
                "可直接传入 [COMPACTED_SPAN_WINDOW] 锚点坐标还原逐字原话。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "default": ""},
                    "match_mode": {
                        "type": "string",
                        "enum": ["hybrid", "literal", "regex"],
                        "default": "hybrid",
                    },
                    "session_id": {"type": "string"},
                    "time_from": {"type": "string"},
                    "time_to": {"type": "string"},
                    "msg_from": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
                    "msg_to": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
                    "recent_turns": {"type": "integer", "minimum": 1, "maximum": 200},
                    "context_turns": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 3,
                        "default": 1,
                    },
                    "roles": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["user", "assistant", "system", "tool"],
                        },
                    },
                    "as_of": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 12},
                    "max_chars": {
                        "type": "integer",
                        "minimum": 200,
                        "maximum": 64000,
                        "default": 8000,
                    },
                },
                "additionalProperties": False,
            },
        }

    def handle_body_tool_call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Dispatch a native Body tool invocation for ``memory_session_search``."""
        if tool_name != "memory_session_search":
            raise KeyError(f"Unsupported Body memory tool: {tool_name!r}")
        raw_roles = arguments.get("roles")
        roles_seq = (
            [str(r) for r in raw_roles if isinstance(r, str)]
            if isinstance(raw_roles, (list, tuple))
            else None
        )
        return self.session_search(
            query=str(arguments.get("query") or ""),
            match_mode=str(arguments.get("match_mode") or "hybrid"),
            session_id=(
                str(arguments["session_id"]) if arguments.get("session_id") is not None else None
            ),
            time_from=(
                str(arguments["time_from"]) if arguments.get("time_from") is not None else None
            ),
            time_to=str(arguments["time_to"]) if arguments.get("time_to") is not None else None,
            msg_from=arguments.get("msg_from"),
            msg_to=arguments.get("msg_to"),
            recent_turns=(
                int(arguments["recent_turns"])
                if arguments.get("recent_turns") is not None
                else None
            ),
            context_turns=(
                int(arguments["context_turns"])
                if arguments.get("context_turns") is not None
                else 1
            ),
            roles=roles_seq,
            as_of=str(arguments["as_of"]) if arguments.get("as_of") is not None else None,
            scope=str(arguments["scope"]) if arguments.get("scope") is not None else None,
            limit=int(arguments["limit"]) if arguments.get("limit") is not None else 12,
            max_chars=(
                int(arguments["max_chars"])
                if arguments.get("max_chars") is not None
                else 8000
            ),
        )

    def compact_history_with_handshake(
        self,
        *,
        session_id: str,
        messages: Sequence[Mapping[str, Any]],
        summarize_fn: Callable[[Sequence[Mapping[str, Any]]], str] | None = None,
        keep_recent_turns: int = DEFAULT_COMPACT_KEEP_HOT_TURNS,
        compile_profile: str | None = None,
        request_id: str | None = None,
    ) -> CompactionHandshakeResult:
        """Atomic hot-to-cold compaction handshake with synchronous MR-Mem flush barrier.

        Invariants:
        1. Always retains a sliding hot tail (`max(MIN_COMPACT_KEEP_HOT_TURNS, keep_recent_turns)`).
        2. Synchronously flushes all uncommitted messages in the folding prefix to MR-Mem and
           verifies commit receipt BEFORE removing them from the hot window.
        3. If MR-Mem is unreachable or flush fails, defers eviction completely (`deferred=True`)
           and preserves the entire original `messages` sequence untouched (zero vacuum gap).
        4. Stamps line 1 of the generated compacted summary with the machine-readable
           `[COMPACTED_SPAN_WINDOW session="..." time="... .. ..." msg_range="... .. ..."]`
           coordinate header and registers it as an active compacted window for `pre_turn()`.
        """
        eff_session = session_id.strip() or f"default:{self.agent_id}"
        eff_profile = (compile_profile or self.compile_profile or "").strip() or None
        raw_list = [dict(m) for m in messages if isinstance(m, Mapping)]
        keep_n = max(MIN_COMPACT_KEEP_HOT_TURNS, int(keep_recent_turns))
        if len(raw_list) <= keep_n:
            return CompactionHandshakeResult(
                compacted=False,
                deferred=False,
                reason="below_hot_tail_floor",
                kept_messages=tuple(raw_list),
            )

        to_fold_raw = raw_list[:-keep_n]
        hot_tail = raw_list[-keep_n:]
        base_now = datetime.now(UTC)

        # Normalize dialogue messages to fold with deterministic monotonic ISO-8601 timestamps
        fold_dialogue: list[dict[str, Any]] = []
        for idx, m in enumerate(to_fold_raw):
            role = str(m.get("role") or "").strip().lower()
            if role not in {"user", "assistant", "system", "tool"}:
                continue
            txt = _message_text(m)
            if not txt:
                continue
            # Skip already-compacted summary markers when flushing raw turns
            if "[COMPACTED_SPAN_WINDOW" in txt:
                continue
            ts = _normalize_iso_ts(
                m.get("timestamp") or m.get("createdAt"),
                base_now + timedelta(seconds=idx),
            )
            speaker = str(m.get("speaker") or ("User" if role == "user" else "Assistant")).strip()
            entry: dict[str, Any] = {
                "role": role,
                "speaker": speaker,
                "content": txt,
                "timestamp": ts,
                "session_id": eff_session,
            }
            fold_dialogue.append(entry)

        if not fold_dialogue:
            return CompactionHandshakeResult(
                compacted=False,
                deferred=False,
                reason="no_foldable_dialogue",
                kept_messages=tuple(raw_list),
            )

        known_committed = self._committed_turn_keys.get(eff_session, set())
        uncommitted = [
            m
            for m in fold_dialogue
            if _turn_fingerprint(str(m["role"]), str(m["content"])) not in known_committed
        ]

        canonical = json.dumps(
            {
                "user_id": self.user_id,
                "session_id": eff_session,
                "messages": fold_dialogue,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        win_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        eff_req_id = (
            request_id.strip()
            if isinstance(request_id, str) and request_id.strip()
            else f"mr-compact-flush:{self.agent_id}:{win_sha[:24]}"
        )

        window_id = ""
        flushed_count = 0
        receipt_msg_from = ""
        receipt_msg_to = ""
        start_iso = str(fold_dialogue[0]["timestamp"])
        end_iso = str(fold_dialogue[-1]["timestamp"])
        coord_res: Mapping[str, Any] | None = None
        # Barrier Step 1: Synchronously fast-persist all uncommitted folding messages to MR-Mem
        # via `defer_compile=True` (< 50ms WAL commit, 0 LLM wait, immediate session_search).
        try:
            if uncommitted:
                if self._client is not None:
                    add_res = self._client.truespan_add(
                        request_id=eff_req_id,
                        session_id=eff_session,
                        messages=uncommitted,
                        compile_profile=eff_profile,
                        window_sha256=win_sha,
                        defer_compile=True,
                    )
                else:
                    assert self._service is not None
                    add_payload: dict[str, Any] = {
                        "request_id": eff_req_id,
                        "user_id": self.user_id,
                        "session_id": eff_session,
                        "messages": uncommitted,
                        "window_sha256": win_sha,
                        "defer_compile": True,
                    }
                    if eff_profile is not None:
                        add_payload["compile_profile"] = eff_profile
                    add_res = self._service.add(add_payload)
                if add_res.get("status") not in ("committed", "duplicate_replayed"):
                    raise RuntimeError(f"unexpected MR-Mem add status: {add_res.get('status')!r}")
                window_id = str(add_res.get("window_id") or "")
                flushed_count = len(uncommitted)
                raw_mr = add_res.get("msg_range")
                if isinstance(raw_mr, (list, tuple)) and len(raw_mr) == 2:
                    receipt_msg_from = str(raw_mr[0] or "")
                    receipt_msg_to = str(raw_mr[1] or "")
                seen_set = self._committed_turn_keys.setdefault(eff_session, set())
                for m in uncommitted:
                    seen_set.add(_turn_fingerprint(str(m["role"]), str(m["content"])))

            # Barrier Step 2: Confirm MR-Mem reachability & resolve exact committed msg_range.
            # When all folding turns were flushed in this call and receipt carries msg_range,
            # reuse it directly without an extra lookup; otherwise query session_search.
            if (
                not receipt_msg_from
                or not receipt_msg_to
                or len(uncommitted) < len(fold_dialogue)
            ):
                coord_res = self.session_search(
                    session_id=eff_session,
                    time_from=start_iso,
                    time_to=end_iso,
                    limit=20,
                    max_chars=4000,
                )
        except Exception as exc:  # noqa: BLE001 — fail-closed barrier defers eviction
            _logger.warning(
                "Compaction flush barrier deferred eviction session=%s err=%s",
                eff_session,
                exc,
            )
            return CompactionHandshakeResult(
                compacted=False,
                deferred=True,
                reason="mr_mem_flush_failed",
                kept_messages=tuple(raw_list),
                flushed_count=flushed_count,
                error=str(exc),
            )

        msg_from = receipt_msg_from
        msg_to = receipt_msg_to
        wins = coord_res.get("windows") if isinstance(coord_res, Mapping) else None
        if isinstance(wins, list) and wins:
            first_mr = wins[0].get("msg_range") if isinstance(wins[0], Mapping) else None
            last_mr = wins[-1].get("msg_range") if isinstance(wins[-1], Mapping) else None
            if isinstance(first_mr, (list, tuple)) and len(first_mr) == 2 and first_mr[0]:
                msg_from = str(first_mr[0])
            if isinstance(last_mr, (list, tuple)) and len(last_mr) == 2 and last_mr[1]:
                msg_to = str(last_mr[1])
        if not msg_from or not msg_to:
            msg_from = "M1"
            msg_to = f"M{len(fold_dialogue)}"

        compacted_win = CompactedSpanWindow(
            session_id=eff_session,
            time_from=start_iso,
            time_to=end_iso,
            msg_from=msg_from,
            msg_to=msg_to,
            window_id=window_id,
            window_sha256=win_sha,
        )
        raw_summary = (
            summarize_fn(fold_dialogue)
            if summarize_fn is not None
            else _default_compaction_summary(fold_dialogue)
        )
        stamped_summary = format_compacted_summary(raw_summary, compacted_win)
        self.register_compacted_window(eff_session, compacted_win)

        summary_msg: dict[str, Any] = {
            "role": "system",
            "speaker": "Compactor",
            "timestamp": end_iso,
            "content": stamped_summary,
            "compacted_window": {
                "session_id": compacted_win.session_id,
                "time_from": compacted_win.time_from,
                "time_to": compacted_win.time_to,
                "msg_from": compacted_win.msg_from,
                "msg_to": compacted_win.msg_to,
            },
        }
        return CompactionHandshakeResult(
            compacted=True,
            deferred=False,
            reason="compacted",
            kept_messages=(summary_msg, *hot_tail),
            compacted_summary=stamped_summary,
            window=compacted_win,
            flushed_count=flushed_count,
        )

    def _fetch_warm_compacted_context(
        self,
        *,
        session_id: str,
        user_message: str,
        active_windows: tuple[CompactedSpanWindow, ...],
        as_of: str | None,
        max_chars: int,
    ) -> tuple[dict[str, Any], ...]:
        """Lightweight warm-layer session_search supplement (<= 2400c) for near-term backrefs."""
        if not active_windows:
            return ()
        budget = max(200, min(DEFAULT_WARM_SESSION_MAX_CHARS, int(max_chars)))
        latest = active_windows[-1]
        earliest = active_windows[0]
        target_sess = latest.session_id or session_id
        time_from = earliest.time_from or None
        time_to = latest.time_to or None
        msg_from: str | None = earliest.msg_from or None
        msg_to: str | None = latest.msg_to or None

        try:
            res = self.session_search(
                query=user_message[:512],
                match_mode="hybrid",
                session_id=target_sess,
                time_from=time_from,
                time_to=time_to,
                msg_from=msg_from,
                msg_to=msg_to,
                context_turns=1,
                as_of=as_of,
                limit=4,
                max_chars=budget,
            )
            wins = res.get("windows") if isinstance(res, Mapping) else None
            if isinstance(wins, list) and wins:
                return tuple(dict(w) for w in wins if isinstance(w, Mapping))

            # Fallback for pure pronoun back-references (e.g. "把刚才原话再发一遍") with no
            # domain keywords: read back the warm tail of the compacted window verbatim.
            fallback = self.session_search(
                query="",
                session_id=target_sess,
                time_from=time_from,
                time_to=time_to,
                msg_from=msg_from,
                msg_to=msg_to,
                recent_turns=6,
                as_of=as_of,
                limit=4,
                max_chars=budget,
            )
            fb_wins = fallback.get("windows") if isinstance(fallback, Mapping) else None
            if isinstance(fb_wins, list) and fb_wins:
                return tuple(dict(w) for w in fb_wins if isinstance(w, Mapping))
        except Exception as exc:  # noqa: BLE001 — fail-soft warm supplement
            _logger.warning("Warm session_search supplement failed (fail-soft): %s", exc)
        return ()

    def pre_turn(
        self,
        *,
        session_id: str,
        user_message: str,
        compile_profile: str | None = None,
        preset: str = "v4.1_interactive",
        as_of: datetime | str | None = None,
        include_inspiration_piggyback: bool = False,
        pending_proactive_inspiration_id: str | None = None,
        active_compacted_windows: Sequence[CompactedSpanWindow | str] | None = None,
        warm_session_max_chars: int = DEFAULT_WARM_SESSION_MAX_CHARS,
    ) -> TrueSpanTurnContext:
        """Pull full TrueSpan readout + proposal context, with parallel warm-layer supplement."""
        eff_session = session_id.strip() or f"default:{self.agent_id}"
        eff_profile = (compile_profile or self.compile_profile or "").strip() or None
        as_of_str: str | None = None
        if isinstance(as_of, datetime):
            as_of_str = as_of.astimezone(UTC).isoformat()
        elif isinstance(as_of, str) and as_of.strip():
            as_of_str = as_of.strip()

        # Gather active compacted windows from explicit argument + engine registry
        merged_windows: list[CompactedSpanWindow] = list(
            self._active_compacted_windows.get(eff_session, ())
        )
        seen_wkeys = {
            (w.session_id, w.time_from, w.time_to, w.msg_from, w.msg_to) for w in merged_windows
        }
        for item in active_compacted_windows or ():
            parsed_items = (
                (item,)
                if isinstance(item, CompactedSpanWindow)
                else parse_compacted_span_windows(item)
            )
            for w in parsed_items:
                wk = (w.session_id, w.time_from, w.time_to, w.msg_from, w.msg_to)
                if wk not in seen_wkeys:
                    merged_windows.append(w)
                    seen_wkeys.add(wk)
        compacted_tuple = tuple(merged_windows)
        want_warm = bool(compacted_tuple) and detect_near_term_backref(user_message)

        query_text = user_message.strip() or "context"

        def _run_primary_search() -> dict[str, Any]:
            if self._client is not None:
                return self._client.truespan_search(
                    query_text[:4096],
                    session_id=eff_session,
                    preset=preset,
                    as_of=as_of_str,
                    include_proposal_context=True,
                    include_inspiration_piggyback=include_inspiration_piggyback,
                    compile_profile=eff_profile,
                )
            assert self._service is not None
            payload: dict[str, Any] = {
                "user_id": self.user_id,
                "session_id": eff_session,
                "query": query_text[:4096],
                "preset": preset,
                "include_proposal_context": True,
            }
            if include_inspiration_piggyback:
                payload["include_inspiration_piggyback"] = True
            if as_of_str is not None:
                payload["as_of"] = as_of_str
            if eff_profile is not None:
                payload["compile_profile"] = eff_profile
            res_s: dict[str, Any] = self._service.search(payload)
            return res_s

        warm_windows: tuple[dict[str, Any], ...] = ()
        if want_warm:
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_primary = pool.submit(_run_primary_search)
                fut_warm = pool.submit(
                    self._fetch_warm_compacted_context,
                    session_id=eff_session,
                    user_message=query_text,
                    active_windows=compacted_tuple,
                    as_of=as_of_str,
                    max_chars=warm_session_max_chars,
                )
                raw = fut_primary.result()
                warm_windows = fut_warm.result()
        else:
            raw = _run_primary_search()

        open_frontier = tuple(
            dict(row) for row in (raw.get("open_frontier") or ()) if isinstance(row, Mapping)
        )
        wakeup_candidates = tuple(
            dict(row) for row in (raw.get("wakeup_candidates") or ()) if isinstance(row, Mapping)
        )
        canonical_facets = tuple(
            str(fc).strip() for fc in (raw.get("canonical_facets") or ()) if str(fc).strip()
        )
        abstained = bool(raw.get("abstained", False))
        forget_tombstones = tuple(
            dict(row)
            for row in (raw.get("forget_tombstones") or ())
            if isinstance(row, Mapping) and str(row.get("text") or "").strip()
        )
        if abstained:
            summaries: tuple[dict[str, Any], ...] = ()
            spans: tuple[dict[str, Any], ...] = ()
            standing_blocks: tuple[dict[str, Any], ...] = ()
            macro_overview: dict[str, Any] | None = None
            conflict_pairs: tuple[tuple[str, str], ...] = ()
        else:
            summaries = tuple(
                dict(row) for row in (raw.get("summaries") or ()) if isinstance(row, Mapping)
            )
            spans = tuple(
                dict(row) for row in (raw.get("spans") or ()) if isinstance(row, Mapping)
            )
            standing_blocks = tuple(
                dict(row)
                for row in (raw.get("standing_blocks") or ())
                if isinstance(row, Mapping) and str(row.get("text") or "").strip()
            )
            raw_macro = raw.get("macro_overview")
            macro_overview = dict(raw_macro) if isinstance(raw_macro, Mapping) else None
            conflict_pairs = tuple(
                (str(pair[0]), str(pair[1]))
                for pair in (raw.get("conflict_pairs") or ())
                if isinstance(pair, (list, tuple)) and len(pair) == 2
            )
        resolved_prof = str(raw.get("compile_profile") or eff_profile or "companion")
        instruction = str(raw.get("body_piggyback_instruction") or "").strip()
        if not instruction:
            instruction = _build_local_fallback_instruction(
                resolved_prof,
                open_frontier,
                wakeup_candidates,
                canonical_facets,
            )
        static_prefix = str(raw.get("body_piggyback_static_prefix") or "").strip()
        dynamic_tail = str(raw.get("body_piggyback_dynamic_tail") or "").strip()
        if not static_prefix:
            static_prefix, dynamic_tail = _split_static_prefix(instruction)

        raw_insp = raw.get("inspiration_piggyback")
        valid_insp: dict[str, str] | None = None
        if include_inspiration_piggyback and isinstance(raw_insp, Mapping):
            if (
                raw_insp.get("invalidated_by_support") is not True
                and raw_insp.get("consumed") is not False
            ):
                m_id = raw_insp.get("material_id")
                m_cnt = raw_insp.get("content")
                if (
                    isinstance(m_id, str)
                    and m_id.strip()
                    and isinstance(m_cnt, str)
                    and m_cnt.strip()
                ):
                    valid_insp = {"material_id": m_id.strip(), "content": m_cnt.strip()}

        if (
            include_inspiration_piggyback
            and valid_insp is None
            and "[INSPIRATION_CANDIDATE" in instruction
        ):
            instruction = re.sub(
                r"\n?\[INSPIRATION_CANDIDATE\b[\s\S]*$",
                "",
                instruction,
            ).rstrip()
            static_prefix, dynamic_tail = _split_static_prefix(instruction)

        dismiss_hint = build_proactive_inspiration_dismiss_hint(
            pending_proactive_inspiration_id or ""
        )
        if dismiss_hint:
            instruction = f"{instruction}\n{dismiss_hint}" if instruction else dismiss_hint
            dynamic_tail = f"{dynamic_tail}\n{dismiss_hint}" if dynamic_tail else dismiss_hint

        return TrueSpanTurnContext(
            user_id=self.user_id,
            session_id=eff_session,
            compile_profile=resolved_prof,
            next_msg_idx=int(raw.get("next_msg_idx") or 1),
            open_frontier=open_frontier,
            wakeup_candidates=wakeup_candidates,
            canonical_facets=canonical_facets,
            summaries=summaries,
            spans=spans,
            conflict_pairs=conflict_pairs,
            body_piggyback_instruction=instruction,
            body_piggyback_static_prefix=static_prefix,
            body_piggyback_dynamic_tail=dynamic_tail,
            inspiration_piggyback=valid_insp,
            standing_blocks=standing_blocks,
            forget_tombstones=forget_tombstones,
            macro_overview=macro_overview,
            abstained=abstained,
            warm_session_windows=warm_windows,
            compacted_windows=compacted_tuple,
            raw_search=raw,
        )

    def post_turn(
        self,
        *,
        interaction_id: str,
        session_id: str,
        user_message: str,
        raw_assistant_reply: str,
        occurred_at: datetime | None = None,
        compile_profile: str | None = None,
        source_kind: str | None = None,
        strip_mr_ir: bool = True,
    ) -> TrueSpanPostTurnReceipt:
        """Strip hidden proposal tags and commit the raw turn + ``inline_proposal`` in one call."""
        if not interaction_id.strip():
            raise ValueError("interaction_id must be nonempty")
        if not user_message.strip():
            raise ValueError("user_message must be nonempty")

        stripped = strip_body_inline_proposal(raw_assistant_reply)
        clean_reply = stripped.clean_reply
        if strip_mr_ir:
            clean_reply = extract_body_ir(clean_reply).prose
        if not clean_reply.strip():
            clean_reply = "(empty)"

        eff_session = session_id.strip() or f"default:{self.agent_id}"
        eff_profile = (compile_profile or self.compile_profile or "").strip() or None
        request_id = f"mr-turn:{self.agent_id}:{interaction_id.strip()}"
        eff_ts = (occurred_at or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "speaker": "User",
                "content": user_message,
                "timestamp": eff_ts,
                "session_id": eff_session,
            },
            {
                "role": "assistant",
                "speaker": "Assistant",
                "content": clean_reply,
                "timestamp": eff_ts,
                "session_id": eff_session,
            },
        ]

        if self._client is not None:
            res = self._client.truespan_add(
                request_id=request_id,
                session_id=eff_session,
                messages=messages,
                inline_proposal=stripped.proposal,
                compile_profile=eff_profile,
                source_kind=source_kind,
            )
        else:
            assert self._service is not None
            add_payload: dict[str, Any] = {
                "request_id": request_id,
                "user_id": self.user_id,
                "session_id": eff_session,
                "messages": messages,
            }
            if stripped.proposal is not None:
                add_payload["inline_proposal"] = stripped.proposal
            if eff_profile is not None:
                add_payload["compile_profile"] = eff_profile
            if source_kind is not None:
                add_payload["source_kind"] = source_kind
            res = self._service.add(add_payload)

        if res.get("status") in ("committed", "duplicate_replayed"):
            seen_set = self._committed_turn_keys.setdefault(eff_session, set())
            seen_set.add(_turn_fingerprint("user", user_message))
            seen_set.add(_turn_fingerprint("assistant", clean_reply))

        return TrueSpanPostTurnReceipt(
            status=str(res.get("status") or "committed"),
            admission_path=str(res.get("admission_path") or "compiler_fallback"),
            compiler_used=str(res.get("compiler_used") or ""),
            compiler_llm_calls=int(res.get("compiler_llm_calls") or 0),
            idempotent_hit=bool(res.get("idempotent_hit")),
            window_id=str(res.get("window_id") or ""),
            window_sha256=str(res.get("window_sha256") or ""),
            touched_ids=tuple(str(x) for x in (res.get("touched_ids") or ())),
            fallback_reason=(
                str(res["fallback_reason"]) if res.get("fallback_reason") is not None else None
            ),
            clean_reply=clean_reply,
            proposal_present=stripped.present,
            proposal_parse_error=stripped.parse_error,
            repaired_block_ids=tuple(str(x) for x in (res.get("repaired_block_ids") or ())),
        )

    def write_explicit(
        self,
        *,
        entries: Sequence[ExplicitMemoryEntry],
        session_id: str,
        request_id: str | None = None,
        occurred_at: datetime | None = None,
        compile_profile: str | None = None,
    ) -> TrueSpanExplicitWriteReceipt:
        """Persist host-confirmed explicit memories (`mr_mem_write`/`<memory>`) with 0 LLM calls."""
        eff_session = session_id.strip() or f"default:{self.agent_id}"
        eff_profile = (compile_profile or self.compile_profile or "").strip() or None
        messages, inline_proposal = build_explicit_write_payload(
            entries,
            session_id=eff_session,
            occurred_at=occurred_at,
        )
        canonical = json.dumps(
            {
                "user_id": self.user_id,
                "session_id": eff_session,
                "messages": messages,
                "inline_proposal": inline_proposal,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        win_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        eff_req_id = (
            request_id.strip()
            if isinstance(request_id, str) and request_id.strip()
            else f"mr-write:{self.agent_id}:{win_sha[:24]}"
        )
        if self._client is not None:
            res = self._client.truespan_add(
                request_id=eff_req_id,
                session_id=eff_session,
                messages=messages,
                inline_proposal=inline_proposal,
                compile_profile=eff_profile,
                source_kind="user_authored",
                window_sha256=win_sha,
            )
        else:
            assert self._service is not None
            add_payload: dict[str, Any] = {
                "request_id": eff_req_id,
                "user_id": self.user_id,
                "session_id": eff_session,
                "messages": messages,
                "inline_proposal": inline_proposal,
                "source_kind": "user_authored",
                "window_sha256": win_sha,
            }
            if eff_profile is not None:
                add_payload["compile_profile"] = eff_profile
            res = self._service.add(add_payload)

        return TrueSpanExplicitWriteReceipt(
            status=str(res.get("status") or "committed"),
            request_id=eff_req_id,
            session_id=eff_session,
            written_count=len(messages),
            admission_path=str(res.get("admission_path") or "compiler_fallback"),
            compiler_used=str(res.get("compiler_used") or ""),
            compiler_llm_calls=int(res.get("compiler_llm_calls") or 0),
            idempotent_hit=bool(res.get("idempotent_hit")),
            window_id=str(res.get("window_id") or ""),
            window_sha256=str(res.get("window_sha256") or win_sha),
            touched_ids=tuple(str(x) for x in (res.get("touched_ids") or ())),
            fallback_reason=(
                str(res["fallback_reason"]) if res.get("fallback_reason") is not None else None
            ),
            repaired_block_ids=tuple(str(x) for x in (res.get("repaired_block_ids") or ())),
        )

    def sleep(
        self,
        *,
        as_of: str | None = None,
        auto_wire_high_conf_after: bool = False,
        discover_inspirations: bool = False,
        inspiration_mode: str = "dream",
    ) -> dict[str, Any]:
        if self._client is not None:
            return self._client.truespan_sleep(
                as_of=as_of,
                auto_wire_high_conf_after=auto_wire_high_conf_after,
                discover_inspirations=discover_inspirations,
                inspiration_mode=inspiration_mode,
            )
        assert self._service is not None
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "auto_wire_high_conf_after": bool(auto_wire_high_conf_after),
        }
        if as_of is not None and as_of.strip():
            payload["as_of"] = as_of.strip()
        if discover_inspirations:
            mode_norm = inspiration_mode.strip().lower()
            if mode_norm not in {"daydream", "dream"}:
                raise ValueError("MR-Mem inspiration_mode must be 'daydream' or 'dream'")
            payload["discover_inspirations"] = True
            payload["inspiration_mode"] = mode_norm
        result: dict[str, Any] = self._service.sleep(payload)
        return result

    def search_raw(self, query: str, *, preset: str = "v4.1_interactive") -> dict[str, Any]:
        """Direct read-only TrueSpan search over HTTP or in-process service."""
        q_clean = query.strip()[:4096]
        if not q_clean:
            return {"data": [], "summaries": [], "spans": []}
        if self._client is not None:
            return self._client.truespan_search(q_clean, preset=preset)
        assert self._service is not None
        res: dict[str, Any] = self._service.search(
            {"user_id": self.user_id, "query": q_clean, "preset": preset}
        )
        return res

    def purge(
        self,
        *,
        session_id: str | None = None,
        record_ids: list[str] | None = None,
        span_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Cascade physical erase over HTTP or in-process TrueSpan service."""
        if self._client is not None:
            return self._client.purge(session_id=session_id, record_ids=record_ids)
        assert self._service is not None
        payload: dict[str, Any] = {"user_id": self.user_id}
        if session_id is not None and session_id.strip():
            payload["session_id"] = session_id.strip()
        if span_ids:
            payload["span_ids"] = list(span_ids)
        elif record_ids:
            payload["span_ids"] = list(record_ids)
        res: dict[str, Any] = self._service.purge(payload)
        return res

    def health(self) -> dict[str, Any]:
        if self._client is not None:
            return self._client.health()
        assert self._service is not None
        result: dict[str, Any] = self._service.health()
        return result

    def close(self) -> None:
        if self._service is not None and self._owns_service:
            closer = getattr(self._service, "close", None)
            if callable(closer):
                closer()

    def __enter__(self) -> TrueSpanInlineMemoryEngine:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


__all__ = [
    "COMPACTED_SPAN_WINDOW_RE",
    "DEFAULT_COMPACT_KEEP_HOT_TURNS",
    "DEFAULT_WARM_SESSION_MAX_CHARS",
    "MIN_COMPACT_KEEP_HOT_TURNS",
    "CompactedSpanWindow",
    "CompactionHandshakeResult",
    "ExplicitMemoryEntry",
    "StrippedInlineProposal",
    "TrueSpanExplicitWriteReceipt",
    "TrueSpanInlineMemoryEngine",
    "TrueSpanPostTurnReceipt",
    "TrueSpanTurnContext",
    "build_explicit_write_payload",
    "build_proactive_inspiration_dismiss_hint",
    "detect_near_term_backref",
    "format_compacted_summary",
    "parse_compacted_span_windows",
    "render_warm_session_context",
    "strip_body_inline_proposal",
]
