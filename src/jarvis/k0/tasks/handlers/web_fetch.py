"""``web.fetch``: pull one URL into the workspace.

Provider order, as decided for this codebase:

1. the official DeepSeek Fetch API through ``packaging/search.py`` — it returns
   already-extracted Markdown and never hands raw HTML to the caller;
2. stdlib HTTP(S) as a fallback, restricted by a content-type allowlist and a
   hard byte ceiling (we read ``ceiling + 1`` bytes and refuse, never truncate).

Both paths go through the same admission checks:

- only ``http``/``https``;
- no userinfo in the URL, no non-standard port outside {80, 443, 8080, 8443};
- the host must resolve to public addresses only — loopback, private, link-local,
  multicast, reserved and unspecified targets are refused (SSRF guard);
- the final URL after redirects is re-checked with the same rules;
- the declared content type must be in :data:`CONTENT_TYPES` (or the task's
  narrower ``accept`` list);
- ``network`` must be declared on the task or the job is refused before any DNS
  lookup happens.

The body is written to ``params["dest"]`` inside the job directory; the response
metadata goes to ``<dest>.meta.json`` so the next thinking round can see where
the bytes came from.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..contract import unknown_param_detail
from ..errors import TaskFailure, TaskRejected
from ..outcome import Outcome

KIND = "web.fetch"

PARAM_KEYS = frozenset({"url", "dest", "accept", "note"})

CONTENT_TYPES = frozenset(
    {
        "text/html",
        "text/plain",
        "text/markdown",
        "text/xml",
        "text/csv",
        "application/json",
        "application/xml",
        "application/xhtml+xml",
        "application/rss+xml",
        "application/atom+xml",
        "application/ld+json",
    }
)
ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_PORTS = frozenset({80, 443, 8080, 8443})
MAX_URL_CHARS = 2048
USER_AGENT = "JARVIS-K0/1.0 (+k0.web.fetch)"
REDIRECT_LIMIT = 5
SOCKET_TIMEOUT_S = 20.0


@dataclass
class FetchResult:
    """What a fetcher returns: body plus provenance."""

    url: str
    final_url: str
    status: int
    content_type: str
    body: bytes
    provider: str
    headers: dict[str, str] = field(default_factory=dict)


class HttpFetcher:
    """Default fetcher: DeepSeek Fetch API first, capped stdlib HTTP second."""

    name = "deepseek+urllib"

    def __init__(self) -> None:
        self._search_module: Any = None
        self._search_loaded = False

    # -- provider 1: DeepSeek Fetch API --------------------------------
    def _search(self) -> Any:
        if not self._search_loaded:
            self._search_loaded = True
            try:  # packaging/ lives outside the installed jarvis package
                import search as _search  # type: ignore[import-not-found]
            except Exception:
                _search = None
            self._search_module = _search
        return self._search_module

    def _deepseek(self, url: str, *, max_bytes: int) -> FetchResult | None:
        module = self._search()
        if module is None or not hasattr(module, "fetch"):
            return None
        try:
            text = module.fetch(url, timeout=int(min(SOCKET_TIMEOUT_S, 15)))
        except Exception:
            return None
        if not isinstance(text, str) or not text:
            return None
        body = text.encode("utf-8")
        if len(body) > max_bytes:
            raise TaskFailure(
                "output_too_large",
                f"deepseek fetch returned {len(body)} bytes, ceiling {max_bytes}",
                effect_applied=False,
            )
        return FetchResult(
            url=url,
            final_url=url,
            status=200,
            content_type="text/markdown; charset=utf-8",
            body=body,
            provider="deepseek-fetch",
        )

    # -- provider 2: stdlib HTTP ---------------------------------------
    def _direct(self, url: str, *, max_bytes: int, timeout_s: float) -> FetchResult:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept": ", ".join(sorted(CONTENT_TYPES))},
        )
        try:
            with urllib.request.urlopen(request, timeout=max(1.0, timeout_s)) as response:
                status = int(getattr(response, "status", 200))
                final_url = response.geturl()
                headers = {key.lower(): value for key, value in response.headers.items()}
                content_type = (response.headers.get_content_type() or "").lower()
                raw = response.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            raise TaskFailure(
                "http_error", f"HTTP {exc.code} for {url}", effect_applied=False
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TaskFailure(
                "network_error", f"{type(exc).__name__}: {exc}", effect_applied=False
            ) from exc
        if len(raw) > max_bytes:
            raise TaskFailure(
                "output_too_large",
                f"body exceeds the {max_bytes} byte ceiling; refusing to truncate",
                effect_applied=False,
            )
        return FetchResult(
            url=url,
            final_url=final_url,
            status=status,
            content_type=content_type,
            body=raw,
            provider="urllib",
            headers=headers,
        )

    def fetch(
        self, url: str, *, max_bytes: int, timeout_s: float = SOCKET_TIMEOUT_S
    ) -> FetchResult:
        assert_public_url(url)
        result = self._deepseek(url, max_bytes=max_bytes)
        if result is not None:
            assert_public_url(result.final_url)
            return result
        result = self._direct(url, max_bytes=max_bytes, timeout_s=timeout_s)
        assert_public_url(result.final_url)
        return result


def _parse_url(url: str) -> urllib.parse.SplitResult:
    if not isinstance(url, str) or not url:
        raise TaskRejected("invalid_url", "url must be a non-empty string")
    if len(url) > MAX_URL_CHARS:
        raise TaskRejected("invalid_url", f"url exceeds {MAX_URL_CHARS} chars")
    if any(ch in url for ch in ("\n", "\r", "\x00", " ")):
        raise TaskRejected("invalid_url", "url contains whitespace or control characters")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise TaskRejected("invalid_url", f"scheme {parsed.scheme!r} is not http(s)")
    if parsed.username or parsed.password:
        raise TaskRejected("invalid_url", "credentials in the URL are not allowed")
    if not parsed.hostname:
        raise TaskRejected("invalid_url", "url has no host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise TaskRejected("invalid_url", f"bad port: {exc}") from exc
    if port is not None and port not in ALLOWED_PORTS:
        raise TaskRejected("invalid_url", f"port {port} is not allowed")
    return parsed


def assert_public_url(url: str) -> None:
    """Refuse URLs that point back into the host or its private networks."""

    parsed = _parse_url(url)
    host = parsed.hostname or ""
    addresses: set[str] = set()
    try:
        addresses.add(str(ipaddress.ip_address(host)))
    except ValueError:
        try:
            info = socket.getaddrinfo(
                host, parsed.port or (443 if parsed.scheme == "https" else 80)
            )
        except socket.gaierror as exc:
            raise TaskFailure(
                "dns_error", f"cannot resolve {host}: {exc}", effect_applied=False
            ) from exc
        for item in info:
            addresses.add(str(item[4][0]))
    for address in addresses:
        try:
            parsed_address = ipaddress.ip_address(address)
        except ValueError as exc:  # pragma: no cover - getaddrinfo always returns literals
            raise TaskRejected("invalid_url", f"unparsable address {address!r}") from exc
        if not _is_public(parsed_address):
            raise TaskRejected(
                "private_address", f"{host} resolves to non-public address {address}"
            )


def _is_public(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if address.is_private or address.is_loopback or address.is_link_local:
        return False
    if address.is_multicast or address.is_reserved or address.is_unspecified:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _is_public(address.ipv4_mapped)
        if address.is_site_local:
            return False
    return True


def validate(params: Mapping[str, Any], *, max_output_bytes: int) -> None:
    unknown = sorted(set(params) - PARAM_KEYS)
    if unknown:
        raise TaskRejected(
            "unknown_param",
            unknown_param_detail(unknown, KIND),
        )

    url = params.get("url")
    if not isinstance(url, str):
        raise TaskRejected("invalid_url", "url must be a string")
    _parse_url(url)

    dest = params.get("dest")
    if not isinstance(dest, str) or not dest:
        raise TaskRejected("invalid_dest", "dest must be a non-empty workspace-relative path")
    if dest.startswith("/") or ".." in dest.split("/"):
        raise TaskRejected("invalid_dest", "dest must stay inside the job workspace")

    accept = params.get("accept")
    if accept is not None:
        if not isinstance(accept, list) or not accept:
            raise TaskRejected("invalid_accept", "accept must be a non-empty list of content types")
        for item in accept:
            if not isinstance(item, str) or item.lower() not in CONTENT_TYPES:
                raise TaskRejected("invalid_accept", f"content type {item!r} is not allowlisted")

    note = params.get("note", "")
    if not isinstance(note, str) or len(note) > 512:
        raise TaskRejected("invalid_note", "note must be a string of at most 512 chars")


def run(context: Any) -> Outcome:
    params = context.params
    if not context.network:
        raise TaskRejected("network_not_declared", "web.fetch requires network=true on the task")

    url = params["url"]
    dest = params["dest"]
    accept = [item.lower() for item in (params.get("accept") or [])]
    allowed = set(accept) if accept else set(CONTENT_TYPES)

    context.guard()
    fetcher = context.fetcher or HttpFetcher()
    started = time.monotonic()
    try:
        fetched = fetcher.fetch(
            url,
            max_bytes=context.max_output_bytes,
            timeout_s=max(1.0, min(SOCKET_TIMEOUT_S, context.remaining())),
        )
    except TaskRejected:
        raise
    except TaskFailure:
        raise
    except Exception as exc:  # noqa: BLE001 - fetcher seam must not leak internals
        raise TaskFailure("fetch_failed", f"{type(exc).__name__}", effect_applied=False) from exc
    duration_ms = int((time.monotonic() - started) * 1000)
    context.guard()

    content_type = (fetched.content_type or "").split(";")[0].strip().lower()
    if not content_type:
        raise TaskRejected("content_type_missing", f"{fetched.final_url} returned no content type")
    if content_type not in allowed:
        raise TaskRejected(
            "content_type_refused",
            f"{content_type} is not in the allowlist {sorted(allowed)}",
        )
    if fetched.status < 200 or fetched.status >= 300:
        raise TaskFailure("http_status", f"status {fetched.status}", effect_applied=False)
    if len(fetched.body) > context.max_output_bytes:
        raise TaskFailure(
            "output_too_large",
            f"{len(fetched.body)} > {context.max_output_bytes}",
            effect_applied=False,
        )

    digest = hashlib.sha256(fetched.body).hexdigest()
    context.mark_effect()
    # The fetched body is a per-job artifact: it lands in the job's private
    # directory, never in the shared shadow root, so two jobs can never
    # overwrite each other's evidence.
    private = context.private
    private.write(dest, fetched.body, mode="upsert")
    meta = {
        "url": url,
        "final_url": fetched.final_url,
        "status": fetched.status,
        "content_type": fetched.content_type,
        "provider": fetched.provider,
        "bytes": len(fetched.body),
        "sha256": digest,
        "dest": dest,
        "fetched_ms": duration_ms,
        "job_id": context.job_id,
    }
    private.write(
        f"{dest}.meta.json",
        json.dumps(meta, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8"),
        mode="upsert",
    )

    result = dict(meta)
    result["headers"] = {
        key: value
        for key, value in (fetched.headers or {}).items()
        if key in {"content-type", "content-length", "last-modified", "etag", "cache-control"}
    }
    result["dest_rel"] = private.full(dest)
    result["meta_rel"] = private.full(f"{dest}.meta.json")
    return Outcome(result=result, output_bytes=len(fetched.body), effect_applied=True)
