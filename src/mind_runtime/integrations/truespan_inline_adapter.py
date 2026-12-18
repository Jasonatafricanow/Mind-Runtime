"""ADR-0036 TrueSpan v4.3 inline-proposal host memory adapter (pre-turn + post-turn).

Zero-dependency guarantee:
- Works over HTTP via ``MrMemClient`` even when ``mr-mem`` is not installed in the environment.
- In-process ``TrueSpanV41Service`` imports happen lazily inside ``from_in_process()``.
- Aligns with ``HostMemoryEngine`` lifecycle (bound ``user_id``/``Scope``, ``close()``,
  context-manager protocol) while keeping Body's ``<mr_mem_proposal>`` and ``<mr_ir>``
  internal tags 100% hidden from end users and raw stored spans.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mind_runtime.contracts import Scope, ScopeDomain
from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.semantic_ir.parser import extract_body_ir

_PROPOSAL_TAG_RE = re.compile(
    r"<mr_mem_proposal>\s*(.*?)\s*</mr_mem_proposal>",
    re.DOTALL | re.IGNORECASE,
)
_UNCLOSED_OPEN_TAG_RE = re.compile(r"<mr_mem_proposal\b[\s\S]*$", re.IGNORECASE)
_STRAY_CLOSE_TAG_RE = re.compile(r"</mr_mem_proposal>", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*([\s\S]*?)\s*```\s*$", re.IGNORECASE)
_STATIC_PREFIX_MARKER = "<!-- MR_MEM_BODY_PROPOSAL_STATIC_PREFIX_END -->"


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

    def render_body_context(self, *, include_history_spans: bool = True) -> str:
        """Render pre-turn history evidence + `< 350`-token inline proposal trailer for Body."""
        blocks: list[str] = []
        if include_history_spans and (self.summaries or self.spans):
            hist_lines: list[str] = ["[HISTORY]"]
            for s in self.summaries:
                gid = str(s.get("global_id") or "").strip()
                txt = str(s.get("text") or "").strip()
                if txt:
                    hist_lines.append(f"- ({gid}) {txt}" if gid else f"- {txt}")
            for sp in self.spans:
                sid = str(sp.get("span_id") or "").strip()
                spk = str(sp.get("speaker") or sp.get("role") or "").strip()
                txt = str(sp.get("full_text") or "").strip()
                if txt:
                    prefix = f"[{sid}] {spk}: " if sid else f"{spk}: "
                    hist_lines.append(prefix + txt)
            if len(hist_lines) > 1:
                blocks.append("\n".join(hist_lines))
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
    ) -> TrueSpanTurnContext:
        """Pull ``wakeup_candidates + open_frontier`` and build Body's piggyback instruction."""
        eff_session = session_id.strip() or f"default:{self.agent_id}"
        eff_profile = (compile_profile or self.compile_profile or "").strip() or None
        as_of_str: str | None = None
        if isinstance(as_of, datetime):
            as_of_str = as_of.astimezone(UTC).isoformat()
        elif isinstance(as_of, str) and as_of.strip():
            as_of_str = as_of.strip()

        query_text = user_message.strip() or "context"
        if self._client is not None:
            raw = self._client.truespan_search(
                query_text[:4096],
                session_id=eff_session,
                preset=preset,
                as_of=as_of_str,
                include_proposal_context=True,
                include_inspiration_piggyback=include_inspiration_piggyback,
                compile_profile=eff_profile,
            )
        else:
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
            raw = self._service.search(payload)

        open_frontier = tuple(
            dict(row) for row in (raw.get("open_frontier") or ()) if isinstance(row, Mapping)
        )
        wakeup_candidates = tuple(
            dict(row) for row in (raw.get("wakeup_candidates") or ()) if isinstance(row, Mapping)
        )
        canonical_facets = tuple(
            str(fc).strip() for fc in (raw.get("canonical_facets") or ()) if str(fc).strip()
        )
        summaries = tuple(
            dict(row) for row in (raw.get("summaries") or ()) if isinstance(row, Mapping)
        )
        spans = tuple(dict(row) for row in (raw.get("spans") or ()) if isinstance(row, Mapping))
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

    def sleep(
        self,
        *,
        as_of: str | None = None,
        auto_wire_high_conf_after: bool = False,
    ) -> dict[str, Any]:
        if self._client is not None:
            return self._client.truespan_sleep(
                as_of=as_of,
                auto_wire_high_conf_after=auto_wire_high_conf_after,
            )
        assert self._service is not None
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "auto_wire_high_conf_after": bool(auto_wire_high_conf_after),
        }
        if as_of is not None and as_of.strip():
            payload["as_of"] = as_of.strip()
        result: dict[str, Any] = self._service.sleep(payload)
        return result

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
    "StrippedInlineProposal",
    "TrueSpanInlineMemoryEngine",
    "TrueSpanPostTurnReceipt",
    "TrueSpanTurnContext",
    "build_proactive_inspiration_dismiss_hint",
    "strip_body_inline_proposal",
]
