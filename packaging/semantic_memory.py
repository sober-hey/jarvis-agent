"""Optional semantic (vector) recall layered on the existing FTS5 memory search.

Provider: Alibaba Bailian / DashScope text embeddings (``text-embedding-v4`` or
``qwen3.7-text-embedding``, 1024 dims) and optional ``qwen3-rerank``.

Switches (environment, read on every search entry; unknown values fall back to
the default with a rate-limited warning):

* ``JARVIS_SEMANTIC_RECALL_MODE`` = ``off`` (default) | ``shadow`` | ``on``.
  ``off``: the hooked search entries never call into the semantic path -- no
  key read, no network, no extra SQLite table or file. ``shadow``: the semantic
  result is computed and compared, but callers get the unchanged FTS5 output;
  only machine-readable comparison metrics are recorded. ``on``: FTS5 ranks and
  vector ranks are fused with RRF(60) (optionally reranked) and returned.
* ``JARVIS_SEMANTIC_RERANK`` = ``off`` (default) | ``on``.
* ``JARVIS_EMBEDDING_MODEL`` = ``text-embedding-v4`` (default) |
  ``qwen3.7-text-embedding``.
* ``JARVIS_SEMANTIC_DAILY_TOKENS`` = metered-token ceiling per local day
  (default 200000). Past it the day falls back to FTS5 and says so once.

Any cloud or storage failure (no network, arrears, timeout, missing key, locked
database) silently falls back to the FTS5 result and logs a rate-limited
warning. The API key is read from ``~/.jarvis/dashscope.key`` through
``product_config.read_key`` (owner-only 0600, no symlinks, no hard links) and
never appears in logs, exceptions or metrics.

Restricted children: the text-chat child runs with ``HOME`` remapped to
``<data root>/home`` and a Python audit hook that denies ``socket.getaddrinfo``
outright. Semantic recall therefore never dials out there. It is disabled once
with the structured status ``semantic_disabled reason=restricted_child`` and the
caller keeps the plain FTS5 result; nothing is retried per turn. The supported
way to get vector recall into that path is the parent-side prefetch: the
launcher calls :func:`prefetch_for` before dispatch, the child fuses the
delivered ids locally (:func:`_read_prefetch`) with no key, no network and no
extra capability.

Vectors live in the same SQLite file as the memory they describe
(``semantic_vectors_v1``), keyed by (source, source_id, model) and recomputed
only when the sha256 of the embedded text changes. Every write batch (<=10
rows) is its own short transaction so the voice gateway never waits long on
the writer lock. Similarity search is in-memory cosine (numpy when importable,
pure Python otherwise), adequate below ~50k vectors.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import math
import os
import pwd
import socket
import sqlite3
import stat
import threading
import time
import urllib.error
import urllib.request
from array import array
from collections import OrderedDict
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    from inner_loop_fts import RecallIndex
    from product_memory import MemoryStore

Record = dict[str, Any]

logger = logging.getLogger(__name__)

MODE_ENV = "JARVIS_SEMANTIC_RECALL_MODE"
RERANK_ENV = "JARVIS_SEMANTIC_RERANK"
MODEL_ENV = "JARVIS_EMBEDDING_MODEL"
DAILY_TOKENS_ENV = "JARVIS_SEMANTIC_DAILY_TOKENS"
DEFAULT_DAILY_TOKENS = 200_000
MODES = ("off", "shadow", "on")
DEFAULT_MODE = "off"
EMBEDDING_MODELS = ("text-embedding-v4", "qwen3.7-text-embedding")
DEFAULT_EMBEDDING_MODEL = "text-embedding-v4"
RERANK_MODEL = "qwen3-rerank"
STRATEGIES = ("fts", "semantic", "hybrid", "hybrid_rerank")

KEY_PATH = Path.home() / ".jarvis" / "dashscope.key"  # historical alias; use key_path()
EMBED_ENDPOINT = "https://dashscope.aliyuncs.com/compatible-mode/v1/embeddings"
RERANK_ENDPOINT = (
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)

DIMENSIONS = 1024
EMBED_BATCH = 10  # provider limit per request
MAX_EMBED_CHARS = 2000
MAX_RERANK_DOCS = 20
MAX_RERANK_CHARS = 1000
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_ATTEMPTS = 3  # network errors only; 5xx retries once, 429 never retries
BACKOFF_SECONDS = 0.4
QUERY_TIMEOUT_SECONDS = 4.0  # one search entry: query embedding (+ rerank)
SYNC_TIMEOUT_SECONDS = 10.0  # bounded incremental vector backfill chunk
SYNC_PER_QUERY = 40  # explicit backfill chunk size, never used on a search entry
SEARCH_SYNC_LIMIT = 0  # search entries never spend tokens on backfill
RRF_K = 60
CHANNEL_LIMIT = 32
# Vector hits below this cosine never enter fusion; tune with scripts/memory_eval.py.
MIN_SIMILARITY = 0.25
QUERY_CACHE_SIZE = 128
WRITE_BUSY_SECONDS = 2.0
WARN_INTERVAL_SECONDS = 600.0
SHADOW_LOG = "semantic_shadow.jsonl"
SHADOW_LOG_MAX_BYTES = 8 * 1024 * 1024
MIND_SOURCE = "mind_recall"
PRODUCT_SOURCE = "product_facts"


class SemanticError(RuntimeError):
    """Sanitized failure: a short code only, never provider text, URLs or keys."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("semantic recall unavailable: " + code)


# ---------------------------------------------------------------- switches

_warn_lock = threading.Lock()
_warned: dict[str, float] = {}


def warn_limited(code: str, message: str, *args: object) -> None:
    """At most one warning per code per WARN_INTERVAL_SECONDS."""
    now = time.monotonic()
    with _warn_lock:
        last = _warned.get(code)
        if last is not None and now - last < WARN_INTERVAL_SECONDS:
            return
        _warned[code] = now
    logger.warning(message, *args)


def _choice(name: str, allowed: Sequence[str], default: str) -> str:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in allowed:
        return value
    warn_limited("config:" + name, "%s has an unsupported value; using %s", name, default)
    return default


def recall_mode() -> str:
    """``off`` | ``shadow`` | ``on``; pure environment read, no other I/O."""
    return _choice(MODE_ENV, MODES, DEFAULT_MODE)


def rerank_enabled() -> bool:
    return _choice(RERANK_ENV, ("off", "on"), "off") == "on"


def embedding_model() -> str:
    return _choice(MODEL_ENV, EMBEDDING_MODELS, DEFAULT_EMBEDDING_MODEL)


def daily_token_limit() -> int:
    """Metered-token ceiling per local day; ``0`` disables the cap."""
    raw = os.environ.get(DAILY_TOKENS_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_DAILY_TOKENS
    try:
        value = int(raw.strip())
    except ValueError:
        warn_limited(
            "config:" + DAILY_TOKENS_ENV,
            "%s is not an integer; using %s",
            DAILY_TOKENS_ENV,
            DEFAULT_DAILY_TOKENS,
        )
        return DEFAULT_DAILY_TOKENS
    return value if value >= 0 else DEFAULT_DAILY_TOKENS


# ---------------------------------------------------------------- restricted children

# The text-chat child runs with HOME=<data root>/home (so the key path points at
# a file that does not exist) and with an audit hook that denies
# ``socket.getaddrinfo`` outright. Neither can be lifted from inside, so retrying
# per turn only costs a denied call plus a warning line. Detect it once per
# process and report it once per day instead.
RESTRICTED_REASON = "restricted_child"
_restricted_lock = threading.Lock()
_restricted_probe: bool | None = None


def key_path() -> Path:
    """Key location, re-resolved so a remapped HOME is visible, not frozen at import."""
    return Path.home() / ".jarvis" / "dashscope.key"


def _audit_hook_denies_dns() -> bool:
    """Probe a literal-IP lookup: emits the audit event, never sends a packet."""
    try:
        socket.getaddrinfo("127.0.0.1", 9, type=socket.SOCK_STREAM)
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def _home_is_remapped() -> bool:
    try:
        real = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return False
    return Path.home() != real


def restricted_reason() -> str | None:
    """``restricted_child`` when this process cannot reach the provider by design."""
    global _restricted_probe
    with _restricted_lock:
        if _restricted_probe is None:
            _restricted_probe = _audit_hook_denies_dns()
        denied = _restricted_probe
    if denied:
        return RESTRICTED_REASON
    # A remapped HOME alone is legitimate for a daemon; it only matters when it
    # also moves the key out of reach.
    if _home_is_remapped() and not key_path().exists():
        return RESTRICTED_REASON
    return None


_disabled_lock = threading.Lock()
_disabled: dict[str, Record] = {}


def disabled_state() -> Record:
    """Process-local structured statuses recorded by :func:`disable_surface`."""
    with _disabled_lock:
        return {"disabled": {surface: dict(state) for surface, state in _disabled.items()}}


def disable_surface(surface: str, reason: str, root: Path | None = None) -> None:
    """Record one structured status per surface; log at most once per day per root."""
    with _disabled_lock:
        if surface in _disabled:
            return
        _disabled[surface] = {
            "status": "semantic_disabled",
            "reason": reason,
            "surface": surface,
            "at": datetime.now(UTC).isoformat(),
        }
    if root is None or claim_report_slot(root, reason):
        logger.warning("semantic_disabled reason=%s surface=%s", reason, surface)


def reset_disabled() -> None:
    with _disabled_lock:
        _disabled.clear()


# ---------------------------------------------------------------- spend ledger

USAGE_FILE = "semantic_usage.json"
USAGE_MAX_BYTES = 4096


def _read_ledger(root: Path) -> Record:
    path = root / USAGE_FILE
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_size > USAGE_MAX_BYTES
        ):
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return cast(Record, payload) if isinstance(payload, dict) else {}


def _write_ledger(root: Path, payload: Record) -> None:
    path = root / USAGE_FILE
    data = json.dumps(payload, sort_keys=True).encode("utf-8")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except OSError:
        warn_limited("ledger", "semantic usage ledger could not be written")


def _today() -> str:
    return datetime.now().astimezone().date().isoformat()


def claim_report_slot(root: Path, reason: str) -> bool:
    """True when this (root, reason) has not been reported yet today."""
    day = _today()
    ledger = _read_ledger(root)
    if ledger.get("day") != day:
        ledger = {"day": day, "tokens": 0, "reported": {}}
    reported = ledger.get("reported")
    reported = dict(reported) if isinstance(reported, dict) else {}
    if reported.get(reason) == day:
        return False
    reported[reason] = day
    tokens = ledger.get("tokens")
    _write_ledger(
        root,
        {"day": day, "tokens": tokens if isinstance(tokens, int) else 0, "reported": reported},
    )
    return True


class DailyBudget:
    """Metered tokens spent today for one data root, persisted across children."""

    def __init__(self, root: Path, limit: int) -> None:
        self.root = root
        self.limit = limit
        self._lock = threading.Lock()
        self.tokens = self._load()

    def _load(self) -> int:
        ledger = _read_ledger(self.root)
        if ledger.get("day") != _today():
            return 0
        tokens = ledger.get("tokens")
        return tokens if isinstance(tokens, int) and tokens >= 0 else 0

    def exhausted(self) -> bool:
        with self._lock:
            return self.limit > 0 and self.tokens >= self.limit

    def spend(self, tokens: int) -> None:
        if tokens <= 0:
            return
        with self._lock:
            self.tokens += tokens
            day = _today()
            ledger = _read_ledger(self.root)
            reported = ledger.get("reported") if ledger.get("day") == day else {}
            _write_ledger(
                self.root,
                {
                    "day": day,
                    "tokens": self.tokens,
                    "reported": reported if isinstance(reported, dict) else {},
                },
            )


_budget_lock = threading.Lock()
_budgets: dict[str, DailyBudget] = {}


def budget_for(root: Path) -> DailyBudget:
    key = str(root)
    with _budget_lock:
        budget = _budgets.get(key)
        if budget is None or budget.limit != daily_token_limit():
            budget = DailyBudget(root, daily_token_limit())
            _budgets[key] = budget
        return budget


# ---------------------------------------------------------------- circuit breaker

FAILURE_THRESHOLD = 3
COOLDOWN_SECONDS = 600.0
_breaker_lock = threading.Lock()
_failures = 0
_open_until = 0.0


def circuit_open() -> bool:
    with _breaker_lock:
        return time.monotonic() < _open_until


def record_failure() -> None:
    global _failures, _open_until
    with _breaker_lock:
        _failures += 1
        if _failures >= FAILURE_THRESHOLD:
            _open_until = time.monotonic() + COOLDOWN_SECONDS


def record_success() -> None:
    global _failures, _open_until
    with _breaker_lock:
        _failures = 0
        _open_until = 0.0


def reset_breaker() -> None:
    record_success()


# ---------------------------------------------------------------- provider


@dataclass
class Usage:
    """Cumulative provider usage of one client (token counts as reported)."""

    embed_tokens: int = 0
    rerank_tokens: int = 0
    embed_requests: int = 0
    rerank_requests: int = 0
    texts_embedded: int = 0

    def tokens(self) -> int:
        return self.embed_tokens + self.rerank_tokens


class SemanticClient(Protocol):
    @property
    def model(self) -> str: ...

    @property
    def usage(self) -> Usage: ...

    def embed(self, texts: Sequence[str], *, timeout: float) -> list[list[float]]: ...

    def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int, timeout: float
    ) -> list[tuple[int, float]]: ...


# All request/response shapes are isolated in the four functions below. The
# field names are taken from the Bailian docs but have NOT been verified against
# the live service from this sandbox; check them on the Mac with network access.


def embedding_request(model: str, texts: Sequence[str]) -> Record:
    # ASSUMPTION: OpenAI-compatible body; both models accept `dimensions`=1024.
    return {
        "model": model,
        "input": list(texts),
        "dimensions": DIMENSIONS,
        "encoding_format": "float",
    }


def _usage_tokens(payload: Mapping[str, Any]) -> int:
    # ASSUMPTION: `usage.total_tokens` (fallback `prompt_tokens`, then
    # `input_tokens`); a missing usage block counts as 0, never an error.
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0
    usage = cast(Record, usage)
    for name in ("total_tokens", "prompt_tokens", "input_tokens"):
        value = usage.get(name)
        if isinstance(value, int) and value >= 0:
            return value
    return 0


def parse_embedding_response(payload: object, count: int) -> tuple[list[list[float]], int]:
    """Return ``count`` vectors in input order plus reported tokens.

    ASSUMPTION: ``{"data": [{"index": i, "embedding": [float, ...]}, ...]}``
    (OpenAI-compatible). ``index`` restores input order; if absent, list order.
    """
    if not isinstance(payload, dict):
        raise SemanticError("invalid_response")
    body = cast(Record, payload)
    data = body.get("data")
    if not isinstance(data, list) or len(cast(list[Any], data)) != count:
        raise SemanticError("invalid_response")
    vectors: list[list[float] | None] = [None] * count
    for position, item in enumerate(cast(list[Any], data)):
        if not isinstance(item, dict):
            raise SemanticError("invalid_response")
        entry = cast(Record, item)
        index = entry.get("index", position)
        embedding = entry.get("embedding")
        if (
            not isinstance(index, int)
            or not 0 <= index < count
            or vectors[index] is not None
            or not isinstance(embedding, list)
            or len(cast(list[Any], embedding)) != DIMENSIONS
        ):
            raise SemanticError("invalid_response")
        values: list[float] = []
        for number in cast(list[Any], embedding):
            if isinstance(number, bool) or not isinstance(number, int | float):
                raise SemanticError("invalid_response")
            if not math.isfinite(number):
                raise SemanticError("invalid_response")
            values.append(float(number))
        vectors[index] = values
    return [v for v in vectors if v is not None], _usage_tokens(body)


def rerank_request(query: str, documents: Sequence[str], top_n: int) -> Record:
    # ASSUMPTION: DashScope native rerank body shape.
    return {
        "model": RERANK_MODEL,
        "input": {"query": query, "documents": list(documents)},
        "parameters": {"top_n": top_n, "return_documents": False},
    }


def parse_rerank_response(payload: object, count: int) -> tuple[list[tuple[int, float]], int]:
    """ASSUMPTION: ``{"output": {"results": [{"index", "relevance_score"}]}, "usage": ...}``."""
    if not isinstance(payload, dict):
        raise SemanticError("invalid_response")
    body = cast(Record, payload)
    output = body.get("output")
    if not isinstance(output, dict):
        raise SemanticError("invalid_response")
    results = cast(Record, output).get("results")
    if not isinstance(results, list):
        raise SemanticError("invalid_response")
    pairs: list[tuple[int, float]] = []
    seen: set[int] = set()
    for item in cast(list[Any], results):
        if not isinstance(item, dict):
            raise SemanticError("invalid_response")
        entry = cast(Record, item)
        index, score = entry.get("index"), entry.get("relevance_score")
        if (
            not isinstance(index, int)
            or not 0 <= index < count
            or index in seen
            or isinstance(score, bool)
            or not isinstance(score, int | float)
            or not math.isfinite(score)
        ):
            raise SemanticError("invalid_response")
        seen.add(index)
        pairs.append((index, float(score)))
    return pairs, _usage_tokens(body)


Transport = Callable[[str, bytes, Mapping[str, str], float], tuple[int, bytes]]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        # Never forward the Authorization header to another host.
        return None


def urllib_transport(
    url: str, body: bytes, headers: Mapping[str, str], timeout: float
) -> tuple[int, bytes]:
    """POST; returns (status, bounded body). Network failures raise OSError."""
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            data: bytes = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        try:
            data = error.read(65536)
        except (OSError, http.client.HTTPException):
            data = b""
        return int(error.code), data
    if len(data) > MAX_RESPONSE_BYTES:
        raise SemanticError("invalid_response")
    return status, data


def _status_code(status: int, data: bytes) -> str:
    # Provider text is inspected for classification only, never logged/raised.
    marker = data[:4096].decode("utf-8", "replace").lower()
    if status == 401:
        return "invalid_key"
    if any(word in marker for word in ("arrearage", "quota", "insufficient", "balance")):
        return "quota_exhausted"
    if status == 429:
        return "rate_limited"
    if status in (402, 403):
        return "permission_denied"
    if status in (408, 504):
        return "timeout"
    if status >= 500:
        return "provider_error"
    return "invalid_parameter"


class BailianClient:
    """Bailian embeddings + rerank. Retries only network errors and one 5xx."""

    def __init__(
        self,
        model: str = DEFAULT_EMBEDDING_MODEL,
        *,
        key_path: Path | None = None,
        transport: Transport = urllib_transport,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if model not in EMBEDDING_MODELS:
            raise ValueError("Unsupported embedding model")
        self._model = model
        self._key_path = key_path
        self._transport = transport
        self._sleep = sleep
        self._usage = Usage()
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return f"BailianClient(model={self._model!r})"

    @property
    def model(self) -> str:
        return self._model

    @property
    def usage(self) -> Usage:
        return self._usage

    def _headers(self) -> dict[str, str]:
        from product_config import CredentialError, read_key

        target = self._key_path or key_path()
        try:
            key = read_key(key_file=target)
        except CredentialError:
            raise SemanticError("key_file") from None
        if not key.isascii():
            raise SemanticError("key_file")
        return {"Authorization": "Bearer " + key, "Content-Type": "application/json"}

    def _post(self, url: str, body: Record, timeout: float) -> object:
        """One metered request. 429 never retries; 5xx retries once; network twice."""
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = self._headers()
        deadline = time.monotonic() + timeout
        code = "timeout"
        attempts = 0
        while attempts < MAX_ATTEMPTS:
            attempts += 1
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise SemanticError("timeout")
            retry = False
            raw = b""
            try:
                status, raw = self._transport(url, data, headers, remaining)
            except SemanticError:
                raise
            except (OSError, http.client.HTTPException, ValueError):
                status, code, retry = 0, "network", True
            if 200 <= status < 300:
                try:
                    return cast(object, json.loads(raw.decode("utf-8")))
                except (UnicodeDecodeError, ValueError):
                    raise SemanticError("invalid_response") from None
            if status:
                code = _status_code(status, raw)
                # A 429 already paid for the attempt and invites more throttling;
                # a 5xx is worth exactly one more try, never a third.
                retry = status >= 500 and attempts < 2
            if not retry or attempts >= MAX_ATTEMPTS:
                break
            self._sleep(min(BACKOFF_SECONDS * 2 ** (attempts - 1), max(0.0, remaining)))
        raise SemanticError(code)

    def embed(self, texts: Sequence[str], *, timeout: float) -> list[list[float]]:
        vectors: list[list[float]] = []
        deadline = time.monotonic() + timeout
        for start in range(0, len(texts), EMBED_BATCH):
            batch = [text[:MAX_EMBED_CHARS] for text in texts[start : start + EMBED_BATCH]]
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise SemanticError("timeout")
            payload = self._post(EMBED_ENDPOINT, embedding_request(self._model, batch), remaining)
            batch_vectors, tokens = parse_embedding_response(payload, len(batch))
            with self._lock:
                self._usage.embed_tokens += tokens
                self._usage.embed_requests += 1
                self._usage.texts_embedded += len(batch)
            vectors.extend(batch_vectors)
        return vectors

    def rerank(
        self, query: str, documents: Sequence[str], *, top_n: int, timeout: float
    ) -> list[tuple[int, float]]:
        if not documents:
            return []
        docs = [doc[:MAX_RERANK_CHARS] for doc in documents[:MAX_RERANK_DOCS]]
        payload = self._post(
            RERANK_ENDPOINT,
            rerank_request(query[:MAX_EMBED_CHARS], docs, min(top_n, len(docs))),
            timeout,
        )
        pairs, tokens = parse_rerank_response(payload, len(docs))
        with self._lock:
            self._usage.rerank_tokens += tokens
            self._usage.rerank_requests += 1
        return pairs


_client_lock = threading.Lock()
_clients: dict[str, SemanticClient] = {}
_client_factory: Callable[[str], SemanticClient] = BailianClient


def get_client(model: str | None = None) -> SemanticClient:
    model = model or embedding_model()
    with _client_lock:
        client = _clients.get(model)
        if client is None:
            client = _client_factory(model)
            _clients[model] = client
        return client


def set_client_factory(factory: Callable[[str], SemanticClient] | None) -> None:
    """Swap the provider (tests, evaluation, future self-hosted endpoint)."""
    global _client_factory
    with _client_lock:
        _client_factory = factory if factory is not None else BailianClient
        _clients.clear()


def reset() -> None:
    """Drop process caches (clients, vector indexes, query vectors, warn state)."""
    global _restricted_probe
    set_client_factory(None)
    with _index_lock:
        _indexes.clear()
    clear_query_cache()
    with _warn_lock:
        _warned.clear()
    reset_breaker()
    reset_disabled()
    with _budget_lock:
        _budgets.clear()
    with _restricted_lock:
        _restricted_probe = None


# ---------------------------------------------------------------- vectors


def _unit(vector: Sequence[float]) -> array[float]:
    norm = math.sqrt(sum(x * x for x in vector))
    if not norm or not math.isfinite(norm):
        raise SemanticError("invalid_response")
    return array("f", (x / norm for x in vector))


def text_sha256(text: str) -> str:
    return hashlib.sha256(text[:MAX_EMBED_CHARS].encode("utf-8")).hexdigest()


class VectorIndex:
    """Vectors of one (sqlite file, source, model) with an in-memory cosine cache."""

    def __init__(self, path: Path, source: str, model: str) -> None:
        self.path = path
        self.source = source
        self.model = model
        self.cursor = 0  # caller-owned incremental scan position (in-memory only)
        self._lock = threading.Lock()
        self._vectors: dict[str, array[float]] = {}
        self._hashes: dict[str, str] = {}
        self._matrix: Any = None
        self._order: list[str] = []
        with _connection(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS semantic_vectors_v1 ("
                "source TEXT NOT NULL, source_id TEXT NOT NULL, model TEXT NOT NULL, "
                "dim INTEGER NOT NULL, text_sha256 TEXT NOT NULL, vector BLOB NOT NULL, "
                "updated_at TEXT NOT NULL, PRIMARY KEY(source,source_id,model)) WITHOUT ROWID"
            )
            for row in db.execute(
                "SELECT source_id,dim,text_sha256,vector FROM semantic_vectors_v1 "
                "WHERE source=? AND model=?",
                (source, model),
            ):
                vector = array("f")
                vector.frombytes(row[3])
                if int(row[1]) == len(vector) == DIMENSIONS:
                    self._vectors[str(row[0])] = vector
                    self._hashes[str(row[0])] = str(row[2])

    def __len__(self) -> int:
        return len(self._vectors)

    def __contains__(self, source_id: object) -> bool:
        return source_id in self._vectors

    def stale(self, items: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
        with self._lock:
            return [
                (source_id, text)
                for source_id, text in items
                if text.strip() and self._hashes.get(source_id) != text_sha256(text)
            ]

    def upsert(
        self,
        client: SemanticClient,
        items: Sequence[tuple[str, str]],
        *,
        limit: int | None,
        timeout: float,
    ) -> int:
        """Embed changed texts; each <=10-row batch commits in its own short write."""
        pending = self.stale(items)
        if limit is not None:
            pending = pending[: max(0, limit)]
        deadline = time.monotonic() + timeout
        written = 0
        for start in range(0, len(pending), EMBED_BATCH):
            batch = pending[start : start + EMBED_BATCH]
            remaining = deadline - time.monotonic()
            if remaining <= 0.05:
                raise SemanticError("timeout")
            vectors = [_unit(v) for v in client.embed([t for _, t in batch], timeout=remaining)]
            if len(vectors) != len(batch):
                raise SemanticError("invalid_response")
            now = datetime.now(UTC).isoformat()
            rows = [
                (self.source, sid, self.model, DIMENSIONS, text_sha256(text), vec.tobytes(), now)
                for (sid, text), vec in zip(batch, vectors, strict=True)
            ]
            with _connection(self.path) as db:
                db.executemany(
                    "INSERT OR REPLACE INTO semantic_vectors_v1 VALUES(?,?,?,?,?,?,?)", rows
                )
            with self._lock:
                for (sid, text), vec in zip(batch, vectors, strict=True):
                    self._vectors[sid] = vec
                    self._hashes[sid] = text_sha256(text)
                self._matrix = None
            written += len(batch)
        return written

    def prune(self, keep: set[str]) -> int:
        """Delete vectors whose source rows are gone (deleted/corrected facts)."""
        with self._lock:
            gone = [sid for sid in self._vectors if sid not in keep]
        if not gone:
            return 0
        for start in range(0, len(gone), 200):
            chunk = gone[start : start + 200]
            with _connection(self.path) as db:
                db.executemany(
                    "DELETE FROM semantic_vectors_v1 WHERE source=? AND source_id=? AND model=?",
                    [(self.source, sid, self.model) for sid in chunk],
                )
        with self._lock:
            for sid in gone:
                self._vectors.pop(sid, None)
                self._hashes.pop(sid, None)
            self._matrix = None
        return len(gone)

    def nearest(
        self,
        query: Sequence[float],
        *,
        top_n: int,
        allowed: Callable[[str], bool] | None = None,
        min_similarity: float = MIN_SIMILARITY,
    ) -> list[tuple[str, float]]:
        unit = _unit(query)
        with self._lock:
            scored = self._scores(unit)
        ranked = sorted(scored, key=lambda pair: (-pair[1], pair[0]))
        result: list[tuple[str, float]] = []
        for source_id, score in ranked:
            if score < min_similarity:
                break
            if allowed is None or allowed(source_id):
                result.append((source_id, score))
                if len(result) >= top_n:
                    break
        return result

    def _scores(self, unit: array[float]) -> list[tuple[str, float]]:
        if not self._vectors:
            return []
        try:
            import numpy as np
        except ImportError:
            return [
                (sid, sum(a * b for a, b in zip(unit, vec, strict=True)))
                for sid, vec in self._vectors.items()
            ]
        if self._matrix is None:
            self._order = list(self._vectors)
            self._matrix = np.frombuffer(
                b"".join(self._vectors[sid].tobytes() for sid in self._order), dtype=np.float32
            ).reshape(len(self._order), DIMENSIONS)
        scores = self._matrix @ np.frombuffer(unit.tobytes(), dtype=np.float32)
        return [(sid, float(s)) for sid, s in zip(self._order, scores.tolist(), strict=True)]


@contextmanager
def _connection(path: Path) -> Generator[sqlite3.Connection]:
    """Short write connection to an existing, owner-only memory database."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise SemanticError("storage")
    db = sqlite3.connect(path, timeout=WRITE_BUSY_SECONDS)
    db.execute(f"PRAGMA busy_timeout={int(WRITE_BUSY_SECONDS * 1000)}")
    try:
        with db:
            yield db
    finally:
        db.close()


def drop_vectors(path: Path) -> None:
    """Rollback: remove the derived vector table; source memory is untouched."""
    with _connection(path) as db:
        db.execute("DROP TABLE IF EXISTS semantic_vectors_v1")


_index_lock = threading.Lock()
_indexes: dict[tuple[str, str, str], VectorIndex] = {}


def get_index(path: Path, source: str, model: str) -> VectorIndex:
    key = (str(path), source, model)
    with _index_lock:
        index = _indexes.get(key)
        if index is None:
            index = VectorIndex(path, source, model)
            _indexes[key] = index
        return index


_query_lock = threading.Lock()
_query_cache: OrderedDict[tuple[str, str], list[float]] = OrderedDict()


def clear_query_cache() -> None:
    with _query_lock:
        _query_cache.clear()


def embed_query(client: SemanticClient, query: str) -> list[float]:
    key = (client.model, text_sha256(query))
    with _query_lock:
        cached = _query_cache.get(key)
        if cached is not None:
            _query_cache.move_to_end(key)
            return cached
    vector = client.embed([query[:MAX_EMBED_CHARS]], timeout=QUERY_TIMEOUT_SECONDS)
    if len(vector) != 1:
        raise SemanticError("invalid_response")
    with _query_lock:
        _query_cache[key] = vector[0]
        while len(_query_cache) > QUERY_CACHE_SIZE:
            _query_cache.popitem(last=False)
    return vector[0]


# ---------------------------------------------------------------- ranking


def rrf(*rankings: Sequence[str], k: int = RRF_K) -> list[str]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(dict.fromkeys(ranking), 1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores, key=lambda item: (-scores[item], item))


def rerank_order(
    client: SemanticClient, query: str, order: Sequence[str], texts: Mapping[str, str]
) -> list[str]:
    """Rerank the head of a fused order; unranked tail keeps fused order."""
    head = [item for item in order if texts.get(item, "").strip()][:MAX_RERANK_DOCS]
    if len(head) < 2:
        return list(order)
    pairs = client.rerank(
        query, [texts[item] for item in head], top_n=len(head), timeout=QUERY_TIMEOUT_SECONDS
    )
    ranked = [head[index] for index, _ in sorted(pairs, key=lambda p: (-p[1], p[0]))]
    placed = set(ranked)
    return ranked + [item for item in order if item not in placed]


def _check_strategy(strategy: str) -> None:
    if strategy not in STRATEGIES:
        raise ValueError("Unknown retrieval strategy")


# ---------------------------------------------------------------- product facts


def _product_index(store: MemoryStore, client: SemanticClient) -> tuple[VectorIndex, Record]:
    # All active facts (store.list() caps at 1000, which would prune older vectors).
    with store.connection() as db:
        active: Record = {
            str(row["id"]): dict(row)
            for row in db.execute("SELECT * FROM facts WHERE status='active' ORDER BY rowid")
        }
    index = get_index(store.path, PRODUCT_SOURCE, client.model)
    index.prune(set(active))
    return index, active


def sync_product(
    store: MemoryStore,
    client: SemanticClient,
    *,
    limit: int | None = SYNC_PER_QUERY,
    timeout: float = SYNC_TIMEOUT_SECONDS,
) -> int:
    """Explicit/background backfill only; search entries pass ``limit=0``."""
    index, active = _product_index(store, client)
    items = [(sid, str(fact["content"])) for sid, fact in active.items()]
    before = client.usage.tokens()
    written = index.upsert(client, items, limit=limit, timeout=timeout)
    budget_for(store.path.parent).spend(client.usage.tokens() - before)
    return written


def product_rank(
    store: MemoryStore,
    query: str,
    limit: int,
    *,
    strategy: str,
    client: SemanticClient,
    sync_limit: int | None = SEARCH_SYNC_LIMIT,
) -> list[Record]:
    """Rank active product facts. Raises SemanticError on provider failure."""
    _check_strategy(strategy)
    if strategy == "fts":
        return store.lexical_search(query, limit)
    count = max(0, min(limit, 20))
    if not query.strip() or not count:
        return []
    index, active = _product_index(store, client)
    items = [(sid, str(fact["content"])) for sid, fact in active.items()]
    index.upsert(client, items, limit=sync_limit, timeout=SYNC_TIMEOUT_SECONDS)
    hits = index.nearest(
        embed_query(client, query), top_n=CHANNEL_LIMIT, allowed=active.__contains__
    )
    return _fuse_product(store, query, count, strategy, client, active, [sid for sid, _ in hits])


def product_rank_from_ids(
    store: MemoryStore, query: str, limit: int, *, ids: Sequence[str]
) -> list[Record]:
    """Fuse parent-supplied vector ids with local FTS5; no key, network or backfill."""
    count = max(0, min(limit, 20))
    if not query.strip() or not count:
        return []
    with store.connection() as db:
        active: Record = {
            str(row["id"]): dict(row)
            for row in db.execute("SELECT * FROM facts WHERE status='active' ORDER BY rowid")
        }
    strategy = "hybrid_rerank" if rerank_enabled() else "hybrid"
    allowed = [sid for sid in ids if sid in active]
    return _fuse_product(store, query, count, strategy, None, active, allowed)


def _fuse_product(
    store: MemoryStore,
    query: str,
    count: int,
    strategy: str,
    client: SemanticClient | None,
    active: Record,
    semantic: list[str],
) -> list[Record]:
    facts: dict[str, Record] = dict(active)
    if strategy == "semantic":
        order = semantic
    else:
        pool = store.lexical_search(query, 20)
        facts.update({str(fact["id"]): fact for fact in pool})
        order = rrf([str(fact["id"]) for fact in pool], semantic)
        if strategy == "hybrid_rerank" and client is not None:
            texts = {sid: str(facts[sid]["content"]) for sid in order if sid in facts}
            order = rerank_order(client, query, order, texts)
    return [dict(facts[sid]) for sid in order if sid in facts][:count]


# ---------------------------------------------------------------- inner recall


def _recall_text(db: sqlite3.Connection, evidence: str) -> str:
    from inner_loop_fts import text_values

    if evidence.startswith("mind:entries:"):
        row = db.execute("SELECT payload FROM entries WHERE id=?", (evidence[13:],)).fetchone()
        return text_values(json.loads(row[0])).strip() if row else ""
    if evidence.startswith("mind:belief_versions:"):
        row = db.execute(
            "SELECT subject,attribute,value FROM belief_versions WHERE seq=?",
            (int(evidence[21:]),),
        ).fetchone()
        return " ".join(str(part) for part in row) if row else ""
    return ""


def sync_recall(
    index: RecallIndex,
    client: SemanticClient,
    memories: Sequence[Record],
    *,
    limit: int | None = SYNC_PER_QUERY,
    timeout: float = SYNC_TIMEOUT_SECONDS,
) -> int:
    """Embed new recall documents (bounded per call). Reads close before network."""
    vectors = get_index(index.store.path, MIND_SOURCE, client.model)
    items = vectors.stale(
        ("memory:facts:" + str(m["id"]), str(m.get("content", ""))) for m in memories
    )
    if limit is not None:
        items = items[:limit]
    scan = vectors.cursor
    full = False
    with index.connection() as db:
        while not full:
            rows = db.execute(
                "SELECT doc,evidence FROM recall_docs_v1 WHERE doc>? AND kind!='memory' "
                "ORDER BY doc LIMIT 512",
                (scan,),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                if limit is not None and len(items) >= limit:
                    full = True
                    break
                scan = int(row[0])
                evidence = str(row[1])
                if evidence in vectors:
                    continue
                text = _recall_text(db, evidence)
                if text.strip():
                    items.append((evidence, text))
    before = client.usage.tokens()
    written = vectors.upsert(client, items, limit=None, timeout=timeout)
    budget_for(index.store.path.parent).spend(client.usage.tokens() - before)
    vectors.cursor = scan  # advanced only after every collected text is stored
    return written


def _record_text(record: Mapping[str, Any]) -> str:
    if record.get("content"):
        return str(record["content"])
    parts = [str(record[key]) for key in ("subject", "attribute", "value") if record.get(key)]
    if parts:
        return " ".join(parts)
    payload = record.get("payload")
    if isinstance(payload, dict):
        return str(cast(Record, payload).get("text", ""))
    return ""


def recall_rank(
    index: RecallIndex,
    query: str,
    memories: list[Record],
    *,
    as_of: str,
    k: int,
    deadline_ms: float,
    strategy: str,
    client: SemanticClient,
    sync_limit: int | None = SEARCH_SYNC_LIMIT,
) -> tuple[list[Record], Record]:
    """Rank inner-recall evidence. ``semantic`` alone is evaluation-only: its
    bare evidence ids skip RecallIndex's as-of/deletion filter."""
    _check_strategy(strategy)
    if strategy == "fts":
        return index.ranked_search(query, memories, as_of=as_of, k=k, deadline_ms=deadline_ms)
    sync_recall(index, client, memories, limit=sync_limit)
    vectors = get_index(index.store.path, MIND_SOURCE, client.model)
    semantic: list[str] = []
    if query.strip():
        hits = vectors.nearest(embed_query(client, query), top_n=CHANNEL_LIMIT)
        semantic = [evidence for evidence, _ in hits]
    return _fuse_recall(
        index, query, memories, as_of, k, deadline_ms, strategy, client, semantic
    )


def recall_rank_from_ids(
    index: RecallIndex,
    query: str,
    memories: list[Record],
    *,
    as_of: str,
    k: int,
    deadline_ms: float,
    ids: Sequence[str],
) -> tuple[list[Record], Record]:
    """Fuse parent-supplied evidence ids; no key, network or backfill in-process."""
    strategy = "hybrid_rerank" if rerank_enabled() else "hybrid"
    return _fuse_recall(
        index, query, memories, as_of, k, deadline_ms, strategy, None, list(ids)
    )


def _fuse_recall(
    index: RecallIndex,
    query: str,
    memories: list[Record],
    as_of: str,
    k: int,
    deadline_ms: float,
    strategy: str,
    client: SemanticClient | None,
    semantic: list[str],
) -> tuple[list[Record], Record]:
    if strategy == "semantic":
        return [{"evidence_id": e, "recall_role": "evidence"} for e in semantic[:k]], {
            "status": "ok",
            "channels": {"semantic": len(semantic)},
            "rrf_k": RRF_K,
        }
    pool = max(k, MAX_RERANK_DOCS) if strategy == "hybrid_rerank" else k
    results, diagnostics = index.ranked_search(
        query, memories, as_of=as_of, k=pool, deadline_ms=deadline_ms, semantic=semantic
    )
    if strategy == "hybrid_rerank" and results and client is not None:
        by_id = {str(r["evidence_id"]): r for r in results}
        texts = {evidence: _record_text(r) for evidence, r in by_id.items()}
        results = [by_id[e] for e in rerank_order(client, query, list(by_id), texts)]
    return results[:k], diagnostics


# ---------------------------------------------------------------- hooks


def _compare(baseline: Sequence[str], candidate: Sequence[str]) -> Record:
    a, b = set(baseline), set(candidate)
    return {
        "baseline_count": len(baseline),
        "semantic_count": len(candidate),
        "overlap": len(a & b),
        "jaccard": round(len(a & b) / len(a | b), 4) if a | b else 1.0,
        "new_hits": len(b - a),
        "dropped": len(a - b),
        "top1_same": bool(baseline and candidate and baseline[0] == candidate[0]),
        "baseline_ids": list(baseline),
        "semantic_ids": list(candidate),
    }


def record_shadow(root: Path, metrics: Mapping[str, Any]) -> None:
    """Append one JSON line (ids, counts, timings, tokens; never query text)."""
    line = json.dumps(dict(metrics), sort_keys=True, ensure_ascii=False)
    logger.info("semantic_shadow %s", line)
    try:
        fd = os.open(
            root / SHADOW_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
        try:
            info = os.fstat(fd)
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and info.st_nlink == 1
                and info.st_size < SHADOW_LOG_MAX_BYTES
            ):
                os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        warn_limited("shadow_log", "semantic shadow metrics could not be written")


class _Attempt:
    """Run one semantic ranking; every failure becomes a status code, never an error."""

    def __init__(self, surface: str, root: Path | None) -> None:
        self.surface = surface
        self.root = root
        self.status = "ok"
        self.strategy = "hybrid_rerank" if rerank_enabled() else "hybrid"
        self.model = embedding_model()
        self.started = time.perf_counter()
        self.tokens = (0, 0)
        self.client: SemanticClient | None = None

    def begin(self) -> SemanticClient:
        client = get_client(self.model)
        self.client = client
        self.tokens = (client.usage.embed_tokens, client.usage.rerank_tokens)
        return client

    def fail(self, error: Exception) -> None:
        self.status = (
            error.code if isinstance(error, SemanticError) else "internal:" + type(error).__name__
        )
        record_failure()
        if circuit_open():
            # Opening the breaker is the news; per-surface repeats stay quiet.
            warn_limited(
                "breaker_open",
                "semantic recall paused for %ss after %s consecutive failures (%s)",
                int(COOLDOWN_SECONDS),
                FAILURE_THRESHOLD,
                self.status,
            )
            return
        warn_limited(
            self.surface + ":" + self.status,
            "semantic recall unavailable for %s (%s); using FTS5 results",
            self.surface,
            self.status,
        )

    def finish(self, ok: bool) -> None:
        if not ok:
            return
        record_success()
        if self.root is not None:
            budget_for(self.root).spend(self.spent())

    def spent(self) -> int:
        usage = self.client.usage if self.client is not None else Usage()
        return (usage.embed_tokens - self.tokens[0]) + (usage.rerank_tokens - self.tokens[1])

    def summary(self, mode: str) -> Record:
        usage = self.client.usage if self.client is not None else Usage()
        return {
            "at": datetime.now(UTC).isoformat(),
            "surface": self.surface,
            "mode": mode,
            "strategy": self.strategy,
            "model": self.model,
            "status": self.status,
            "latency_ms": round((time.perf_counter() - self.started) * 1000, 1),
            "embed_tokens": usage.embed_tokens - self.tokens[0],
            "rerank_tokens": usage.rerank_tokens - self.tokens[1],
        }


# ---------------------------------------------------------------- parent-side prefetch

# The text-chat child cannot dial out, so the parent (launcher or daemon) embeds
# the query and writes the vector hits here; the child fuses those ids locally.
# Only ids are stored, never query or memory text, and the slot names the query
# it belongs to so a reused child can never fuse a different turn's hits.
#
# Invariant, kept in both directions: a prefetch file exists only when the parent
# decided this turn is semantic (``prefetch_for`` returns before writing unless
# the mode is ``shadow``/``on``), and the child consumes it only when its own mode
# is not ``off`` (``MemoryStore.search`` / ``RecallIndex.search`` never call the
# hooks in ``off``). So ``off`` never opens the file -- and the child can only see
# the mode at all because ``engine_entry.environment`` forwards
# ``JARVIS_SEMANTIC_RECALL_MODE`` by value allowlist. Dropping that forwarding
# silently turns every prefetch into a dead letter.
PREFETCH_FILE = "semantic_prefetch.json"
PREFETCH_FORMAT = "jarvis-semantic-prefetch/v1"
PREFETCH_MAX_AGE_SECONDS = 120.0
PREFETCH_MAX_IDS = 64


def prefetch_path(root: Path) -> Path:
    return root / PREFETCH_FILE


def write_prefetch(root: Path, hits: Mapping[str, Sequence[str]], query: str) -> Path | None:
    """Store this turn's vector hits for the child; ids only, owner-only 0600."""
    body: Record = {
        "format": PREFETCH_FORMAT,
        "query_sha256": text_sha256(query),
        "created_at": time.time(),
        "hits": {name: list(ids)[:PREFETCH_MAX_IDS] for name, ids in hits.items()},
    }
    path = prefetch_path(root)
    data = json.dumps(body, sort_keys=True).encode("utf-8")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
    except OSError:
        return None
    return path


def _read_prefetch(root: Path, query: str, surface: str) -> list[str] | None:
    """Ids for exactly this query, or None when absent, stale or not ours."""
    path = prefetch_path(root)
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or info.st_size > 65536
        ):
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    body = cast(Record, payload)
    if body.get("format") != PREFETCH_FORMAT or body.get("query_sha256") != text_sha256(query):
        return None
    created = body.get("created_at")
    if not isinstance(created, int | float):
        return None
    if time.time() - float(created) > PREFETCH_MAX_AGE_SECONDS:
        return None
    hits = body.get("hits")
    if not isinstance(hits, dict):
        return None
    ids = cast(Record, hits).get(surface)
    if not isinstance(ids, list):
        return None
    return [str(item) for item in cast(list[Any], ids)][:PREFETCH_MAX_IDS]


def read_prefetch(root: Path, query: str, kind: str) -> Record | None:
    """P3 public read-only wrapper over ``_read_prefetch`` (D-P3-7).

    Returns ``{"query_sha256", "ids", "kind"}`` for exactly this query, or
    ``None`` when the prefetch file is absent/stale/foreign.  Never touches the
    network and never writes; a restricted child must only ever read here.
    """
    ids = _read_prefetch(root, query, kind)
    if ids is None:
        return None
    return {"query_sha256": text_sha256(query), "ids": ids, "kind": kind}


def clear_prefetch(root: Path) -> None:
    try:
        prefetch_path(root).unlink()
    except OSError:
        return


def prefetch_for(root: Path, query: str, *, product_limit: int = 8, mind_k: int = 7) -> Record:
    """Parent-side: embed the query once and write product + mind vector hits.

    Runs outside the chat child, so it may use the network. Never raises: any
    provider or storage failure leaves no prefetch file and the child keeps FTS5.
    """
    summary: Record = {"status": "skipped", "hits": {"product": 0, "mind": 0}}
    mode = recall_mode()
    if mode == "off" or not query.strip():
        return summary
    reason = restricted_reason()
    if reason is not None:
        disable_surface("prefetch", reason, root)
        summary["status"] = "semantic_disabled"
        summary["reason"] = reason
        return summary
    if circuit_open():
        summary["status"] = "cooldown"
        return summary
    budget = budget_for(root)
    if budget.exhausted():
        disable_surface("prefetch", "daily_token_budget", root)
        summary.update(status="semantic_disabled", reason="daily_token_budget")
        return summary
    attempt = _Attempt("prefetch", root)
    hits: dict[str, list[str]] = {"product": [], "mind": []}
    try:
        client = attempt.begin()
        memory_db = root / "memory.db"
        if memory_db.exists():
            from product_memory import MemoryStore

            store = MemoryStore(memory_db)
            facts = product_rank(
                store,
                query,
                product_limit,
                strategy=attempt.strategy,
                client=client,
                sync_limit=SEARCH_SYNC_LIMIT,
            )
            hits["product"] = [str(fact["id"]) for fact in facts]
        mind_db = root / "mind.db"
        if mind_db.exists():
            from inner_loop import MindStore
            from inner_loop_fts import RecallIndex

            index = RecallIndex(MindStore(root))
            rows, _ = recall_rank(
                index,
                query,
                [],
                as_of=datetime.now(UTC).isoformat(),
                k=mind_k,
                deadline_ms=QUERY_TIMEOUT_SECONDS * 1000,
                strategy=attempt.strategy,
                client=client,
                sync_limit=SEARCH_SYNC_LIMIT,
            )
            hits["mind"] = [str(row["evidence_id"]) for row in rows]
    except Exception as error:  # optional layer: a turn is never blocked by this
        attempt.fail(error)
        summary["status"] = attempt.status
        return summary
    attempt.finish(ok=True)
    write_prefetch(root, hits, query)
    summary.update(
        status="ok",
        hits={name: len(ids) for name, ids in hits.items()},
        embed_tokens=attempt.summary(mode)["embed_tokens"],
    )
    return summary


def _gate(surface: str, root: Path | None) -> str | None:
    """Why this call must not run, or None. One structured status, never per turn."""
    if circuit_open():
        return "cooldown"
    if root is None:
        return None
    if budget_for(root).exhausted():
        disable_surface(surface, "daily_token_budget", root)
        return "daily_token_budget"
    return None


def product_memory_hook(store: MemoryStore, query: str, limit: int, *, mode: str) -> list[Record]:
    """Called by MemoryStore.search only when the mode is not ``off``."""
    root = store.path.parent
    baseline = store.lexical_search(query, limit) if mode == "shadow" else None
    prefetched = _read_prefetch(root, query, "product")
    attempt = _Attempt("product_memory", root)
    fused: list[Record] | None = None
    if prefetched is not None:
        # Parent already paid for the query embedding; fuse its ids locally.
        try:
            fused = product_rank_from_ids(store, query, limit, ids=prefetched)
        except Exception as error:  # optional layer: never break the caller's search
            attempt.fail(error)
    else:
        reason = restricted_reason()
        gate = _gate("product_memory", root)
        if reason is not None:
            disable_surface("product_memory", reason, root)
            attempt.status = "semantic_disabled"
        elif gate is not None:
            attempt.status = gate
        else:
            try:
                client = attempt.begin()
                fused = product_rank(
                    store,
                    query,
                    limit,
                    strategy=attempt.strategy,
                    client=client,
                    sync_limit=SEARCH_SYNC_LIMIT,
                )
                attempt.finish(ok=True)
            except Exception as error:  # optional layer: never break the caller's search
                attempt.fail(error)
    if baseline is not None:
        summary = attempt.summary(mode)
        summary["query_sha256"] = text_sha256(query)
        summary.update(
            _compare([str(f["id"]) for f in baseline], [str(f["id"]) for f in fused or []])
        )
        record_shadow(root, summary)
        return baseline
    return fused if fused is not None else store.lexical_search(query, limit)


def recall_index_hook(
    index: RecallIndex,
    query: str,
    memories: list[Record],
    *,
    as_of: str,
    k: int,
    deadline_ms: float,
    mode: str,
) -> tuple[list[Record], Record]:
    """Called by RecallIndex.search only when the mode is not ``off``."""
    root = index.store.path.parent
    baseline = (
        index.ranked_search(query, memories, as_of=as_of, k=k, deadline_ms=deadline_ms)
        if mode == "shadow"
        else None
    )
    prefetched = _read_prefetch(root, query, "mind")
    attempt = _Attempt("inner_recall", root)
    fused: tuple[list[Record], Record] | None = None
    if prefetched is not None:
        try:
            fused = recall_rank_from_ids(
                index,
                query,
                memories,
                as_of=as_of,
                k=k,
                deadline_ms=deadline_ms,
                ids=prefetched,
            )
        except Exception as error:  # optional layer: never break a thinking round
            attempt.fail(error)
    else:
        reason = restricted_reason()
        gate = _gate("inner_recall", root)
        if reason is not None:
            disable_surface("inner_recall", reason, root)
            attempt.status = "semantic_disabled"
        elif gate is not None:
            attempt.status = gate
        else:
            try:
                client = attempt.begin()
                fused = recall_rank(
                    index,
                    query,
                    memories,
                    as_of=as_of,
                    k=k,
                    deadline_ms=deadline_ms,
                    strategy=attempt.strategy,
                    client=client,
                )
                attempt.finish(ok=True)
            except Exception as error:  # optional layer: never break a thinking round
                attempt.fail(error)
    summary = attempt.summary(mode)
    if baseline is not None:
        summary["query_sha256"] = text_sha256(query)
        summary.update(
            _compare(
                [str(r.get("evidence_id", r.get("id"))) for r in baseline[0]],
                [str(r.get("evidence_id", r.get("id"))) for r in (fused[0] if fused else [])],
            )
        )
        record_shadow(root, summary)
        return baseline
    if fused is None:
        results, diagnostics = index.ranked_search(
            query, memories, as_of=as_of, k=k, deadline_ms=deadline_ms
        )
    else:
        results, diagnostics = fused
    diagnostics = dict(diagnostics)
    diagnostics["semantic"] = {
        key: summary[key]
        for key in ("status", "strategy", "model", "latency_ms", "embed_tokens", "rerank_tokens")
    }
    return results, diagnostics


def self_evaluate() -> Record:
    """Static descriptor; does not read keys, databases or the network."""
    return {
        "module": "semantic_memory",
        "domain": "semantic (vector) memory recall and reranking fused with FTS5",
        "current_version": (
            "Bailian text-embedding-v4 / qwen3.7-text-embedding (1024d) + optional "
            "qwen3-rerank; RRF(60) with existing FTS5; off/shadow/on switch, FTS5 fallback"
        ),
        "control": {
            "level": "⚠️ constrained",
            "constraints": [
                "Cloud API: memory text and queries leave the server for Alibaba Bailian.",
                "Metered: about 0.5 CNY per million embedding tokens; rerank billed separately.",
                "Availability depends on network, account balance and provider rate limits.",
            ],
            "exit_path": (
                "Same-family open weights (Qwen3-Embedding / Qwen3-Reranker, Apache-2.0) can "
                "be self-hosted behind SemanticClient; vectors are keyed per model and "
                "re-embedded incrementally after a switch."
            ),
        },
        "known_limitations": [
            "Response field names follow the Bailian docs and are unverified in this sandbox.",
            "In-memory cosine scan; suited to fewer than ~50k vectors (≈200 MB at 50k).",
            "The text-chat child (HOME=<data root>/home, audit hook denying getaddrinfo) cannot "
            "call the provider itself: on mode there reports semantic_disabled "
            "reason=restricted_child once and keeps FTS5. Parent-side prefetch "
            "(semantic_memory.prefetch_for) is the supported way to feed that path.",
            "Search entries never backfill vectors (sync_limit=0); a cold history stays lexical "
            "until 'python3 packaging/semantic_memory.py backfill --limit N' or the exam script "
            "runs. The child also cannot embed a new query, so only prefetched ids fuse there.",
            "Metered spend is capped per local day (JARVIS_SEMANTIC_DAILY_TOKENS, default 200000); "
            "three consecutive provider failures open a 10-minute cooldown.",
            "MIN_SIMILARITY is a guess until tuned with a human-confirmed exam set.",
        ],
        "improvement_directions": [
            "Run the memory exam (scripts/memory_eval.py) and pick the embedding model by score.",
            "Promote shadow to on only when hybrid beats FTS5 without more no-answer hits.",
            "Self-host the open-weight models if data residency or cost requires it.",
        ],
        "last_evaluated_at": None,
    }


# ---------------------------------------------------------------- backfill command

def backfill(root: Path, *, limit: int, timeout: float = SYNC_TIMEOUT_SECONDS) -> Record:
    """Embed at most ``limit`` changed texts per corpus; never called from a search.

    ``limit`` is a hard cap on texts, not a per-batch slice: the loop stops as
    soon as either corpus reaches it, so a cold history costs one bounded run
    that an operator starts deliberately.
    """
    if limit <= 0:
        return {"status": "skipped", "reason": "limit", "product": 0, "mind": 0, "tokens": 0}
    reason = restricted_reason()
    if reason is not None:
        disable_surface("backfill", reason, root)
        return {"status": "semantic_disabled", "reason": reason, "product": 0, "mind": 0}
    budget = budget_for(root)
    if budget.exhausted():
        disable_surface("backfill", "daily_token_budget", root)
        return {
            "status": "semantic_disabled",
            "reason": "daily_token_budget",
            "product": 0,
            "mind": 0,
        }
    client = get_client()
    before = client.usage.tokens()
    product_written = 0
    mind_written = 0
    memory_db = root / "memory.db"
    if memory_db.exists():
        from product_memory import MemoryStore

        product_written = sync_product(
            MemoryStore(memory_db), client, limit=limit, timeout=timeout
        )
    remaining = max(0, limit - product_written)
    mind_db = root / "mind.db"
    if mind_db.exists() and remaining:
        from inner_loop import MindStore
        from inner_loop_fts import RecallIndex

        index = RecallIndex(MindStore(root))
        index.sync()
        mind_written = sync_recall(index, client, [], limit=remaining, timeout=timeout)
    return {
        "status": "ok",
        "product": product_written,
        "mind": mind_written,
        "tokens": client.usage.tokens() - before,
    }


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Semantic vector backfill (metered).")
    parser.add_argument("--data-root", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=SYNC_PER_QUERY)
    args = parser.parse_args(argv)
    if not args.data_root.is_dir():
        parser.error(f"{args.data_root} 不是已存在的数据目录；本命令不会新建它。")
    try:
        result = backfill(args.data_root, limit=max(0, args.limit))
    except SemanticError as error:
        # Sanitized code only; the key value never reaches stderr.
        parser.error("backfill failed: " + error.code)
    except Exception as error:  # storage/permission surprises: no traceback, no secrets
        parser.error("backfill failed: internal:" + type(error).__name__)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"ok", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
