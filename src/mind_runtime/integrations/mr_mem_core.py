"""User-bound client for the current MR-Mem core's HTTP contract.

Search results are derived context. Their result locators are not raw evidence.
No optional MR-Mem implementation package is imported by MR.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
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
            result = self._request("/v1/memory/search", ts_payload)
            raw_data = result.get("data")
            if not isinstance(raw_data, list):
                raise MrMemUnavailable("MR-Mem TrueSpan Search returned malformed items")
            normalized_data: list[dict[str, Any]] = []
            for row in raw_data:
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
                normalized_data.append({**row, "id": raw_id, "content": raw_content})
                if len(normalized_data) >= top_k:
                    break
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
        query: str,
        *,
        session_id: str | None = None,
        preset: str = "v4.1_interactive",
        as_of: str | None = None,
        include_proposal_context: bool = False,
        include_inspiration_piggyback: bool = False,
        compile_profile: str | None = None,
    ) -> dict[str, Any]:
        """TrueSpan v4.1+ `/v1/memory/search` with optional pre-turn proposal context."""
        if not query.strip() or len(query) > 4096:
            raise ValueError("MR-Mem TrueSpan query needs 1..4096 characters")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "query": query.strip(),
            "preset": preset,
        }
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
        result = self._request("/v1/memory/search", payload)
        if not isinstance(result.get("summaries"), list) or not isinstance(
            result.get("spans"), list
        ):
            raise MrMemUnavailable("MR-Mem TrueSpan search returned malformed payload")
        return result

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
    ) -> dict[str, Any]:
        """Idempotently consume the TrueSpan inspiration lease held by ``wake_id``."""
        if not isinstance(wake_id, str) or not wake_id.strip():
            raise ValueError("MR-Mem wake_id must be a nonempty string")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "wake_id": wake_id.strip(),
        }
        if now is not None and now.strip():
            payload["now"] = now.strip()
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
    ) -> dict[str, Any]:
        """Dismiss a TrueSpan inspiration material (PENDING/RESERVED/CONSUMED -> DISMISSED)."""
        if not isinstance(material_id, str) or not material_id.strip():
            raise ValueError("MR-Mem material_id must be a nonempty string")
        payload: dict[str, Any] = {
            "user_id": self.user_id,
            "material_id": material_id.strip(),
            "reason": reason.strip() or "user_dismissed",
        }
        result = self._request("/v1/memory/inspirations/dismiss", payload)
        if result.get("ok") is not True:
            raise MrMemUnavailable("MR-Mem inspiration dismiss returned unexpected status")
        return result

    def flush(self) -> dict[str, Any]:
        # The current core HTTP flush is instance-wide, even if user_id is supplied.
        if not self.exclusive_instance:
            raise ValueError("MR-Mem HTTP Flush requires an explicitly exclusive instance")
        return self._request("/admin/flush", {}, use_admin_token=True)
