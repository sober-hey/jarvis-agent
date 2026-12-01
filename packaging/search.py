"""Bounded, failure-tolerant internet search for JARVIS.

Provider chain, first non-empty answer wins:
  1. DeepSeek Search API (POST https://api.deepseek.com/v1/tools/search) — only
     when a dedicated search key is configured (the model relay, 77api, has no
     search endpoint, so the chat key is never sent here).
  2. 360 Search and Sogou web results (HTML, no key; reachable from mainland
     hosts where the DDGS backends time out).
  3. DuckDuckGo DDGS.

Key configuration (choose one, in priority order):
  1. Environment variable  DEEPSEEK_SEARCH_KEY=sk-...
  2. File                  DEEPSEEK_SEARCH_KEY_FILE=/path/to/file   (path in env)
  3. Default file          ~/.jarvis/deepseek-search.key
The chat key (~/.jarvis/api.key) is deliberately NOT a fallback: it belongs to
the model relay and must not be sent to another provider.
Without a search key the chain starts at the keyless HTML providers.

Fetch API (POST https://api.deepseek.com/v1/tools/fetch) is also exposed as
``fetch(url)`` → Markdown string.  It uses the same key resolution.
"""

from __future__ import annotations

import html
import ipaddress
import json
import os
import re
import socket
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from typing import Any

_TIMEOUT = 15
_DS_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
_DS_FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
_MAX_RESPONSE_BYTES = 2_000_000  # 2 MB safety cap
_TOTAL_BUDGET = 45  # seconds across the whole provider chain
_TOPUP_TIMEOUT = 5  # per provider once some rows are already collected
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)
_SO360_URL = "https://www.so.com/s?q="
_SOGOU_URL = "https://www.sogou.com/web?query="
_HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def _public_fetch_url(value: str) -> bool:
    """Check canonical HTTPS URL syntax and reject local/IP-style authorities.

    This does not establish that a hostname exists, resolves publicly, or remains
    public through DeepSeek-side DNS resolution or redirects. IP spelling
    rejection follows packaging/shortcut_studio.py at
    watch-api-20261109T190903+0800-4b47a3f3 (commit 2ff5fd7b).
    """
    if any(unicodedata.category(ch)[0] in "CZ" for ch in value) or "\\" in value:
        return False
    try:
        parts = urllib.parse.urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    if (parts.scheme != "https" or not parts.netloc or "@" in parts.netloc
            or parts.netloc.endswith(":") or port not in (None, 443)):
        return False
    host = parts.hostname
    if not host or "%" in host or "[" in parts.netloc or "]" in parts.netloc:
        return False
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False
    labels = ascii_host.split(".")
    if (len(labels) < 2 or len(ascii_host) > 253
            or not all(_HOST_LABEL.fullmatch(label) for label in labels)):
        return False
    if ascii_host in {"localhost"} or ascii_host.endswith((".localhost", ".local", ".internal")):
        return False
    # Reject numeric, octal and hexadecimal IPv4 spellings, including mixed forms.
    if all(re.fullmatch(r"(?:[0-9]+|0[xX][0-9a-fA-F]+)", label) for label in labels):
        return False
    try:
        if not ipaddress.ip_address(ascii_host).is_global:
            return False
    except ValueError:
        pass
    netloc = ascii_host + (":%d" % port if port is not None else "")
    rebuilt = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    prefix, separator, tail = value.partition("://")
    normalized = parts.scheme + separator + ascii_host + parts.netloc[len(host):] + tail[len(parts.netloc):]
    return bool(separator and prefix.lower() == parts.scheme and rebuilt == normalized)


# ---------------------------------------------------------------------------
# Key resolution
# ---------------------------------------------------------------------------

def _resolve_key() -> str | None:
    """Return the DeepSeek API key to use, or None to fall back to DDGS."""
    # 1. Explicit env var
    v = os.environ.get("DEEPSEEK_SEARCH_KEY", "").strip()
    if v:
        return v
    # 2. Path supplied via env
    path_env = os.environ.get("DEEPSEEK_SEARCH_KEY_FILE", "").strip()
    if path_env:
        try:
            v = Path(path_env).expanduser().read_text().strip()
            if v:
                return v
        except OSError:
            pass
    # 3. Dedicated search key file
    dedicated = Path("~/.jarvis/deepseek-search.key").expanduser()
    try:
        v = dedicated.read_text().strip()
        if v:
            return v
    except OSError:
        pass
    return None


# ---------------------------------------------------------------------------
# DeepSeek Search + Fetch
# ---------------------------------------------------------------------------

def _ds_request(url: str, payload: dict[str, Any], key: str, *, timeout: float = _TIMEOUT, max_response_bytes: int = _MAX_RESPONSE_BYTES, with_status: bool = False) -> Any:
    """POST to a DeepSeek tools endpoint, return parsed JSON body."""
    data = json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": "JARVIS/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read(max_response_bytes + 1)
        http_status = resp.status if with_status else None
    if len(body) > max_response_bytes:
        raise ValueError("response_too_large")
    parsed = json.loads(body)
    return {"http_status": http_status, "body": parsed} if with_status else parsed


def _ds_fetch_success(status, body):
    # Official successful Fetch returns {content: str, title: str}, no body status.
    # Transport HTTP is authoritative; any explicit contradictory body field rejects.
    return (type(status) is int and 200 <= status < 300 and isinstance(body, dict)
            and isinstance(body.get("content"), str) and bool(body["content"].strip())
            and isinstance(body.get("title"), str)
            and body.get("success", True) is True and "error" not in body
            and ("status" not in body or body["status"] in ("ok", "success", "completed"))
            and ("status_code" not in body or type(body["status_code"]) is int and 200 <= body["status_code"] < 300)
            and ("code" not in body or body["code"] in (0, 200, "ok", "success")))



def search_official(query: str, max_results: int = 5) -> list[dict[str, str]]:
    """DeepSeek only. Preserve failure types for callers; never use HTML fallback."""
    key = _resolve_key()
    if not key:
        raise RuntimeError("DeepSeek search key unavailable")
    max_results = min(max(1, max_results), 50)
    body = _ds_request(_DS_SEARCH_URL, {"query": query, "count": max_results}, key)
    rows = body if isinstance(body, list) else body.get("results") or body.get("data") or []
    if not isinstance(rows, list):
        raise ValueError("invalid DeepSeek search response")
    return [{"title": str(r.get("title") or ""), "url": str(r.get("url") or ""),
             "snippet": str(r.get("snippet") or r.get("content") or "")}
            for r in rows[:max_results] if isinstance(r, dict)]


def _ds_search_attempt(query: str, max_results: int, key: str, output: Queue) -> None:
    try:
        count = min(max(1, max_results), 50)
        body = _ds_request(_DS_SEARCH_URL, {"query": query, "count": count}, key)
        # DeepSeek returns a top-level list or {"results": [...]}
        rows = body if isinstance(body, list) else body.get("results") or body.get("data") or []
        normalized = [
            {
                "title": str(r.get("title") or ""),
                "url": str(r.get("url") or ""),
                "snippet": str(r.get("snippet") or r.get("content") or ""),
            }
            for r in rows[:max_results]
            if isinstance(r, dict)
        ]
        output.put(normalized if normalized else None)
    except Exception:
        output.put(None)


_DNS_TIMEOUT = 2.0
_CGNAT = ipaddress.ip_network('100.64.0.0/10')


def _fetch_dns_preflight(url: str) -> None:
    """Local defense in depth; DeepSeek performs the actual fetch remotely."""
    host = urllib.parse.urlsplit(url).hostname
    result: Queue[tuple[list[Any] | None, Exception | None]] = Queue(maxsize=1)
    def resolve() -> None:
        try:
            result.put((socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM), None))
        except Exception as exc:
            result.put((None, exc))
    Thread(target=resolve, daemon=True, name='fetch-dns-preflight').start()
    try:
        answers, error = result.get(timeout=_DNS_TIMEOUT)
    except Empty:
        raise TimeoutError('DNS preflight timed out') from None
    if error is not None:
        raise error
    if not answers:
        raise ValueError('DNS preflight returned no addresses')
    for family, _, _, _, sockaddr in answers:
        if family not in (socket.AF_INET, socket.AF_INET6):
            raise ValueError('DNS preflight returned unsupported address family')
        address = ipaddress.ip_address(sockaddr[0])
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        if (address.is_private or address.is_loopback or address.is_link_local
                or address.is_reserved or address.is_multicast or address.is_unspecified
                or (isinstance(address, ipaddress.IPv4Address) and address in _CGNAT)):
            raise ValueError('DNS preflight rejected nonpublic address')


def fetch_official_receipt(url: str, key: str, *, timeout: float = _TIMEOUT,
                           max_response_bytes: int = _MAX_RESPONSE_BYTES) -> dict:
    """Company Fetch transport with production URL and DNS boundaries, plus HTTP receipt."""
    if not isinstance(url, str) or not _public_fetch_url(url):
        raise ValueError('public HTTPS URL required')
    _fetch_dns_preflight(url)
    return _ds_request(_DS_FETCH_URL, {'url': url}, key, with_status=True,
                       timeout=timeout, max_response_bytes=max_response_bytes)


def fetch_official(url: str) -> str | None:
    """DeepSeek Fetch accepts only canonical HTTPS URLs on public DNS names."""
    if not isinstance(url, str) or not _public_fetch_url(url):
        raise ValueError('public HTTPS URL required')
    key = _resolve_key()
    if not key:
        raise RuntimeError('DeepSeek search key unavailable')
    _fetch_dns_preflight(url)
    body = _ds_request(_DS_FETCH_URL, {'url': url}, key)
    if not isinstance(body, dict):
        raise ValueError('invalid DeepSeek fetch response')
    content = str(body.get('content') or '')
    return content or None


def fetch(url: str, *, timeout: int = _TIMEOUT) -> str | None:
    """Fetch a URL via DeepSeek Fetch API, return Markdown string or None.

    Returns None when no DeepSeek key is available or the call fails.
    """
    if not isinstance(url, str) or not url.strip():
        return None
    key = _resolve_key()
    if not key:
        return None
    try:
        body = _ds_request(_DS_FETCH_URL, {"url": url}, key)
        # Response: {"title": "...", "content": "..."}
        parts: list[str] = []
        if body.get("title"):
            parts.append(f"# {body['title']}\n")
        if body.get("content"):
            parts.append(str(body["content"]))
        return "\n".join(parts) or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Keyless HTML providers (360, Sogou)
# ---------------------------------------------------------------------------

def _get_html(url: str) -> str:
    req = urllib.request.Request(
        url, headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"}
    )
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        raw = resp.read(_MAX_RESPONSE_BYTES)
        charset = resp.headers.get_content_charset() if resp.headers else None
    return raw.decode(charset or "utf-8", errors="replace")


def _plain(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", "", fragment)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _absolute(url: str, base: str) -> str:
    return urllib.parse.urljoin(base, html.unescape(url))


def _parse_so360(page: str, max_results: int) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for block in re.split(r'<li\s+class=["\']res-list["\']', page)[1:]:
        title = re.search(
            r'<h3[^>]*class=["\']res-title[^"\']*["\'][^>]*>\s*<a\s([^>]*)>(.*?)</a>', block, re.S
        )
        if not title:
            continue
        attrs = title.group(1)
        real = re.search(r'data-mdurl="([^"]+)"', attrs) or re.search(r'href="([^"]+)"', attrs)
        summary = re.search(
            r'<(?:span|p|div) class="(?:res-list-summary|res-desc)[^"]*"[^>]*>(.*?)</(?:span|p|div)>',
            block,
            re.S,
        )
        url = _absolute(real.group(1), "https://www.so.com/") if real else ""
        if url:
            rows.append(
                {
                    "title": _plain(title.group(2)),
                    "url": url,
                    "snippet": _plain(summary.group(1)) if summary else "",
                }
            )
        if len(rows) >= max_results:
            break
    return rows


def _parse_sogou(page: str, max_results: int) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for block in re.split(r'<div\s+class=["\']vrwrap', page)[1:]:
        title = re.search(
            r'<h3[^>]*class=["\']vr-title[^"\']*["\'][^>]*>.*?<a\s([^>]*)>(.*?)</a>', block, re.S
        )
        if not title:
            continue
        link = re.search(r'href="([^"]+)"', title.group(1))
        real = re.search(r'data-url="(https?://[^"]+)"', block)
        summary = re.search(r'id="cacheresult_summary_\d+"[^>]*>(.*?)</div>', block, re.S) or re.search(
            r'<(?:p|div) class="(?:str_info|star-wiki|text-layout)[^"]*"[^>]*>(.*?)</(?:p|div)>', block, re.S
        )
        url = real.group(1) if real else (_absolute(link.group(1), "https://www.sogou.com/") if link else "")
        if url:
            rows.append(
                {
                    "title": _plain(title.group(2)),
                    "url": html.unescape(url),
                    "snippet": _plain(summary.group(1)) if summary else "",
                }
            )
        if len(rows) >= max_results:
            break
    return rows


def _html_attempt(base: str, parser: Any, query: str, max_results: int, output: Queue) -> None:
    try:
        page = _get_html(base + urllib.parse.quote(query))
        rows = parser(page, max_results)
        output.put(rows if rows else None)
    except Exception:
        output.put(None)


def _so360_attempt(query: str, max_results: int, output: Queue) -> None:
    _html_attempt(_SO360_URL, _parse_so360, query, max_results, output)


def _sogou_attempt(query: str, max_results: int, output: Queue) -> None:
    _html_attempt(_SOGOU_URL, _parse_sogou, query, max_results, output)


# ---------------------------------------------------------------------------
# DDGS fallback
# ---------------------------------------------------------------------------

def _ddgs_attempt(query: str, max_results: int, output: Queue) -> None:
    try:
        from ddgs import DDGS  # type: ignore[import]

        rows = DDGS(timeout=_TIMEOUT).text(query, max_results=max_results)
        normalized = [
            {
                "title": str(row.get("title") or ""),
                "url": str(row.get("href") or row.get("url") or ""),
                "snippet": str(row.get("body") or row.get("snippet") or ""),
            }
            for row in rows[:max_results]
            if isinstance(row, dict)
        ]
        output.put(normalized if normalized else None)
    except Exception:
        output.put(None)


# ---------------------------------------------------------------------------
# Public search() — same signature as before
# ---------------------------------------------------------------------------

def search(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    """Walk the provider chain; each provider gets a 15 s deadline and one retry.

    DeepSeek Search runs first only when a dedicated key exists; an exhausted or
    failing provider (e.g. HTTP 402) falls through to 360, Sogou, then DDGS.
    The whole chain stops after _TOTAL_BUDGET seconds.
    The returned list always has the normalized shape: [{title, url, snippet}].
    """
    if not isinstance(query, str) or not query.strip():
        return []
    if isinstance(max_results, bool) or not isinstance(max_results, int) or max_results <= 0:
        return []

    key = _resolve_key()
    chain: list[Any] = []
    if key:
        chain.append(lambda q, n, out: _ds_search_attempt(q, n, key, out))
    chain.extend(_WEB_PROVIDERS[name] for name in _WEB_ORDER)

    # A provider that answers with fewer rows than asked (360 often leads with
    # one answer card) is topped up from the next provider, deduped by URL.
    collected: list[dict[str, Any]] = []
    seen: set[str] = set()
    deadline = time.monotonic() + _TOTAL_BUDGET
    for attempt_fn in chain:
        # Topping up is best effort: once something is in hand, a slow provider
        # (DDGS from mainland hosts) gets one short try instead of 2 x 15 s.
        tries, limit = (2, _TIMEOUT) if not collected else (1, min(_TIMEOUT, _TOPUP_TIMEOUT))
        for _ in range(tries):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return collected[:max_results]
            output: Queue = Queue(maxsize=1)
            try:
                Thread(target=attempt_fn, args=(query, max_results, output), daemon=True).start()
                result = output.get(timeout=min(limit, remaining))
            except (Empty, RuntimeError):
                continue
            if result:
                for row in result:
                    key = str(row.get("url") or row.get("title") or "")
                    if key and key not in seen:
                        seen.add(key)
                        collected.append(row)
                break
        if len(collected) >= max_results:
            break
    return collected[:max_results]


_WEB_PROVIDERS: dict[str, Any] = {
    "so360": _so360_attempt,
    "sogou": _sogou_attempt,
    "ddgs": _ddgs_attempt,
}
# Tests and operators may narrow the keyless chain; names must be in _WEB_PROVIDERS.
_WEB_ORDER: tuple[str, ...] = ("so360", "sogou", "ddgs")


# ---------------------------------------------------------------------------
# Self-evaluation (for integration_registry / health checks)
# ---------------------------------------------------------------------------

def self_evaluate() -> dict[str, Any]:
    """Describe implemented behavior and gaps without reading private state."""
    return {
        "module": "search",
        "domain": "web search retrieval provider resilience evidence discovery",
        "current_version": (
            "provider chain: DeepSeek Search (dedicated key only) -> 360 -> Sogou -> DDGS; "
            "15-second per-attempt deadline with one retry per provider, 45-second chain budget; "
            "fetch() exposes DeepSeek Fetch API for full-page Markdown retrieval"
        ),
        "known_limitations": [
            "DeepSeek Search and Fetch require a dedicated funded key; the 77api model relay offers neither, so fetch() returns None without one.",
            "360/Sogou results are parsed from public HTML and break silently if the page layout changes; Sogou links may be redirect URLs.",
            "Timed-out daemon threads cannot be cancelled and may continue backend I/O after the caller deadline.",
            "Returned snippets are not verified; citation persistence is the caller's responsibility.",
            "DeepSeek Fetch API is priced at $0.75 per 1,000 calls; fetch() should not be called in tight loops.",
        ],
        "improvement_directions": [
            "Expose structured empty/failure/timeout outcomes without leaking provider diagnostics.",
            "Use cancellable bounded workers to avoid accumulating timed-out backend I/O.",
            "Support pagination via DeepSeek count/offset when max_results > 50.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }
