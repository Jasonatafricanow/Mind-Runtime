"""Current MR-Mem Search consumed through the existing HistoricalContextPort.

The core owns ranking and Line/stretch/raw rendering. MR applies only its final
context budget and optional short-term active-context deduplication so recent
turns already visible in the host's live conversation window are not echoed back
into ``[HISTORY]``. Result locators identify derived readout, never raw Evidence.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from mind_runtime.contracts import Observation, Scope, ScopeDomain, Situation
from mind_runtime.contracts.historical import HistoricalContextBundle, HistoricalContextItem
from mind_runtime.integrations.mr_mem_core import MrMemClient
from mind_runtime.memory.retrieval import MemorySurfaceBudget
from mind_runtime.memory.retrieval_composition import _query_text

MR_MEM_ELASTIC_SURFACE_BUDGET = MemorySurfaceBudget(max_items=8, max_characters=32000)
_IGNORED_META_IDS = frozenset({"meta:no_recorded_evidence"})
_SPEAKER_PREFIX_RE = re.compile(
    r"^(?:\[?(?:user|assistant|system|human|ai|bot|workbot|示例用户|溪月|主人)\]?\s*[:：]\s*)+",
    flags=re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")
_PHATIC_PUNCT_RE = re.compile(
    r"[\s\.,!~。，！～、·…—\-_\"'“”‘’()（）【】\[\]<>《》❤️♥💕😘🥰😂🤣😊😁👍👌🙏✨🎉🔥💯]+"
)
_PHATIC_EXACT_RE = re.compile(
    r"^(?:"
    r"早|早安|早安呀|早安啊|早上好|午安|晚安|晚安呀|晚安啦|"
    r"哈+|呵+|嘿+|嘻+|嗯+|哦+|噢+|唔+|啊+|哎+|诶+|嘛+|呀+|啦+|吧+|咯+|呢+|"
    r"好|好的|好呀|好啊|好哒|好滴|好嘞|好吧|行|行呀|行吧|可以|收到|好的收到|知道了|明白|了解|懂了|"
    r"谢谢|谢谢呀|谢啦|辛苦了|不客气|没事|没关系|没问题|"
    r"拜拜|再见|回见|在吗|在不在|亲亲|抱抱|么么哒|爱你|晚点聊|一会儿聊|"
    r"ok|okay|k|kk|yes|yep|yeah|no|nope|thx|thanks|good|nice|cool|gn|gm|haha+|lol+|lmao+"
    r")+$",
    flags=re.IGNORECASE,
)


def _is_phatic_chitchat(text: str) -> bool:
    """Return True for ultra-short pure greetings/acknowledgements that should skip auto-recall."""
    raw = _SPEAKER_PREFIX_RE.sub("", text.strip()).strip()
    if not raw:
        return True
    if "?" in raw or "？" in raw or any(ch.isdigit() for ch in raw):
        return False
    core = _PHATIC_PUNCT_RE.sub("", raw)
    if not core:
        return True
    if len(core) > 12:
        return False
    return bool(_PHATIC_EXACT_RE.match(core))


def _extract_row_session_id(row: Mapping[str, Any]) -> str | None:
    raw = row.get("session_id")
    if not isinstance(raw, str) or not raw.strip():
        meta = row.get("metadata")
        if isinstance(meta, Mapping):
            raw = meta.get("session_id")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _extract_row_kind(row: Mapping[str, Any]) -> str | None:
    meta = row.get("metadata")
    if isinstance(meta, Mapping):
        kind = meta.get("kind")
        if isinstance(kind, str) and kind.strip():
            return kind.strip().lower()
    raw_id = row.get("id")
    if isinstance(raw_id, str):
        if raw_id.startswith("span:"):
            return "span"
        if raw_id.startswith("sb:"):
            return "summary"
    return None


def _parse_row_timestamp(row: Mapping[str, Any]) -> datetime | None:
    candidates: list[Any] = [row.get("timestamp"), row.get("occurred_at")]
    meta = row.get("metadata")
    if isinstance(meta, Mapping):
        candidates.append(meta.get("timestamp"))
        candidates.append(meta.get("occurred_at"))
    for raw in candidates:
        if raw is None:
            continue
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            secs = float(raw) / 1000.0 if abs(float(raw)) > 1e11 else float(raw)
            try:
                return datetime.fromtimestamp(secs, tz=UTC)
            except (OverflowError, OSError, ValueError):
                continue
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(text)
            except ValueError:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC)
    return None


def _normalize_for_dedup(text: str) -> str:
    cleaned = _SPEAKER_PREFIX_RE.sub("", text.strip())
    cleaned = _WS_RE.sub(" ", cleaned).strip()
    cleaned = cleaned.strip(" \t\r\n\"'“”‘’。！？!?.,，；;：:")
    return cleaned.lower()


def _overlaps_recent(candidate_norm: str, recent_norms: tuple[str, ...]) -> bool:
    if not candidate_norm:
        return False
    for ref in recent_norms:
        if not ref:
            continue
        if candidate_norm == ref:
            return True
        if len(candidate_norm) >= 10 and candidate_norm in ref:
            return True
        if len(ref) >= 10 and ref in candidate_norm:
            return True
    return False


class MrMemCoreHistory:
    def __init__(
        self,
        client: MrMemClient,
        *,
        budget: MemorySurfaceBudget = MR_MEM_ELASTIC_SURFACE_BUDGET,
        enforce_bitemporal_cutoff: bool = False,
        same_session_recent_window: timedelta | None = None,
        global_recent_window: timedelta | None = None,
        recent_context_provider: Callable[[], tuple[str | None, tuple[str, ...]]] | None = None,
    ) -> None:
        self.client, self.budget = client, budget
        self.enforce_bitemporal_cutoff = bool(enforce_bitemporal_cutoff)
        self.same_session_recent_window = same_session_recent_window
        self.global_recent_window = global_recent_window
        self._recent_context_provider = recent_context_provider
        origin = hashlib.sha256(client.base_url.rstrip("/").encode()).hexdigest()[:16]
        self.prefix = f"mr-mem:{origin}:{quote(client.user_id, safe='')}:result:"

    def read(
        self,
        *,
        interaction_id: str,
        context: Situation,
        observations: tuple[Observation, ...],
        scope: Scope,
        clock: datetime,
    ) -> HistoricalContextBundle | None:
        if (
            scope != Scope(ScopeDomain.USER, user_id=self.client.user_id)
            or context.scope != scope
            or any(o.scope != scope for o in observations)
        ):
            return None
        text = _query_text(interaction_id, observations)
        if not text.strip() or not self.budget.max_items or not self.budget.max_characters:
            return None
        if _is_phatic_chitchat(text):
            return None
        clock_utc = clock.astimezone(UTC)
        current_session_id: str | None = None
        recent_texts: tuple[str, ...] = ()
        if self._recent_context_provider is not None:
            current_session_id, recent_texts = self._recent_context_provider()
        dedup_enabled = bool(
            recent_texts
            or (self.same_session_recent_window and self.same_session_recent_window > timedelta(0))
            or (self.global_recent_window and self.global_recent_window > timedelta(0))
        )
        recent_norms: tuple[str, ...] = ()
        if dedup_enabled:
            refs = [*recent_texts, text]
            recent_norms = tuple(
                dict.fromkeys(n for n in (_normalize_for_dedup(r) for r in refs) if n)
            )

        result = self.client.search(
            text,
            top_k=min(self.budget.max_items, 100),
            as_of=clock_utc.isoformat() if self.enforce_bitemporal_cutoff else None,
        )
        remaining, seen, seen_norms, selected = self.budget.max_characters, set(), set(), []
        for rank, row in enumerate(result["data"]):
            key, content = row["id"], row["content"]
            if key in _IGNORED_META_IDS:
                continue
            if key in seen or not content.strip() or len(content) > remaining:
                continue

            if dedup_enabled:
                row_ts = _parse_row_timestamp(row)
                row_session_id = _extract_row_session_id(row)
                row_kind = _extract_row_kind(row)
                if (
                    self.same_session_recent_window is not None
                    and self.same_session_recent_window > timedelta(0)
                    and current_session_id
                    and row_session_id == current_session_id
                ):
                    if row_ts is not None:
                        age = clock_utc - row_ts
                        if timedelta(0) <= age <= self.same_session_recent_window:
                            continue
                    elif row_kind == "span":
                        continue
                if (
                    self.global_recent_window is not None
                    and self.global_recent_window > timedelta(0)
                    and row_ts is not None
                ):
                    age = clock_utc - row_ts
                    if timedelta(0) <= age <= self.global_recent_window:
                        continue
                cand_norm = _normalize_for_dedup(content)
                if cand_norm and _overlaps_recent(cand_norm, recent_norms):
                    continue
                if cand_norm and cand_norm in seen_norms:
                    continue
                if cand_norm:
                    seen_norms.add(cand_norm)

            locator = self.prefix + quote(key, safe="")
            selected.append(
                HistoricalContextItem(
                    item_id=self.prefix + f"{rank:03d}:" + quote(key, safe=""),
                    scope=scope,
                    external_id=key,
                    kind="memory.mr_mem_projection",
                    proposition=content,
                    source_refs=(locator,),
                    confidence=None,
                    relevance_hint=None,
                )
            )
            seen.add(key)
            remaining -= len(content)
            if len(selected) >= self.budget.max_items:
                break
        if not selected:
            return None
        items = tuple(selected)
        return HistoricalContextBundle(
            bundle_id=f"mr-mem-core-history:{interaction_id}",
            scope=scope,
            origin_runtime_id=context.origin_runtime_id,
            episodes=items,
            stable_facts=(),
            relationship_events=(),
            pattern_summaries=(),
            source_refs=tuple(i.source_refs[0] for i in items),
            provider_trace="mr-mem-core-search:current-projection",
        )
