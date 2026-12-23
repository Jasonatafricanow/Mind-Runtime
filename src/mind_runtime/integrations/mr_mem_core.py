"""User-bound client for the current MR-Mem core's HTTP contract.

Search results are derived context. Their result locators are not raw evidence.
No optional MR-Mem implementation package is imported by MR.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

_VALID_POLICY_PROFILES = frozenset({"production_assistant", "aml_benchmark"})
_VALID_SEARCH_MODES = frozenset({"path_a", "baseline"})
_VALID_READ_PROFILES = frozenset({"elastic", "aml", "compact"})
_VALID_API_MODES = frozenset({"legacy", "truespan_v41"})
_VALID_DECISION_MODES = frozenset({"off", "uncertain", "always"})
_RECENCY_QUERY_RE = re.compile(
    r"(今天|昨天|昨晚|今晚|刚刚|刚才|最近|这两天|前两天|今早|昨夜)"
)


def _parse_ts_epoch(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if abs(val) > 1e11 else val
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            text = text + "T12:00:00+00:00"
        elif text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    return None


def _select_truespan_rows(
    result: Mapping[str, Any],
    *,
    query: str,
    top_k: int,
) -> list[dict[str, Any]]:
    """Select top-z TrueSpan blocks with DAG neighbor preservation, ordered chronologically.

    TrueSpan v4.1 emits `summaries` / `data` in chronological order (`N1 -> N_last`), NOT
    sorted by `z_score`. Slicing from index 0 drops high-relevance recent hits in favor of
    earliest records. This selector ranks by `z_score` descending (with optional recency
    tie-break for explicit relative-time queries), keeps DAG-linked `updated_by` /
    `conflict_with` partners together, and restores chronological order for LLM readability.
    """
    tombstone_rows: list[dict[str, Any]] = []
    for ft in result.get("forget_tombstones") or ():
        if not isinstance(ft, Mapping):
            continue
        ft_text = str(ft.get("text") or "").strip()
        if not ft_text:
            continue
        ft_gid = str(ft.get("global_id") or "").strip()
        tombstone_rows.append(
            {
                "id": f"forget:{ft_gid}" if ft_gid else "forget:tombstone",
                "content": ft_text,
                "text": ft_text,
                "timestamp": ft.get("timestamp"),
                "occurred_at": ft.get("timestamp"),
                "metadata": {
                    "kind": "forget_tombstone",
                    "global_id": ft_gid,
                    "session_id": ft.get("session_id"),
                    "target_ids": list(ft.get("target_ids") or ()),
                },
            }
        )

    if result.get("abstained") is True:
        return tombstone_rows

    prefix_rows: list[dict[str, Any]] = []
    for sb_st in result.get("standing_blocks") or ():
        if not isinstance(sb_st, Mapping):
            continue
        st_text = str(sb_st.get("text") or "").strip()
        if not st_text:
            continue
        st_gid = str(sb_st.get("global_id") or "").strip()
        rendered_st = st_text if st_text.startswith("[STANDING]") else f"[STANDING] {st_text}"
        prefix_rows.append(
            {
                "id": f"standing:{st_gid}" if st_gid else "standing:pinned",
                "content": rendered_st,
                "text": rendered_st,
                "timestamp": sb_st.get("timestamp"),
                "occurred_at": sb_st.get("timestamp"),
                "metadata": {
                    "kind": "standing",
                    "global_id": st_gid,
                    "session_id": sb_st.get("session_id"),
                    "facets": list(sb_st.get("facets") or ()),
                    "pinned_standing": True,
                },
            }
        )
    prefix_rows.extend(tombstone_rows)
    raw_macro = result.get("macro_overview")
    if isinstance(raw_macro, Mapping):
        macro_text = str(raw_macro.get("rendered_text") or "").strip()
        if macro_text:
            prefix_rows.append(
                {
                    "id": "macro:overview",
                    "content": macro_text,
                    "text": macro_text,
                    "timestamp": "",
                    "occurred_at": "",
                    "metadata": {
                        "kind": "macro_overview",
                        "tree_count": len(raw_macro.get("trees") or ()),
                        "stretch_count": len(raw_macro.get("stretches") or ()),
                        "timeline_count": len(raw_macro.get("timeline") or ()),
                    },
                }
            )

    raw_summaries = result.get("summaries")
    if isinstance(raw_summaries, list) and raw_summaries:
        valid_summaries: list[tuple[int, dict[str, Any]]] = []
        by_gid: dict[str, tuple[int, dict[str, Any]]] = {}
        for idx, item in enumerate(raw_summaries):
            if not isinstance(item, dict):
                continue
            gid = item.get("global_id")
            text = item.get("text")
            if not isinstance(gid, str) or not gid.strip() or not isinstance(text, str):
                continue
            pair = (idx, item)
            valid_summaries.append(pair)
            by_gid[gid] = pair

        if valid_summaries:
            # Bidirectional DAG adjacency across all causal/update/episode/conflict edges
            adj: dict[str, list[str]] = {}

            def _link(a: str, b: str) -> None:
                if b not in by_gid or b == a:
                    return
                nbs = adj.setdefault(a, [])
                if b not in nbs:
                    nbs.append(b)

            for _, s in valid_summaries:
                gid = str(s["global_id"])
                edges = (
                    list(s.get("updates") or ())
                    + list(s.get("updated_by") or ())
                    + list(s.get("after") or ())
                    + list(s.get("continued_by") or ())
                    + list(s.get("conflict_with") or ())
                )
                for nb in edges:
                    nb_s = str(nb)
                    _link(gid, nb_s)
                    _link(nb_s, gid)

            wants_recency = bool(_RECENCY_QUERY_RE.search(query))
            epochs: dict[str, float | None] = {}
            max_ep: float | None = None
            if wants_recency:
                for _, s in valid_summaries:
                    ep = _parse_ts_epoch(s.get("occurred_at_hint") or s.get("timestamp"))
                    epochs[str(s["global_id"])] = ep
                    if ep is not None and (max_ep is None or ep > max_ep):
                        max_ep = ep

            def _rank_key(pair: tuple[int, dict[str, Any]]) -> tuple[float, int]:
                idx, s = pair
                gid = str(s["global_id"])
                z_val = float(s.get("z_score") or 0.0)
                score = z_val
                dec_p = s.get("decision_prob")
                if isinstance(dec_p, (int, float)) and not isinstance(dec_p, bool):
                    score += 1.5 * float(dec_p)
                if wants_recency and max_ep is not None:
                    ep = epochs.get(gid)
                    if ep is not None:
                        age_days = max(0.0, (max_ep - ep) / 86400.0)
                        score += 2.5 * math.exp(-age_days / 3.0)
                return (score, idx)

            ranked = sorted(valid_summaries, key=_rank_key, reverse=True)
            chosen_gids: list[str] = []
            chosen_set: set[str] = set()
            for _, s in ranked:
                if len(chosen_gids) >= top_k:
                    break
                gid = str(s["global_id"])
                if gid in chosen_set:
                    continue
                chosen_set.add(gid)
                chosen_gids.append(gid)
                # BFS pull connected DAG chain (updates/after/continued_by/conflict) up to top_k
                frontier = list(adj.get(gid, ()))
                f_idx = 0
                while f_idx < len(frontier) and len(chosen_gids) < top_k:
                    nb = frontier[f_idx]
                    f_idx += 1
                    if nb not in chosen_set:
                        chosen_set.add(nb)
                        chosen_gids.append(nb)
                        for nb2 in adj.get(nb, ()):
                            if nb2 not in chosen_set and nb2 not in frontier:
                                frontier.append(nb2)

            chosen_pairs = sorted((by_gid[g] for g in chosen_gids), key=lambda p: p[0])
            out_rows: list[dict[str, Any]] = []
            for _, s in chosen_pairs:
                gid = str(s["global_id"])
                upd_by = [str(u) for u in (s.get("updated_by") or ()) if str(u).strip()]
                cf = [str(c) for c in (s.get("conflict_with") or ()) if str(c).strip()]
                tags: list[str] = []
                if upd_by:
                    tags.append(f"[UPDATED_BY: {', '.join(upd_by)}]")
                if cf:
                    tags.append(f"[CONFLICT_WITH: {', '.join(cf)}]")
                tag_suffix = f" {' '.join(tags)}" if tags else ""
                content = f"{s['text']}{tag_suffix}"
                meta_d: dict[str, Any] = {
                    "kind": "summary",
                    "global_id": gid,
                    "session_id": s.get("session_id"),
                    "facets": list(s.get("facets") or ()),
                    "updates": list(s.get("updates") or ()),
                    "updated_by": upd_by,
                    "after": list(s.get("after") or ()),
                    "continued_by": list(s.get("continued_by") or ()),
                    "conflict_with": cf,
                    "z_score": float(s.get("z_score") or 0.0),
                }
                if "decision_prob" in s:
                    meta_d["decision_prob"] = s["decision_prob"]
                out_rows.append(
                    {
                        "id": f"sb:{gid}",
                        "content": content,
                        "text": content,
                        "timestamp": s.get("timestamp"),
                        "occurred_at": s.get("occurred_at_hint") or s.get("timestamp"),
                        "metadata": meta_d,
                    }
                )
            return [*prefix_rows, *out_rows]

    if prefix_rows:
        return prefix_rows

    raw_data = result.get("data")
    if not isinstance(raw_data, list):
        raise MrMemUnavailable("MR-Mem TrueSpan Search returned malformed items")
    normalized: list[tuple[int, dict[str, Any]]] = []
    has_z = False
    for idx, row in enumerate(raw_data):
        if not isinstance(row, dict):
            raise MrMemUnavailable("MR-Mem TrueSpan Search returned malformed items")
        raw_id = row.get("id")
        raw_content = row.get("content") if "content" in row else row.get("text")
        if (
            not isinstance(raw_id, str)
            or not raw_id.strip()
            or not isinstance(raw_content, str)
        ):
            raise MrMemUnavailable("MR-Mem TrueSpan Search returned malformed items")
        meta = row.get("metadata")
        if isinstance(meta, Mapping) and isinstance(meta.get("z_score"), (int, float)):
            has_z = True
        normalized.append((idx, {**row, "id": raw_id, "content": raw_content}))

    if has_z and len(normalized) > top_k:
        top_pairs = sorted(
            normalized,
            key=lambda p: float(
                (p[1].get("metadata") or {}).get("z_score", 0.0)
                if isinstance(p[1].get("metadata"), Mapping)
                else 0.0
            ),
            reverse=True,
        )[:top_k]
        top_pairs.sort(key=lambda p: p[0])
        return [row for _, row in top_pairs]
    return [row for _, row in normalized[:top_k]]


class MrMemUnavailable(RuntimeError):
    """An explicitly configured core failed; never reinterpret this as empty memory."""


def _is_internal_bypass_host(hostname: str) -> bool:
    host = hostname.strip().lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "host.docker.internal") or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Dotless Docker/Kubernetes service names (e.g. "mr-mem-aml")
        return "." not in host
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def _opener_for_url(base_url: str) -> OpenerDirector:
    host = urlsplit(base_url).hostname or ""
    if _is_internal_bypass_host(host):
        return build_opener(ProxyHandler({}), _NoRedirect())
    return build_opener(_NoRedirect())


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: Any, msg: Any,
                         headers: Any, newurl: Any) -> None:
        return None


@dataclass(frozen=True)
class MrMemClient:
    base_url: str
    user_id: str
    token_env: str | None = None
    timeout: float = 120.0
    exclusive_instance: bool = False
    policy_profile: str = "production_assistant"
    search_mode: str = "path_a"
    read_profile: str | None = "elastic"
    admin_token_env: str | None = None
    api_mode: str = "legacy"
    compile_profile: str | None = None
    decision_mode: str | None = None

    def __post_init__(self) -> None:
        parsed = urlsplit(self.base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}):
            raise ValueError("MR-Mem URL must be an HTTP(S) service origin")
        if not self.user_id.strip() or self.user_id != self.user_id.strip():
            raise ValueError("MR-Mem needs a nonempty, normalized user_id")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("MR-Mem timeout must be positive and finite")
        if self.token_env and not os.environ.get(self.token_env, "").strip():
            raise ValueError("MR-Mem authentication environment variable is missing")
        if self.admin_token_env and not os.environ.get(self.admin_token_env, "").strip():
            raise ValueError("MR-Mem admin authentication environment variable is missing")
        if self.policy_profile not in _VALID_POLICY_PROFILES:
            raise ValueError(
                "MR-Mem policy_profile must be 'production_assistant' or 'aml_benchmark'"
            )
        if self.search_mode not in _VALID_SEARCH_MODES:
            raise ValueError("MR-Mem search_mode must be 'path_a' or 'baseline'")
        if self.read_profile is not None and self.read_profile not in _VALID_READ_PROFILES:
            raise ValueError(
                "MR-Mem read_profile must be 'elastic', 'aml', 'compact', or None"
            )
        if self.api_mode not in _VALID_API_MODES:
            raise ValueError("MR-Mem api_mode must be 'legacy' or 'truespan_v41'")
        if self.decision_mode is not None and self.decision_mode not in _VALID_DECISION_MODES:
            raise ValueError(
                "MR-Mem decision_mode must be 'off', 'uncertain', 'always', or None"
            )

    def _request(
        self,
        route: str,
        payload: dict[str, Any] | None,
        *,
        extra_headers: Mapping[str, str] | None = None,
        use_admin_token: bool = False,
    ) -> dict[str, Any]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if extra_headers:
            headers.update(extra_headers)
        effective_token_env = (
            self.admin_token_env if (use_admin_token and self.admin_token_env) else self.token_env
        )
        if effective_token_env:
            token = os.environ.get(effective_token_env, "").strip()
            if not token:
                raise MrMemUnavailable("MR-Mem authentication environment variable is missing")
            headers["Authorization"] = "Bearer " + token
        body = None if payload is None else json.dumps(
            payload, ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
        request = Request(self.base_url.rstrip("/") + route, data=body, headers=headers)
        try:
            with _opener_for_url(self.base_url).open(request, timeout=self.timeout) as response:
                raw = response.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise MrMemUnavailable("MR-Mem response exceeds limit")
            result = json.loads(raw)
        except HTTPError as exc:
            # Do not expose server body, URLs, credentials or private message text.
            raise MrMemUnavailable(f"MR-Mem HTTP {exc.code}") from None
        except (URLError, OSError, ValueError) as exc:
            raise MrMemUnavailable("MR-Mem transport or JSON failure") from exc
        if not isinstance(result, dict):
            raise MrMemUnavailable("MR-Mem response must be an object")
        return result

    def add(self, *, request_id: str, session_id: str,
            messages: list[dict[str, Any]]) -> dict[str, Any]:
        if not request_id.strip() or not session_id.strip() or not messages:
            raise ValueError("stable request/session IDs and durable messages required")
        if self.api_mode == "truespan_v41":
            norm_messages: list[dict[str, Any]] = []
            for item in messages:
                msg = dict(item)
                ts = msg.get("timestamp")
                if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    secs = float(ts) / 1000.0 if abs(float(ts)) > 1e11 else float(ts)
                    msg["timestamp"] = datetime.fromtimestamp(secs, tz=UTC).isoformat()
                norm_messages.append(msg)
            payload: dict[str, Any] = {
                "request_id": request_id,
                "user_id": self.user_id,
                "session_id": session_id,
                "messages": norm_messages,
            }
            if self.compile_profile:
                payload["compile_profile"] = self.compile_profile
            result = self._request("/v1/memory/add", payload)
            if result.get("status") not in {"committed", "duplicate_replayed"}:
                raise MrMemUnavailable("MR-Mem TrueSpan Add returned unexpected status")
            return {
                "success": True,
                "request_id": request_id,
                "user_id": self.user_id,
                "session_id": session_id,
                **result,
            }
        result = self._request("/add", {"request_id": request_id, "user_id": self.user_id,
                                      "session_id": session_id, "messages": messages})
        if (result.get("success") is not True or any(result.get(k) != v for k, v in
                {"request_id": request_id, "user_id": self.user_id,
                 "session_id": session_id}.items())):
            raise MrMemUnavailable("MR-Mem Add receipt does not match the request")
        return result

    def search(
        self,
        query: str,
        *,
        top_k: int = 20,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        if (not query.strip() or len(query) > 4096
                or type(top_k) is not int or not 1 <= top_k <= 100):
            raise ValueError("MR-Mem query needs 1..4096 characters and top_k in 1..100")
        if self.api_mode == "truespan_v41":
            ts_payload: dict[str, Any] = {
                "user_id": self.user_id,
                "query": query,
                "top_k": top_k,
            }
            if as_of is not None:
                if not isinstance(as_of, str) or not as_of.strip():
                    raise ValueError("MR-Mem as_of must be a nonempty timestamp string")
                ts_payload["as_of"] = as_of.strip()
            if self.decision_mode is not None:
                ts_payload["decision_mode"] = self.decision_mode
            result = self._request("/v1/memory/search", ts_payload)
            if not isinstance(result.get("data"), list) and not isinstance(
                result.get("summaries"), list
            ):
                raise MrMemUnavailable("MR-Mem TrueSpan Search returned malformed items")
            normalized_data = _select_truespan_rows(result, query=query, top_k=top_k)
            return {**result, "data": normalized_data}
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query,
            "top_k": top_k,
        }
        if self.search_mode == "path_a" and self.read_profile is not None:
            payload["profile"] = self.read_profile
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError("MR-Mem as_of must be a nonempty timestamp string")
            payload["as_of"] = as_of.strip()
        result = self._request(
            "/search",
            payload,
            extra_headers={
                "X-MRMem-Policy-Profile": self.policy_profile,
                "X-MRMem-Search-Mode": self.search_mode,
            },
        )
        data = result.get("data")
        if not isinstance(data, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("id"), str)
            or not row["id"].strip() or not isinstance(row.get("content"), str)
            for row in data
        ):
            raise MrMemUnavailable("MR-Mem Search returned malformed items")
        return result

    def discover(
        self,
        query: str,
        *,
        top_k: int = 2,
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Orthogonal V_logic discovery endpoint (never mixed into routine /search)."""
        if (not query.strip() or len(query) > 4096
                or type(top_k) is not int or not 1 <= top_k <= 100):
            raise ValueError("MR-Mem discover query needs 1..4096 characters and top_k in 1..100")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query,
            "top_k": top_k,
        }
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError("MR-Mem as_of must be a nonempty timestamp string")
            payload["as_of"] = as_of.strip()
        result = self._request("/discover", payload)
        if not isinstance(result.get("data"), list):
            raise MrMemUnavailable("MR-Mem Discover returned malformed items")
        return result

    def purge(
        self,
        *,
        session_id: str | None = None,
        record_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Six-layer physical cascade erase bound to this client's user_id."""
        payload: dict[str, Any] = {"user_id": self.user_id}
        if session_id is not None:
            if not isinstance(session_id, str) or not session_id.strip():
                raise ValueError("MR-Mem purge session_id must be a nonempty string")
            payload["session_id"] = session_id.strip()
        if record_ids is not None:
            if not isinstance(record_ids, list) or any(
                not isinstance(r, str) or not r.strip() for r in record_ids
            ):
                raise ValueError("MR-Mem purge record_ids must be a list of nonempty strings")
            payload["record_ids"] = [r.strip() for r in record_ids]
        return self._request("/admin/purge", payload, use_admin_token=True)

    def health(self) -> dict[str, Any]:
        return self._request("/health", None)

    def truespan_search(
        self,
        query: str = "",
        *,
        session_id: str | None = None,
        preset: str = "v4.1_interactive",
        as_of: str | None = None,
        include_proposal_context: bool = False,
        include_inspiration_piggyback: bool = False,
        compile_profile: str | None = None,
        include_spans: bool = True,
        include_noop: bool = False,
        time_from: str | None = None,
        time_to: str | None = None,
        filter_session_id: str | None = None,
        overview_mode: str | None = None,
        include_standing: bool = True,
        decision_mode: str | None = None,
    ) -> dict[str, Any]:
        """TrueSpan v4.1+ `/v1/memory/search` with time-window replay and proposal context."""
        has_time_window = bool(
            (isinstance(time_from, str) and time_from.strip())
            or (isinstance(time_to, str) and time_to.strip())
        )
        q_clean = query.strip()
        if (not q_clean and not has_time_window) or len(query) > 4096:
            raise ValueError(
                "MR-Mem TrueSpan query needs 1..4096 characters (or time_from/time_to)"
            )
        if include_noop and not has_time_window:
            raise ValueError("MR-Mem TrueSpan include_noop=True requires time_from or time_to")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": q_clean,
            "preset": preset,
        }
        if not include_spans:
            payload["include_spans"] = False
        if include_noop:
            payload["include_noop"] = True
        if not include_standing:
            payload["include_standing"] = False
        if time_from is not None and time_from.strip():
            payload["time_from"] = time_from.strip()
        if time_to is not None and time_to.strip():
            payload["time_to"] = time_to.strip()
        if filter_session_id is not None and filter_session_id.strip():
            payload["filter_session_id"] = filter_session_id.strip()
        if overview_mode is not None and overview_mode.strip():
            payload["overview_mode"] = overview_mode.strip()
        if session_id is not None and session_id.strip():
            payload["session_id"] = session_id.strip()
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError("MR-Mem as_of must be a nonempty timestamp string")
            payload["as_of"] = as_of.strip()
        if include_proposal_context:
            payload["include_proposal_context"] = True
        if include_inspiration_piggyback:
            payload["include_inspiration_piggyback"] = True
        if compile_profile is not None and compile_profile.strip():
            payload["compile_profile"] = compile_profile.strip()
        eff_dm = (
            decision_mode.strip().lower()
            if isinstance(decision_mode, str) and decision_mode.strip()
            else self.decision_mode
        )
        if eff_dm is not None:
            if eff_dm not in _VALID_DECISION_MODES:
                raise ValueError(
                    "MR-Mem decision_mode must be 'off', 'uncertain', or 'always'"
                )
            payload["decision_mode"] = eff_dm
        result = self._request("/v1/memory/search", payload)
        if not isinstance(result.get("summaries"), list) or not isinstance(
            result.get("spans"), list
        ):
            raise MrMemUnavailable("MR-Mem TrueSpan search returned malformed payload")
        return result

    def truespan_session_search(
        self,
        query: str = "",
        *,
        match_mode: str = "hybrid",
        session_id: str | None = None,
        time_from: str | None = None,
        time_to: str | None = None,
        msg_from: str | int | None = None,
        msg_to: str | int | None = None,
        recent_turns: int | None = None,
        context_turns: int = 1,
        roles: list[str] | tuple[str, ...] | None = None,
        as_of: str | None = None,
        scope: str | None = None,
        limit: int = 12,
        max_chars: int = 8000,
    ) -> dict[str, Any]:
        """TrueSpan native `/v1/memory/session_search` over unsealed raw dialogue spans."""
        q_clean = query.strip() if isinstance(query, str) else ""
        has_coord = any(
            v is not None and (not isinstance(v, str) or bool(v.strip()))
            for v in (session_id, time_from, time_to, msg_from, msg_to)
        )
        if not q_clean and recent_turns is None and not has_coord:
            raise ValueError(
                "MR-Mem TrueSpan session_search needs a query, recent_turns, or coordinate filter"
            )
        if match_mode not in {"hybrid", "literal", "regex"}:
            raise ValueError("MR-Mem session_search match_mode must be hybrid, literal, or regex")
        if isinstance(context_turns, bool) or not 0 <= int(context_turns) <= 3:
            raise ValueError("MR-Mem session_search context_turns must be in 0..3")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": q_clean,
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
        if msg_from is not None and (not isinstance(msg_from, str) or msg_from.strip()):
            payload["msg_from"] = msg_from.strip() if isinstance(msg_from, str) else int(msg_from)
        if msg_to is not None and (not isinstance(msg_to, str) or msg_to.strip()):
            payload["msg_to"] = msg_to.strip() if isinstance(msg_to, str) else int(msg_to)
        if recent_turns is not None:
            payload["recent_turns"] = int(recent_turns)
        if roles is not None:
            payload["roles"] = [str(r).strip() for r in roles if str(r).strip()]
        if as_of is not None:
            if not isinstance(as_of, str) or not as_of.strip():
                raise ValueError("MR-Mem as_of must be a nonempty timestamp string")
            payload["as_of"] = as_of.strip()
        if scope is not None and scope.strip():
            payload["scope"] = scope.strip()
        result = self._request("/v1/memory/session_search", payload)
        if not isinstance(result.get("windows"), list):
            raise MrMemUnavailable("MR-Mem TrueSpan session_search returned malformed payload")
        return result

    def session_search(
        self,
        query: str = "",
        *,
        match_mode: str = "hybrid",
        session_id: str | None = None,
        time_from: str | None = None,
        time_to: str | None = None,
        msg_from: str | int | None = None,
        msg_to: str | int | None = None,
        recent_turns: int | None = None,
        context_turns: int = 1,
        roles: list[str] | tuple[str, ...] | None = None,
        as_of: str | None = None,
        scope: str | None = None,
        limit: int = 12,
        max_chars: int = 8000,
    ) -> dict[str, Any]:
        """Alias forwarding to TrueSpan `/v1/memory/session_search`."""
        return self.truespan_session_search(
            query=query,
            match_mode=match_mode,
            session_id=session_id,
            time_from=time_from,
            time_to=time_to,
            msg_from=msg_from,
            msg_to=msg_to,
            recent_turns=recent_turns,
            context_turns=context_turns,
            roles=roles,
            as_of=as_of,
            scope=scope,
            limit=limit,
            max_chars=max_chars,
        )

    def truespan_add(
        self,
        *,
        request_id: str,
        session_id: str,
        messages: list[dict[str, Any]],
        inline_proposal: Mapping[str, Any] | None = None,
        compile_profile: str | None = None,
        source_kind: str | None = None,
        window_sha256: str | None = None,
        defer_compile: bool = False,
    ) -> dict[str, Any]:
        """TrueSpan v4.1+ `/v1/memory/add` carrying raw messages and optional `inline_proposal`."""
        if not request_id.strip() or not session_id.strip() or not messages:
            raise ValueError("stable request/session IDs and durable messages required")
        payload: dict[str, Any] = {
            "request_id": request_id.strip(),
            "user_id": self.user_id,
            "session_id": session_id.strip(),
            "messages": messages,
        }
        if inline_proposal is not None:
            payload["inline_proposal"] = dict(inline_proposal)
        if compile_profile is not None and compile_profile.strip():
            payload["compile_profile"] = compile_profile.strip()
        if source_kind is not None and source_kind.strip():
            payload["source_kind"] = source_kind.strip()
        if window_sha256 is not None and window_sha256.strip():
            payload["window_sha256"] = window_sha256.strip()
        if defer_compile:
            payload["defer_compile"] = True
        extra_headers: dict[str, str] | None = (
            {"X-MRMem-Compile-Profile": compile_profile.strip()}
            if compile_profile and compile_profile.strip()
            else None
        )
        result = self._request("/v1/memory/add", payload, extra_headers=extra_headers)
        if result.get("status") not in ("committed", "duplicate_replayed"):
            raise MrMemUnavailable("MR-Mem TrueSpan Add returned unexpected status")
        return result

    def truespan_sleep(
        self,
        *,
        as_of: str | None = None,
        auto_wire_high_conf_after: bool = False,
        discover_inspirations: bool = False,
        inspiration_mode: str = "dream",
    ) -> dict[str, Any]:
        """TrueSpan v4.1+ `/v1/memory/sleep` consolidation, audit & inspiration discovery."""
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
        return self._request("/v1/memory/sleep", payload)

    def sleep(
        self,
        *,
        as_of: str | None = None,
        auto_wire_high_conf_after: bool = False,
        discover_inspirations: bool = False,
        inspiration_mode: str = "dream",
    ) -> dict[str, Any]:
        """Alias forwarding to TrueSpan `/v1/memory/sleep`."""
        return self.truespan_sleep(
            as_of=as_of,
            auto_wire_high_conf_after=auto_wire_high_conf_after,
            discover_inspirations=discover_inspirations,
            inspiration_mode=inspiration_mode,
        )

    def truespan_sleep_prepare(
        self,
        *,
        as_of: str | None = None,
        discover_inspirations: bool = True,
        discover_tree_sops: bool = True,
        inspiration_mode: str = "dream",
        max_tasks: int = 1,
    ) -> dict[str, Any]:
        """Pull next agent-curated sleep packet via `/v1/memory/sleep/prepare`."""
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "discover_inspirations": bool(discover_inspirations),
            "discover_tree_sops": bool(discover_tree_sops),
            "inspiration_mode": inspiration_mode.strip().lower() or "dream",
            "max_tasks": max(1, min(8, int(max_tasks))),
        }
        if as_of is not None and as_of.strip():
            payload["as_of"] = as_of.strip()
        return self._request("/v1/memory/sleep/prepare", payload)

    def truespan_sleep_commit(
        self,
        job_id: str,
        results: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
    ) -> dict[str, Any]:
        """Commit agent-curated sleep decisions via `/v1/memory/sleep/commit`."""
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("MR-Mem sleep_commit job_id must be a nonempty string")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "job_id": job_id.strip(),
            "results": [dict(r) for r in results],
        }
        return self._request("/v1/memory/sleep/commit", payload)

    def reserve_inspiration(
        self,
        wake_id: str,
        *,
        lease_ttl_minutes: int = 30,
        now: str | None = None,
    ) -> dict[str, Any]:
        """Atomically reserve one pending TrueSpan inspiration material for ``wake_id``."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            raise ValueError("MR-Mem wake_id must be a nonempty string")
        if (
            isinstance(lease_ttl_minutes, bool)
            or not isinstance(lease_ttl_minutes, int)
            or lease_ttl_minutes < 1
        ):
            raise ValueError("MR-Mem lease_ttl_minutes must be a positive integer")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "wake_id": wake_id.strip(),
            "lease_ttl_minutes": lease_ttl_minutes,
        }
        if now is not None and now.strip():
            payload["now"] = now.strip()
        result = self._request("/v1/memory/inspirations/reserve", payload)
        if result.get("ok") is not True:
            raise MrMemUnavailable("MR-Mem inspiration reserve returned unexpected status")
        mat = result.get("material")
        if mat is not None and (
            not isinstance(mat, dict)
            or not isinstance(mat.get("material_id"), str)
            or not mat["material_id"].strip()
            or not isinstance(mat.get("content"), str)
            or not mat["content"].strip()
        ):
            raise MrMemUnavailable("MR-Mem inspiration reserve returned malformed material")
        return result

    def consume_inspiration_for_wake(
        self,
        wake_id: str,
        *,
        now: str | None = None,
        as_of: str | None = None,
        verify_only: bool = False,
    ) -> dict[str, Any]:
        """Atomically revalidate H1 support and consume the inspiration lease for ``wake_id``."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            raise ValueError("MR-Mem wake_id must be a nonempty string")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "wake_id": wake_id.strip(),
        }
        if now is not None and now.strip():
            payload["now"] = now.strip()
        if as_of is not None and as_of.strip():
            payload["as_of"] = as_of.strip()
        if verify_only:
            payload["verify_only"] = True
        result = self._request("/v1/memory/inspirations/consume", payload)
        if result.get("ok") is not True:
            raise MrMemUnavailable("MR-Mem inspiration consume returned unexpected status")
        return result

    def release_inspiration_for_wake(self, wake_id: str) -> dict[str, Any]:
        """Release a reserved TrueSpan inspiration lease held by ``wake_id`` back to PENDING."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            raise ValueError("MR-Mem wake_id must be a nonempty string")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "wake_id": wake_id.strip(),
        }
        result = self._request("/v1/memory/inspirations/release", payload)
        if result.get("ok") is not True:
            raise MrMemUnavailable("MR-Mem inspiration release returned unexpected status")
        return result

    def dismiss_inspiration(
        self,
        material_id: str,
        *,
        reason: str = "user_dismissed",
        narrow_only: bool = False,
    ) -> dict[str, Any]:
        """Dismiss a TrueSpan inspiration material (broad or narrow REJECTED_DERIVATION)."""
        if not isinstance(material_id, str) or not material_id.strip():
            raise ValueError("MR-Mem material_id must be a nonempty string")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "material_id": material_id.strip(),
            "reason": reason.strip() or "user_dismissed",
        }
        if narrow_only:
            payload["narrow_only"] = True
        result = self._request("/v1/memory/inspirations/dismiss", payload)
        if result.get("ok") is not True:
            raise MrMemUnavailable("MR-Mem inspiration dismiss returned unexpected status")
        return result

    def reopen_inspiration_rejection(
        self,
        rejection_id: str,
        *,
        authority_ref: str = "user",
    ) -> dict[str, Any]:
        """Lift a narrow derivation rejection via `/v1/memory/inspirations/reopen`."""
        if not isinstance(rejection_id, str) or not rejection_id.strip():
            raise ValueError("MR-Mem rejection_id must be a nonempty string")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "rejection_id": rejection_id.strip(),
            "authority_ref": authority_ref.strip() or "user",
        }
        result = self._request("/v1/memory/inspirations/reopen", payload)
        if result.get("ok") is not True:
            raise MrMemUnavailable("MR-Mem inspiration reopen returned unexpected status")
        return result

    def flush(self) -> dict[str, Any]:
        # The current core HTTP flush is instance-wide, even if user_id is supplied.
        if not self.exclusive_instance:
            raise ValueError("MR-Mem HTTP Flush requires an explicitly exclusive instance")
        return self._request("/admin/flush", {}, use_admin_token=True)
