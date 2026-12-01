"""JARVIS-owned non-secret route configuration and credential boundary.

This module is deliberately independent of the host Hermes resolver/configuration.
It stores six route fields, plus an optional ``fallbacks`` list of up to four
backup routes (each the same six fields and a dedicated ``key_file`` path; A2).
A config without ``fallbacks`` is byte-for-byte and hash-for-hash the original
six-field schema. Provider credentials are accepted only from a 0600 dedicated
key file or an already-open file descriptor and are never written by this
module. The single-user checks here are filesystem checks, not an OS sandbox or
a public-service security boundary.

Route binding stays per route (``bind_route`` over the six fields): every
backup route gets its own binding exactly like the primary one. Which routes
may share one data root is pinned separately by ``route-group.json`` in that
root (``read_route_group_pin``), so adding a backup route to config.json alone
can never redirect an existing timeline without the explicit migration step.
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import argparse
import contextlib
import fcntl
import hashlib
import json
import logging
import os
import select
import stat
import tempfile
from collections.abc import Collection, Generator, Mapping, Sequence
from datetime import UTC
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple, cast
from urllib.parse import urlsplit

CONFIG_FIELDS = frozenset(
    {"model", "provider", "base_url", "api_mode", "context_length", "reasoning_effort"}
)
# Optional backup routes (A2). Each entry is the six route fields plus the
# path of its own dedicated key file; the key itself never enters the config.
FALLBACKS_FIELD = "fallbacks"
FALLBACK_FIELDS = CONFIG_FIELDS | {"key_file"}
MAX_FALLBACKS = 4
BINDING_VERSION = 1
MAX_CONFIG_BYTES = 65536
MAX_KEY_BYTES = 4096
ROUTE_GROUP_PIN = "route-group.json"
# v2 also records the engine-pin hash of every approved route, so a root left
# on an approved backup route can be recognised (and moved back to the primary
# or migrated by switch_model) even after the config's fallbacks changed.
ROUTE_GROUP_VERSION = 2
MAX_ROUTE_GROUP_PIN_BYTES = 4096

_LOG = logging.getLogger(__name__)


class ConfigError(ValueError):
    """Configuration is malformed or outside the product route policy."""


class ConfigSecurityError(ConfigError):
    """A path, owner, permission, or endpoint violates the local boundary."""


class ConfigConflictError(ConfigError):
    """The caller attempted to overwrite a changed or unacknowledged config."""


class CredentialError(ConfigSecurityError):
    """Credentials were not supplied through an approved local channel."""


class ApiCredentials:
    """Metadata facade for the logical credential resource owned by this module.

    Actual credential ingress remains read_key; this hook never retrieves keys.
    """

    @staticmethod
    def self_evaluate() -> dict[str, object]:
        """Describe the credential boundary independently of route metadata."""
        from datetime import datetime

        return {
            "module": "api_credentials",
            "domain": "explicit key-file and anonymous-pipe credential ingress boundary",
            "current_version": (
                "product_config.read_key validates exclusive file/FD input, private file "
                "ownership and modes, bounded UTF-8 bytes and single-line key syntax"
            ),
            "known_limitations": [
                "Credentials are returned as Python text to the caller, not held in a separate broker process or guaranteed zeroized.",
                "FD reads bound each select wait but do not enforce a whole-read deadline; accepted pipe descriptors are a local trust boundary.",
                "The boundary validates credential syntax and filesystem metadata, not provider validity, revocation or rotation.",
            ],
            "improvement_directions": [
                "Introduce a total read deadline and distinguish syntax acceptance from provider-side authentication health.",
                "Move long-lived credential custody to an explicitly designed broker before making process-isolation claims.",
            ],
            "last_evaluated_at": datetime.now(UTC).isoformat(),
        }


class FallbackRoute(NamedTuple):
    """One validated backup route: six route fields plus its key-file path."""

    values: Mapping[str, object]
    key_file: Path
    sha256: str


class ConfigSnapshot(NamedTuple):
    path: Path
    # Always exactly the six PRIMARY route fields, so every existing consumer
    # (bind_route, launcher, web/voice) keeps seeing the original schema.
    values: Mapping[str, object]
    # SHA-256 of the primary route fields (== binding.config_sha256).
    sha256: str
    fallbacks: tuple[FallbackRoute, ...] = ()
    # SHA-256 of the whole canonical document; equals ``sha256`` when no
    # fallbacks are configured. Optimistic writes compare against this one.
    document_sha256: str = ""
    # Runtime (strict_fallbacks=False) reads only: how many configured backup
    # routes were invalid and dropped. Always 0 for a strict read.
    fallbacks_dropped: int = 0


class RouteBinding(NamedTuple):
    values: Mapping[str, object]
    data_root: Path
    config_sha256: str
    data_root_sha256: str
    binding_sha256: str
    version: int = BINDING_VERSION


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _canonical(values: Mapping[str, object]) -> bytes:
    return json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )


def sha256_config(values: Mapping[str, object]) -> str:
    return hashlib.sha256(_canonical(values)).hexdigest()


# --- Media (DashScope image/video) wiring ---------------------------------
# The switch defaults to off: when unset or anything other than "on" the
# engine-home stays byte-identical to the pre-media build. The key file path
# is handed to us by a systemd drop-in; its *contents* are read here and only
# ever placed into the child process env -- never logged, reported, or written
# to a config file.
MEDIA_MODE_ENV = "JARVIS_MEDIA_MODE"
MEDIA_KEY_ENV = "JARVIS_DASHSCOPE_KEY"
MEDIA_KEY_FILE_ENV = "JARVIS_DASHSCOPE_KEY_FILE"
MEDIA_PLUGINS: tuple[str, ...] = (
    "image_gen/dashscope", "video_gen/dashscope",
    "image_gen/token01", "video_gen/token01",
)
#: 豆比特中转站（token01.net）的钥匙单独走一条通路：图片/视频自 2026-11-22 起由它承载。
MEDIA_TOKEN01_KEY_ENV = "JARVIS_TOKEN01_KEY"
MEDIA_TOKEN01_KEY_FILE_ENV = "JARVIS_TOKEN01_KEY_FILE"


def media_mode_on(environ: Mapping[str, str] | None = None) -> bool:
    """True only for an explicit ``on`` (case-insensitive, trimmed)."""
    source = os.environ if environ is None else environ
    value = source.get(MEDIA_MODE_ENV)
    return isinstance(value, str) and value.strip().lower() == "on"


def media_plugin_dirs(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """Bundled engine plug-ins to pin when media mode is on; else empty."""
    return MEDIA_PLUGINS if media_mode_on(environ) else ()


def media_key_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Read the DashScope key file into ``{JARVIS_DASHSCOPE_KEY: <value>}``.

    Returns ``{}`` when media mode is off, the path is unset/missing/empty, or
    the file cannot be read -- callers degrade to an unavailable provider
    instead of failing the turn. The value is intentionally never logged.
    """
    if not media_mode_on(environ):
        return {}
    source = os.environ if environ is None else environ
    key_path = source.get(MEDIA_KEY_FILE_ENV)
    if not isinstance(key_path, str) or not key_path.strip():
        return {}
    try:
        text = Path(key_path).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return {}
    if not text:
        return {}
    return {MEDIA_KEY_ENV: text}


def media_token01_key_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Read the token01 (豆比特) key file into ``{JARVIS_TOKEN01_KEY: <value>}``.

    Same contract as the DashScope reader: media mode off, missing path, or an
    unreadable file all degrade to ``{}`` (providers report unavailable), and the
    value is never logged.
    """
    if not media_mode_on(environ):
        return {}
    source = os.environ if environ is None else environ
    key_path = source.get(MEDIA_TOKEN01_KEY_FILE_ENV)
    if not isinstance(key_path, str) or not key_path.strip():
        return {}
    try:
        text = Path(key_path).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return {}
    if not text:
        return {}
    return {MEDIA_TOKEN01_KEY_ENV: text}


# --- Auxiliary (Hermes auxiliary-model slots) wiring -----------------------
# The chat/thinking engine runs ONE direct completion per turn (see
# ``chat_entry._chat_turn``: it borrows ``agent.client`` and never calls
# ``agent.run()``).  A Hermes agent in that shape can reach exactly two
# auxiliary slots *inside a turn* -- ``compression`` (context compaction while
# a turn runs) and ``vision`` (an image on the wire) -- so only those two are
# emitted. Neither fires today (``compression.enabled`` is pinned false and web
# /voice turns carry text only); routing them now means the day the CEO turns
# compression on or an image arrives, the call already goes to the configured
# model with a key_env credential instead of the main model.
# Everything else (``title_generation``, ``skills_hub``, ``approval``, ``mcp``,
# ``review``/``background_review``, ``curator``, ``monitor``, ``goal_judge``,
# ``kanban_*``, ``triage_specifier``, ``profile_describer``, ``voice_chat``,
# ``tts_audio_tags``, ``memory_query_rewrite``, ``moa_*``) is reachable only
# from a full agent loop, a tool, the CLI/Kanban/MoA surfaces, the voice
# gateway or the memory plugin -- none of which this product path runs.
ENGINE_AUX_SLOTS: tuple[str, ...] = ("compression", "vision")
#: Every slot upstream ships, so a stale block naming one of these can be
#: recognised as "policy moved on" (calibratable) instead of "tampered".
ENGINE_AUX_KNOWN_SLOTS: frozenset[str] = frozenset(
    {
        "approval",
        "background_review",
        "compression",
        "curator",
        "goal_judge",
        "kanban_decomposer",
        "mcp",
        "memory_query_rewrite",
        "moa_aggregator",
        "moa_reference",
        "monitor",
        "profile_describer",
        "review",
        "skills_hub",
        "title_generation",
        "triage_specifier",
        "tts_audio_tags",
        "vision",
        "voice_chat",
    }
)
#: Fields an emitted slot entry may carry (``api_key`` is deliberately absent:
#: the pinned text is a credential-free document, only a key_env NAME travels).
ENGINE_AUX_FIELDS: tuple[str, ...] = (
    "provider",
    "model",
    "base_url",
    "key_env",
    "api_mode",
    "timeout",
    "reasoning_effort",
)
#: The only environment variables the child is allowed to carry a secret in.
ENGINE_AUX_KEY_NAMES: tuple[str, ...] = (
    "JARVIS_DEEPSEEK_KEY",
    "JARVIS_DASHSCOPE_KEY",
    "JARVIS_77API_KEY",
    "JARVIS_77API_GPT_KEY",
    # 2026-11-26：aicoming（gptcoming.cn）辅助槽钥匙。
    "JARVIS_GPTCOMING_KEY",
    # 2026-11-27：媒体插件（token01/豆比特）钥匙。launcher 会把它注入引擎环境，
    # 但名单里没有它时所有冷子进程死于 EnvironmentDiffError（热子进程因跳过比较才幸免）。
    "JARVIS_TOKEN01_KEY",
)
#: Named provider -> (endpoint, key_env) as rendered by
#: ``deploy/engine-config.template.yaml``.  The pin text has no ``providers``
#: block (it is a route document, not a full engine home), so a slot that names
#: one of these providers is resolved here; a test keeps this table equal to the
#: template so the two sources cannot drift.
AUX_PROVIDER_ROUTES: dict[str, dict[str, str]] = {
    "jarvis-deepseek": {
        "base_url": "https://api.deepseek.com",
        "key_env": "JARVIS_DEEPSEEK_KEY",
    },
    "jarvis-77api": {
        "base_url": "https://77api.top/v1",
        "key_env": "JARVIS_77API_KEY",
    },
    # Claude 两条线只用于主脑/CEO 的 Anthropic Messages 出口，不进辅助槽
    # （辅助槽只发 OpenAI wire；AUX_ENDPOINT_KEY_ENV 仍把 77api.top 绑定到
    # JARVIS_77API_KEY，因此命名这两个 provider 的槽会被安全丢弃）。
    "jarvis-77api-gpt": {
        "base_url": "https://77api.top/v1",
        "key_env": "JARVIS_77API_GPT_KEY",
    },
    "jarvis-77api-claude": {
        "base_url": "https://77api.top",
        "key_env": "JARVIS_77API_CLAUDE_KEY",
    },
    "jarvis-77api-claude-095": {
        "base_url": "https://77api.top",
        "key_env": "JARVIS_77API_CLAUDE_095_KEY",
    },
    "jarvis-dashscope": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "key_env": "JARVIS_DASHSCOPE_KEY",
    },
    # 2026-11-26 Sir 令：deepseek-v4.1-flash 三档（1017/稳定/官渠高缓）全走这一条。
    "jarvis-gptcoming": {
        "base_url": "https://api.gptcoming.cn/v1",
        "key_env": "JARVIS_GPTCOMING_KEY",
    },
}
#: host -> the ONE key_env that may travel to it.  Copied from the ``providers``
#: block of ``deploy/engine-config.template.yaml`` (a test keeps the two equal).
#: The allowlist lives in code, never in policy: ``company/policy.json`` and
#: ``lane-home/config.yaml`` are editor-writable files, and a slot naming any
#: other endpoint would send its key there. The host decides the variable too,
#: so one provider's key can never ride to another provider's endpoint.
AUX_ENDPOINT_KEY_ENV: dict[str, str] = {
    "api.deepseek.com": "JARVIS_DEEPSEEK_KEY",
    "77api.top": "JARVIS_77API_KEY",
    "dashscope.aliyuncs.com": "JARVIS_DASHSCOPE_KEY",
    "api.gptcoming.cn": "JARVIS_GPTCOMING_KEY",
}
#: ``compression.enabled`` in every pinned document (see :func:`engine_pin_core`).
#: The chat/thinking path is a single direct completion, so compression stays
#: off; a slot whose switch is off is never called, so its key is not injected.
ENGINE_COMPRESSION_ENABLED = False
#: env name -> key file, matching ``delegation_lane.KEY_FILES``.  Values are
#: read at dispatch time and never logged, reported or written anywhere.
AUX_KEY_FILES: dict[str, str] = {
    "JARVIS_DEEPSEEK_KEY": _site_path("/etc/jarvis/deepseek-official.key"),
    "JARVIS_DASHSCOPE_KEY": _site_path("/etc/jarvis/dashscope.key"),
    "JARVIS_77API_KEY": _site_path("/etc/jarvis/api.key"),
    "JARVIS_77API_GPT_KEY": _site_path("/etc/jarvis/77api-gpt.key"),
    "JARVIS_GPTCOMING_KEY": _site_path("/etc/jarvis/gptcoming-ds.key"),
}
#: per-key overrides (systemd drop-ins / tests); empty means "use the default".
AUX_KEY_FILE_ENVS: dict[str, str] = {
    "JARVIS_DEEPSEEK_KEY": "JARVIS_DEEPSEEK_KEY_FILE",
    "JARVIS_DASHSCOPE_KEY": "JARVIS_DASHSCOPE_KEY_FILE",
    "JARVIS_77API_KEY": "JARVIS_77API_KEY_FILE",
    "JARVIS_77API_GPT_KEY": "JARVIS_77API_GPT_KEY_FILE",
    "JARVIS_GPTCOMING_KEY": "JARVIS_GPTCOMING_KEY_FILE",
}
POLICY_FILE_ENV = "JARVIS_COMPANY_POLICY"
LANE_HOME_CONFIG_ENV = "JARVIS_LANE_HOME_CONFIG"


def _product_home(environ: Mapping[str, str] | None = None) -> Path:
    """Where the running product keeps ``loop-data`` (``HOME`` of the service).

    Production runs every JARVIS unit with ``HOME=/var/lib/jarvis`` (see
    ``deploy/systemd``), so the auxiliary policy resolves to
    ``/var/lib/jarvis/loop-data/{company/policy.json,lane-home/config.yaml}``
    without a new drop-in. Anywhere else -- a dev box, the test runner -- those
    files simply do not exist and the engine keeps upstream's "inherit the main
    model" default, which also keeps every test that asserts exact pin bytes
    independent of the host.
    """
    source = os.environ if environ is None else environ
    home = source.get("JARVIS_HOME") or source.get("HOME") or str(Path.home())
    return Path(home)


def default_policy_file(root: Path | None, environ: Mapping[str, str] | None = None) -> Path:
    """Policy file for a data root (``<root>/company/policy.json``).

    Root-relative on purpose: the policy that governs a data root lives in it,
    every caller (launcher, child, migration) knows the root, and a test root
    carries no host policy. ``JARVIS_COMPANY_POLICY`` overrides for one-off
    runs. Without a root the product home is used, which only the operator
    CLI needs.
    """
    source = os.environ if environ is None else environ
    if source.get(POLICY_FILE_ENV):
        return Path(source[POLICY_FILE_ENV])
    if root is not None:
        return root / "company" / "policy.json"
    return _product_home(source) / "loop-data" / "company" / "policy.json"


def default_lane_home_config(root: Path | None, environ: Mapping[str, str] | None = None) -> Path:
    """Delegation lane config for a data root (``<root>/lane-home/config.yaml``)."""
    source = os.environ if environ is None else environ
    if source.get(LANE_HOME_CONFIG_ENV):
        return Path(source[LANE_HOME_CONFIG_ENV])
    if root is not None:
        return root / "lane-home" / "config.yaml"
    return _product_home(source) / "loop-data" / "lane-home" / "config.yaml"
_AUX_TEXT_FIELDS = ("provider", "model", "base_url", "api_mode", "reasoning_effort")


def _aux_text(value: object, *, limit: int = 256) -> str | None:
    """A short single-line string, or None for anything else (no coercion)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > limit or any(ch in text for ch in "\r\n\t\0"):
        return None
    return text


def _aux_key_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    if name in ENGINE_AUX_KEY_NAMES:
        return name
    return None


def aux_endpoint_key_env(base_url: object) -> str | None:
    """The one ``key_env`` allowed to travel to ``base_url``, or None to refuse.

    https only (a plaintext hop would expose the key and the prompt), no
    credentials embedded in the URL, the default TLS port only (another port is
    another server), and the host must be one the deploy template registers as
    a JARVIS provider.  A policy file is untrusted input here: a slot that fails
    this check is dropped with a warning (policy source) or judged ``tamper``
    (pinned file), never routed.
    """
    text = _aux_text(base_url, limit=512)
    if text is None:
        return None
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return None
    if port is not None and port != 443:
        return None
    return AUX_ENDPOINT_KEY_ENV.get((parsed.hostname or "").lower())


#: 一台主机**允许**的钥匙集合。77api.top 上有四个分组（通用/Claude/GPT/Gemini），
#: 每组钥匙只能调自己组的模型，所以“一主机一把钥匙”会把合法槽位误杀。
#: 槽位声明的 key_env 必须落在该主机的集合里，否则一律拒绝。
AUX_ENDPOINT_KEY_ENVS: dict[str, tuple[str, ...]] = {
    host: (env,) for host, env in AUX_ENDPOINT_KEY_ENV.items()
}
AUX_ENDPOINT_KEY_ENVS["77api.top"] = (
    "JARVIS_77API_KEY",
    "JARVIS_77API_GPT_KEY",
)


def aux_endpoint_key_envs(base_url: object) -> tuple[str, ...]:
    """``base_url`` 允许携带的所有 ``key_env``（含 https 校验）；空表示拒绝。"""
    single = aux_endpoint_key_env(base_url)
    if single is None:
        return ()
    parsed = urlsplit(str(base_url))
    return AUX_ENDPOINT_KEY_ENVS.get((parsed.hostname or "").lower(), (single,))


def _normalize_aux_slot(slot: str, entry: object) -> dict[str, object] | None:
    """One emitted slot entry, or None when the source entry is unusable.

    A slot must name a model and either a known JARVIS provider or an explicit
    ``base_url`` plus the ``key_env`` that endpoint's provider owns.  Inline
    credentials are rejected (never silently dropped): the pinned text is
    readable by the turn and must never carry a secret.
    """
    if not isinstance(entry, Mapping):
        return None
    values = cast(Mapping[str, object], entry)
    if values.get("enabled") is False:
        return None
    if values.get("api_key") not in (None, "") or values.get("api_key_env") not in (None, ""):
        raise ConfigError(f"辅助模型槽 {slot} 不得内联凭据，只能用 key_env")
    model = _aux_text(values.get("model"))
    if model is None:
        return None
    provider = _aux_text(values.get("provider"))
    base_url = _aux_text(values.get("base_url"), limit=512)
    key_env = _aux_key_name(values.get("key_env") or values.get("api_key_env"))
    route = AUX_PROVIDER_ROUTES.get(provider or "")
    if route is not None:
        base_url, key_env = route["base_url"], route["key_env"]
    elif base_url is None or key_env is None:
        return None
    endpoint_key = aux_endpoint_key_env(base_url)
    if endpoint_key is None:
        raise ConfigError(
            f"辅助模型槽 {slot} 的 base_url 必须是受信任 provider 的 https 端点"
        )
    allowed_keys = aux_endpoint_key_envs(base_url)
    if key_env not in allowed_keys:
        raise ConfigError(f"辅助模型槽 {slot} 的 key_env 与 base_url 所属 provider 不匹配")
    normalized: dict[str, object] = {
        "provider": "custom",
        "model": model,
        "base_url": base_url,
        "key_env": key_env,
    }
    for field in ("api_mode", "reasoning_effort"):
        text = _aux_text(values.get(field), limit=64)
        if text is not None:
            normalized[field] = text
    timeout = values.get("timeout")
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and 0 < timeout <= 3600:
        normalized["timeout"] = float(timeout)
    return normalized


def _aux_entries(document: object) -> Mapping[str, object]:
    """``{slot: entry}`` from a policy document's ``roles.auxiliary`` or ``auxiliary``."""
    if not isinstance(document, Mapping):
        return {}
    roles = document.get("roles")
    block: object = roles.get("auxiliary") if isinstance(roles, Mapping) else None
    if block is None:
        block = document.get("auxiliary")
    return block if isinstance(block, Mapping) else {}


def _load_yaml_document(path: Path) -> object:
    """Best-effort YAML/JSON read; an absent file yields ``{}``.

    An existing but unreadable/undecodable source is logged: a
    silently empty auxiliary block would look like "no policy configured" and
    quietly send those calls to the main model.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        if path.exists():
            _LOG.warning("engine_aux_source_unreadable path=%s", path)
        return {}
    try:
        import yaml  # type: ignore[import-not-found]

        document = yaml.safe_load(text)
    except Exception:  # noqa: BLE001 - PyYAML optional; JSON is the other dialect
        try:
            document = json.loads(text)
        except ValueError:
            _LOG.warning("engine_aux_source_undecodable path=%s", path)
            return {}
    if document is not None and not isinstance(document, Mapping):
        _LOG.warning("engine_aux_source_not_a_mapping path=%s", path)
        return {}
    return {} if document is None else cast(Mapping[str, object], document)


def worker_policy(
    root: Path | None,
    *,
    policy_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Worker-lane policy: the ``roles.worker`` block of the CEO policy file.

    The policy is the single source of truth for how background workers may be
    split and which model owns which kind of work.  An absent/unreadable file
    yields ``{}`` so callers keep the historical single-child behaviour; this
    function never invents defaults of its own.
    """
    document = _load_yaml_document(policy_path or default_policy_file(root, environ))
    if not isinstance(document, Mapping):
        return {}
    roles = document.get("roles")
    block: object = roles.get("worker") if isinstance(roles, Mapping) else None
    if block is None:
        block = document.get("worker")
    return dict(block) if isinstance(block, Mapping) else {}


def worker_lane_count(policy: Mapping[str, object] | None, default: int = 1, maximum: int = 8) -> int:
    """Resolve ``roles.worker.lanes`` (falling back to ``max_parallel``)."""
    block = policy if isinstance(policy, Mapping) else {}
    raw = block.get("lanes", block.get("max_parallel"))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = int(default)
    return max(1, min(value, max(1, int(maximum))))


#: The only three messages ``worker_model_route`` itself raises on this path.
#: Nothing else may be logged: a character-class check is not proof of anything
#: (r1 finding 1) — a lowercase, underscore-joined key would sail through it.
_WORKER_ROUTE_CODES = frozenset(
    {
        "roster_missing_or_model_empty",
        "route_unregistered_or_ambiguous",
        "route_key_unavailable",
        "route_endpoint_invalid",
    }
)

#: Worker slots this build dispatches; ``purpose`` reaches here from config in
#: ``task_workers._worker_capabilities``, so it is whitelisted, never echoed.
_WORKER_SLOTS = frozenset(
    {"vision", "image", "video", "audio", "chat", "inner", "compression",
     "embedding", "review", "worker"}
)


_SECRET_SHAPED_PREFIXES = ("sk-", "pk-", "rk-", "bearer", "token", "secret", "password")


def _code_text(value: object, limit: int = 64) -> str:
    """Return ``value`` only when it is a short lowercase code, else ``<hidden>``.

    Kept as the module's single text sanitiser (the name the review asked for):
    lowercase letters, digits and underscores only, at most ``limit`` characters.
    """

    if type(value) is not str or not value or len(value) > limit:
        return "<hidden>"
    try:
        if set(value) <= _CODE_ALPHABET:
            return value
    except (TypeError, ValueError):
        return "<hidden>"
    return "<hidden>"


def _route_code(exc: BaseException) -> str:
    """The fixed code this module raised, or ``<hidden>`` — never free text.

    ``str(exc)`` is untrusted twice over: an exception's ``__str__`` can raise,
    and only an exact match against our own three codes is accepted.
    """

    try:
        text = "".join([str(exc)])  # plain str even when the message is a subclass
    except BaseException:
        return "<hidden>"
    if type(text) is not str:
        return "<hidden>"
    try:
        return text if text in _WORKER_ROUTE_CODES else "<hidden>"
    except (TypeError, ValueError):
        return "<hidden>"


#: Exact exception types this path can legitimately see. Matching is by identity,
#: never by name: ``type(name, (Exception,), {})`` can mint a class whose *name* is
#: a credential, so the name is never read at all (r3 finding 1).
_KNOWN_ERROR_LABELS = (
    (OSError, "OSError"),
    (KeyError, "KeyError"),
    (AttributeError, "AttributeError"),
    (ValueError, "ValueError"),
    (TypeError, "TypeError"),
    (RuntimeError, "RuntimeError"),
)


def _type_text(exc: BaseException) -> str:
    """Fixed label for the exception's type, chosen by identity; ``<error>`` otherwise."""

    try:
        import model_roster

        if type(exc) is model_roster.RosterError:
            return "RosterError"
    except Exception:
        pass
    for cls, label in _KNOWN_ERROR_LABELS:
        try:
            if type(exc) is cls:
                return label
        except Exception:
            continue
    return "<error>"


def _purpose_text(value: object) -> str:
    """Worker slot name from a whitelist; anything else is ``<hidden>``."""

    if type(value) is not str:
        return "<hidden>"
    try:
        return value if value in _WORKER_SLOTS else "<hidden>"
    except (TypeError, ValueError):
        return "<hidden>"


#: The engine's schema has no notion of a named line: an auxiliary route it can
#: read is always ``provider: custom`` plus a ``base_url``.
ENGINE_CUSTOM_PROVIDER = "custom"


def _url_host(value: object) -> str:
    """Lowercase host of an ``http(s)`` endpoint, or '' when it is not one.

    The engine-facing auxiliary entries carry ``provider: custom`` plus a
    ``base_url`` (that is the engine's own schema), while the roster identifies a
    line by name. Comparing hosts is what lets the two shapes agree without
    teaching the engine the roster vocabulary or the roster the engine's.

    Parsing is delegated to :func:`urllib.parse.urlsplit` and a scheme is
    **required**: a bare ``host/path//other`` string, or a query that happens to
    contain an ``@``, must never be mistaken for an authority (r1 findings 1-2).
    """

    if not isinstance(value, str) or not value or len(value) > 2048:
        return ""
    if not value.isascii() or any(not 0x21 <= ord(char) <= 0x7E for char in value):
        return ""  # any control char / whitespace (incl. Unicode) is refused, never normalised
    try:
        parts = urlsplit(value)
    except (ValueError, UnicodeError):
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    try:
        port = parts.port  # raises ValueError on a non-numeric/out-of-range port
    except ValueError:
        return ""
    if port is not None and not 1 <= port <= 65535:
        return ""
    host = (parts.hostname or "").lower()
    if host.endswith("."):
        host = host[:-1]  # one trailing dot is the FQDN form; more is not a host
    if host.endswith("."):
        return ""
    if not host or len(host) > 253:
        return ""
    if not set(host) <= set("abcdefghijklmnopqrstuvwxyz0123456789.-"):
        return ""
    return host if "." in host else ""


def _url_key(value: object) -> str:
    """Normalised ``scheme://host[:port]/path`` identity of an endpoint, or ''.

    Comparing hosts alone cannot tell ``/team-a/v1`` from ``/team-b/v1`` on one
    host, so the whole endpoint is compared. Scheme and host are lowercased and a
    single trailing dot (the FQDN form) is removed; the **path is compared
    verbatim** — ``/v1`` and ``/v1/`` are different endpoints here, because a
    gateway may route them differently. An invalid port, credentials, a query, a
    fragment, a doubled slash in the path, or any non-ASCII/non-printable
    character rejects the whole value.
    """

    host = _url_host(value)
    if not host or not isinstance(value, str):
        return ""
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return ""
    # Credentials, a query or a fragment mean this is not a plain provider
    # endpoint: two such URLs can differ in tenancy or key and must never be
    # treated as the same line (r6 finding 1).
    if parts.username or parts.password or parts.query or parts.fragment:
        return ""
    path = parts.path
    if "//" in path:  # `//` in a path is gateway-dependent; refuse to guess
        return ""
    authority = host if port is None else f"{host}:{port}"
    return f"{parts.scheme.lower()}://{authority}{path}"


def worker_model_route(
    policy: Mapping[str, object] | None,
    purpose: str,
    default_model: str,
    default_provider: str,
    *,
    root: Path | None = None,
) -> tuple[str, str, Any | None]:
    """Resolve a specialised route and retain its exact roster entry."""
    block = policy if isinstance(policy, Mapping) else {}
    models = block.get("models")
    entry: object = None
    if isinstance(models, Mapping):
        entry = models.get(purpose)
        if entry is None:
            entry = models.get("*") or models.get("default")
    if entry is None:
        return default_model, default_provider, None
    requested_provider = ""
    requested_host = ""
    if isinstance(entry, str) and entry.strip():
        requested_model = entry.strip()
    elif isinstance(entry, Mapping):
        requested_model = _aux_text(entry.get("model")) or ""
        requested_provider = _aux_text(entry.get("provider")) or ""
        # Engine-shaped entries name their endpoint instead of a roster line.
        entry_base = entry.get("base_url")
    else:
        requested_model = ""
    try:
        # Merely *having* the key counts as declaring an endpoint, so an empty or
        # unparsable value can never be read as "no constraint".
        declared_base = isinstance(entry, Mapping) and "base_url" in entry
        requested_endpoint = _url_key(entry.get("base_url")) if isinstance(entry, Mapping) else ""
        requested_host = _url_host(entry.get("base_url")) if isinstance(entry, Mapping) else ""
        # An entry that names an endpoint must name a usable one, and "custom" is
        # only meaningful together with an endpoint: neither may degrade into
        # "no constraint at all" (r3 findings 1-2).
        if declared_base and not (requested_host and requested_endpoint):
            raise ValueError("route_endpoint_invalid")
        if requested_provider == ENGINE_CUSTOM_PROVIDER and not requested_host:
            raise ValueError("route_endpoint_invalid")
        import model_roster
        roster = model_roster.load_existing(root or Path(
            os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data"))))
        if roster is None or not requested_model:
            raise model_roster.RosterError("roster_missing_or_model_empty")
        matches = []
        for item in roster.models.values():
            relay = roster.relays.get(item.relay)
            if item.disabled or relay is None or relay.disabled:
                continue
            if requested_model not in {item.id, item.model}:
                continue
            # "custom" is the engine's own placeholder name for "an endpoint I was
            # handed"; for those entries the endpoint decides, not the name.
            provider_matches = (
                not requested_provider
                or requested_provider == ENGINE_CUSTOM_PROVIDER
                or requested_provider in {item.relay, "jarvis-" + item.relay}
            )
            # An engine-shaped entry (provider "custom" + base_url) matches the one
            # roster line that points at the same endpoint — nothing else could.
            # Each constraint applies whenever the entry carries it, so a wrong
            # endpoint is refused even if the provider name happens to agree
            # (r2 finding 1).
            endpoint_matches = not requested_endpoint or _url_key(item.base_url) == requested_endpoint
            if not (provider_matches and endpoint_matches):
                continue
            matches.append(item)
        if len(matches) != 1:
            raise model_roster.RosterError("route_unregistered_or_ambiguous")
        item = matches[0]
        if model_roster.key_file_problem(item.key_file, item.base_url):
            raise model_roster.RosterError("route_key_unavailable")
        return item.model, "jarvis-" + item.relay, item
    except Exception as exc:  # noqa: BLE001 - invalid policy routes never reach a child
        # Incident 2026-11-14: the log said only "reason=RosterError", so the
        # failing check (roster missing / route unregistered or ambiguous / key
        # unavailable) was unknowable after the fact. The messages raised on this
        # path are this product's own fixed codes, so a code-shaped value is safe
        # to surface; anything else is reported as <hidden> so no free text from
        # an unexpected exception can reach the journal.
        logging.getLogger(__name__).warning(
            "worker_model_rejected purpose=%s reason=%s detail=%s",
            _purpose_text(purpose),
            _type_text(exc),
            _route_code(exc),
        )
        raise ConfigError("worker_model_unregistered") from exc


#: 花名册线路名 -> 引擎 provider 的显式兜底表（先按线路自己的 base_url/key_file
#: 推导，推不出来才查这里；表外一律拒绝）。线路名是花名册登记的名字，引擎只认
#: ``AUX_PROVIDER_ROUTES`` 的键，CEO 计划步骤里写的是前者。
ROSTER_LINE_ENGINE_PROVIDERS: dict[str, str] = {
    "deepseek": "jarvis-deepseek",
    "deepseek-official": "jarvis-deepseek",
    "77api": "jarvis-77api",
    "77api-gpt": "jarvis-77api",
    "77api-claude": "jarvis-77api-claude",
    "77api-claude-095": "jarvis-77api-claude-095",
    "dashscope": "jarvis-dashscope",
}


def engine_provider_for_route(base_url: object, api_mode: object = "chat_completions",
                              key_file: object = "", injection_tokens: object = 0) -> str:
    """由花名册线路的 endpoint 推导引擎 provider；推不出来返回空串（调用方 fail closed）。

    只看线路自己的事实（主机/路径、协议、key 文件名、注入 token），不信线路名。
    """
    try:
        parts = urlsplit(str(base_url or "").strip())
    except ValueError:
        return ""
    host = (parts.hostname or "").lower()
    path = parts.path.rstrip("/")
    mode = str(api_mode or "chat_completions")
    if parts.scheme != "https":
        return ""
    if host == "api.deepseek.com" and mode == "chat_completions" and path in ("", "/v1"):
        return "jarvis-deepseek"
    if (host == "dashscope.aliyuncs.com" and mode == "chat_completions"
            and path == "/compatible-mode/v1"):
        return "jarvis-dashscope"
    if host == "77api.top":
        if mode == "chat_completions" and path == "/v1":
            return "jarvis-77api"
        if mode == "anthropic_messages" and path == "":
            injected = False
            try:
                injected = int(injection_tokens or 0) > 0
            except (TypeError, ValueError):
                injected = True
            name = Path(str(key_file or "")).name
            if injected or "095" in name:
                return "jarvis-77api-claude-095"
            return "jarvis-77api-claude"
    return ""


def step_engine_route(
    provider: str,
    model_id: str,
    *,
    root: Path | None = None,
) -> tuple[str, str, Any | None]:
    """CEO 步骤的 (花名册线路名, 模型 id) -> (引擎 model, 引擎 provider, 花名册条目)。

    * 所有写法（花名册线路名，或直接写引擎 provider，即 ``AUX_PROVIDER_ROUTES`` 的键）都先加载花名册、
      先过登记/停用检查；没有“已经是引擎 provider 就直接放行”的捷径。直接写引擎 provider 只是
      花名册条目的别名：要求存在同模型的唯一启用条目（模型与线路都未 disabled；启用条目数 >1 即
      ``worker_provider_ambiguous``，不按 model 去重），且该条目自己的 endpoint 推导出的引擎
      provider 恰好是这个名字；
    * 花名册里有同线路同模型的唯一启用条目：按条目的 base_url/key_file 推导；
    * 其余（花名册读不了/不存在、无启用条目、已禁用、未登记）：``ConfigError``，由调用方
      NotDispatched（fail closed）。:data:`ROSTER_LINE_ENGINE_PROVIDERS` 不再用作兜底。

    ``AUX_PROVIDER_ROUTES`` 的合法调用方（辅助槽 :func:`engine_auxiliary` / ``engine_aux_key_env``）
    直接读该表、不经过本函数，所以收掉这个捷径不影响它们；本函数只服务 CEO 步骤派发。
    """
    name = (provider or "").strip()
    # fail closed：花名册读不了、没有这条线路+模型的“启用”条目，一律不派发。
    # 旧版在这里退回 ROSTER_LINE_ENGINE_PROVIDERS 按线路名猜 provider，且对引擎 provider 直接
    # 返回（绕过花名册的 disabled/未登记控制）；花名册是唯一的准入来源。
    try:
        import model_roster
        roster = model_roster.load_existing(root or Path(
            os.environ.get("JARVIS_DATA_ROOT", _site_path("/var/lib/jarvis/loop-data"))))
    except Exception as exc:  # noqa: BLE001 - roster outage must not widen access
        raise ConfigError("worker_roster_unavailable") from exc
    if roster is None:
        raise ConfigError("worker_roster_unavailable")
    direct_engine = name in AUX_PROVIDER_ROUTES
    matches = []
    for item in roster.models.values():
        relay = roster.relays.get(item.relay)
        if (item.disabled or relay is None or relay.disabled
                or model_id not in {item.id, item.model}):
            continue
        if direct_engine:
            if engine_provider_for_route(
                    item.base_url, item.api_mode, item.key_file, item.injection_tokens) != name:
                continue
        elif item.relay != name:
            continue
        matches.append(item)
    # 两种写法同一口径：匹配到的启用条目必须恰好一条。多条（哪怕 model 相同，花名册条目的
    # relay/base_url/key_file 也可能不同）无法证明走的是同一条线路，一律不派发。
    if len(matches) > 1:
        raise ConfigError("worker_provider_ambiguous")
    if not matches:
        raise ConfigError("worker_provider_unmapped")
    item = matches[0]
    engine = engine_provider_for_route(
        item.base_url, item.api_mode, item.key_file, item.injection_tokens)
    if not engine:
        raise ConfigError("worker_provider_unmapped")
    return item.model, engine, item


def worker_model(
    policy: Mapping[str, object] | None,
    purpose: str,
    default_model: str,
    default_provider: str,
    *,
    root: Path | None = None,
) -> tuple[str, str]:
    model, provider, _entry = worker_model_route(
        policy, purpose, default_model, default_provider, root=root)
    return model, provider


def engine_auxiliary(
    environ: Mapping[str, str] | None = None,
    *,
    root: Path | None = None,
    policy_path: Path | None = None,
    lane_path: Path | None = None,
) -> dict[str, dict[str, object]]:
    """Auxiliary-model routing for the chat/thinking engine, policy first.

    One source of truth: the CEO policy file's ``roles/auxiliary`` block wins
    per slot, and anything it does not name falls back to the delegation lane's
    ``auxiliary`` block (``<root>/lane-home/config.yaml``), so the chat engine
    and the sub-agent channel route the same slots the same way. Only
    :data:`ENGINE_AUX_SLOTS` are emitted (see the comment above), each entry is
    credential-free and carries a ``key_env`` NAME only. Returns ``{}`` when no
    source exists or nothing usable is configured -- the engine then keeps its
    upstream "inherit the main model" default.

    ``root`` is the data root, so the launcher and the child resolve the same
    files; without it (a pure formatting call) the product home is used and a
    test root stays policy-free.
    """
    source = os.environ if environ is None else environ
    policy = policy_path or default_policy_file(root, source)
    lane = lane_path or default_lane_home_config(root, source)
    policy_block = _aux_entries(_load_yaml_document(policy))
    lane_block = _aux_entries(_load_yaml_document(lane))
    merged: dict[str, dict[str, object]] = {}
    for slot in ENGINE_AUX_SLOTS:
        # The policy owns a slot it names -- including "off" (enabled: false) or
        # an entry we cannot use; falling through to the lane there would make an
        # explicit decision silently ineffective.
        source_block = policy_block if slot in policy_block else lane_block
        if slot not in source_block:
            continue
        try:
            entry = _normalize_aux_slot(slot, source_block[slot])
        except ConfigError as exc:
            _LOG.warning("engine_aux_slot_rejected slot=%s reason=%s", slot, exc)
            continue
        if entry is None:
            _LOG.warning("engine_aux_slot_unusable slot=%s", slot)
            continue
        merged[slot] = entry
    return merged


def engine_aux_active_slots(
    auxiliary: Mapping[str, Mapping[str, object]],
    *,
    compression_enabled: bool = ENGINE_COMPRESSION_ENABLED,
) -> tuple[str, ...]:
    """Emitted slots that can actually fire in a chat/thinking turn.

    ``compression`` only fires when the pinned document enables it
    (:data:`ENGINE_COMPRESSION_ENABLED` is false today), ``vision`` only when
    it is configured.  A slot that cannot fire must not put a credential into
    the child environment.
    """
    return tuple(
        slot
        for slot in ENGINE_AUX_SLOTS
        if slot in auxiliary and (slot != "compression" or compression_enabled)
    )


def engine_aux_key_env(
    auxiliary: Mapping[str, Mapping[str, object]] | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    root: Path | None = None,
    compression_enabled: bool = ENGINE_COMPRESSION_ENABLED,
    skip: Collection[str] = (),
) -> dict[str, str]:
    """Read the key files for the slots that will really be called this turn.

    Returns ``{NAME: value}`` for the child process env only.  A slot that is
    emitted but cannot fire (``compression`` while ``compression.enabled`` is
    false) contributes nothing, and a name already carried by the engine
    environment (``skip``) is not injected twice, so a secret is never copied
    into a second variable or handed to a slot that would never use it.  A
    missing or unreadable file simply leaves that slot unauthenticated (it
    degrades to "provider unavailable" instead of failing the turn); values are
    never logged, reported or written to disk.

    Residual risk: the engine process reads whatever key it is given as a
    plain environment variable, so the engine itself (and any code it imports)
    can see the keys of the providers it calls.  That is the feature's premise;
    this boundary can only decide *which* keys are handed over.
    """
    source = os.environ if environ is None else environ
    block = engine_auxiliary(source, root=root) if auxiliary is None else auxiliary
    values: dict[str, str] = {}
    for slot in engine_aux_active_slots(block, compression_enabled=compression_enabled):
        entry = block[slot]
        name = entry.get("key_env")
        if (
            not isinstance(name, str)
            or name not in ENGINE_AUX_KEY_NAMES
            or name in values
            or name in skip
        ):
            continue
        override = source.get(AUX_KEY_FILE_ENVS.get(name, ""))
        path = Path(override) if override else Path(AUX_KEY_FILES[name])
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            continue
        if text:
            # Remember it for log redaction (process-local, never written).
            _register_secret(text)
            values[name] = text
    return values


# --- engine pin: canonical route document + derived sections ---------------

#: Document keys produced from code/policy rather than from the route: they may
#: be recalibrated in place when the media mode or the auxiliary policy changes.
ENGINE_PIN_DERIVED_KEYS: tuple[str, ...] = ("plugins", "auxiliary")
#: The keys that make up the route identity, in canonical order.
ENGINE_PIN_CORE_KEYS: tuple[str, ...] = ("model", "compression")


def engine_pin_core(values: Mapping[str, object]) -> dict[str, object]:
    """The route identity a data root is pinned to -- the security-relevant part.

    Everything in here comes from the validated route document (model,
    provider, endpoint, context window); by construction it is byte-identical
    to the pre-media baseline text, so every engine pin and every
    ``route-group.json`` fingerprint written before this change still matches.
    """
    return {
        "model": {
            "default": values["model"],
            "provider": values["provider"],
            "base_url": values["base_url"],
            "context_length": values["context_length"],
        },
        "compression": {"enabled": ENGINE_COMPRESSION_ENABLED},
    }


def _aux_document(auxiliary: Mapping[str, Mapping[str, object]] | None) -> dict[str, object]:
    """The ``auxiliary`` block to emit: only slots whose endpoint may be called.

    Last line of defence in front of the pin text: whatever a caller passes,
    a slot whose ``base_url`` is not an allowlisted https provider endpoint (or
    whose ``key_env`` belongs to a different provider) is dropped with a warning
    instead of being written where the engine would route a key to it.
    """
    document: dict[str, object] = {}
    for slot, raw in sorted((auxiliary or {}).items()):
        entry: object = raw
        if not isinstance(entry, Mapping):
            continue
        if aux_endpoint_key_env(entry.get("base_url")) != entry.get("key_env"):
            _LOG.warning("engine_aux_slot_rejected slot=%s reason=endpoint", slot)
            continue
        document[slot] = dict(entry)
    return document


def engine_pin_document(
    values: Mapping[str, object],
    *,
    plugins: Sequence[str] = (),
    auxiliary: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """The whole pinned document: the route core plus code/policy-derived sections.

    ``plugins`` and ``auxiliary`` are *derived*, not operator input: they are
    computed from the bundled plug-in list and from the auxiliary policy, so a
    mode or policy change may rewrite them without weakening the pin (see
    :func:`engine_pin_state`).
    """
    document = engine_pin_core(values)
    if plugins:
        document["plugins"] = {"enabled": list(plugins)}
    if auxiliary:
        block = _aux_document(auxiliary)
        if block:
            document["auxiliary"] = block
    return document


def engine_pin_text(
    values: Mapping[str, object],
    *,
    plugins: Sequence[str] = (),
    auxiliary: Mapping[str, Mapping[str, object]] | None = None,
) -> str:
    """Exact ``<turn>/engine-home/config.yaml`` text.

    Single canonical definition shared by the launcher's pre-dispatch pin, the
    route switch (``switch_model.expected_engine``) and the child writer. Adding
    ``plugins``/``auxiliary`` changes the text only when supplied, so the
    ``off``/no-policy path remains byte-identical to the pre-media baseline.
    """
    return json.dumps(engine_pin_document(values, plugins=plugins, auxiliary=auxiliary))


def engine_pin_identity_text(values: Mapping[str, object]) -> str:
    """The pin text with every derived section removed (what fingerprints cover)."""
    return json.dumps(engine_pin_core(values))


def engine_pin_identity_key(values: Mapping[str, object]) -> str:
    """Order-insensitive comparison key for a route's identity."""
    return json.dumps(engine_pin_core(values), sort_keys=True)


def engine_pin_identity_of_text(text: str) -> str | None:
    """Comparison key of an existing pin file's core, or None when unreadable."""
    core = engine_pin_core_of_text(text)
    return None if core is None else json.dumps(core, sort_keys=True)


def engine_pin_identity_sha256(values: Mapping[str, object]) -> str:
    """sha256 of :func:`engine_pin_identity_text` -- the route-group fingerprint."""
    return sha256_text(engine_pin_identity_text(values))


def engine_pin_identity_digest_of_text(text: str) -> str | None:
    """The route-group fingerprint an existing pin file corresponds to."""
    core = engine_pin_core_of_text(text)
    if core is None:
        return None
    ordered: dict[str, object] = {
        key: core[key] for key in ENGINE_PIN_CORE_KEYS if key in core
    }
    return None if len(ordered) != len(ENGINE_PIN_CORE_KEYS) else sha256_text(json.dumps(ordered))


def engine_pin_core_of_text(text: str) -> dict[str, object] | None:
    """Parse a pin file and strip its derived sections, or None when unreadable."""
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    document = cast("dict[str, object]", parsed)
    return {
        key: value
        for key, value in document.items()
        if key not in ENGINE_PIN_DERIVED_KEYS
    }


def _plugin_block_ok(block: object) -> bool:
    """Is this ``plugins`` value one of the two shapes we ever write?"""
    if block is None:
        return True
    if not isinstance(block, dict) or set(block) != {"enabled"}:
        return False
    enabled = block.get("enabled")
    return isinstance(enabled, list) and list(enabled) == list(MEDIA_PLUGINS)


def _aux_block_shape_ok(block: object) -> bool:
    """Structural check *and* endpoint allowlist for a pinned auxiliary block.

    Content is normally rewritten from policy before an engine child reads it,
    but a slot that names an untrusted endpoint (or pairs an allowlisted host
    with another provider's key name) is refused as ``tamper`` rather than
    silently repaired: whatever writes such a slot is not this build, and the
    file is not overwritten while it carries a routing decision we never make.
    """
    if block is None:
        # Absent is valid: the route predates the policy (or the policy shrank).
        return True
    if not isinstance(block, dict):
        return False
    mapping = cast("dict[object, object]", block)
    for slot, raw in mapping.items():
        if not isinstance(slot, str) or slot not in ENGINE_AUX_KNOWN_SLOTS:
            return False
        if not isinstance(raw, dict) or not raw:
            return False
        entry = cast("dict[str, object]", raw)
        if set(entry) - set(ENGINE_AUX_FIELDS):
            return False
        if entry.get("api_key") not in (None, ""):
            return False
        for field in _AUX_TEXT_FIELDS:
            if field in entry and _aux_text(entry[field], limit=512) is None:
                return False
        if "model" not in entry:
            return False
        if "key_env" in entry and _aux_key_name(entry["key_env"]) is None:
            return False
        if aux_endpoint_key_env(entry.get("base_url")) != entry.get("key_env"):
            return False
        timeout = entry.get("timeout")
        if timeout is not None and (
            not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
        ):
            return False
    return True


def engine_pin_state(
    values: Mapping[str, object],
    text: str,
    *,
    plugins: Sequence[str] = (),
    auxiliary: Mapping[str, Mapping[str, object]] | None = None,
) -> tuple[str, str]:
    """Classify an existing pin file: ``ok``, ``calibrate`` (derived only) or ``tamper``.

    The anti-tamper rule is unchanged where it matters: the *core* (model,
    provider, endpoint, context window) must equal what the validated route
    says, and a ``plugins`` block must be exactly the bundled list -- a foreign
    plug-in path is code execution and is refused, never "repaired".  What may
    be rewritten in place is only the derived layer (media mode on/off, the
    auxiliary block from policy), because that layer is recomputed from code and
    policy and is overwritten before any child can act on it.
    """
    expected = engine_pin_document(values, plugins=plugins, auxiliary=auxiliary)
    parsed: object
    try:
        parsed = json.loads(text)
    except ValueError:
        return "tamper", "unparseable"
    if not isinstance(parsed, dict):
        return "tamper", "unparseable"
    document = cast("dict[str, object]", parsed)
    core = {
        key: value for key, value in document.items() if key not in ENGINE_PIN_DERIVED_KEYS
    }
    if core != engine_pin_core(values):
        return "tamper", "route"
    if not _plugin_block_ok(document.get("plugins")):
        return "tamper", "plugins"
    if not _aux_block_shape_ok(document.get("auxiliary")):
        return "tamper", "auxiliary"
    if document == expected:
        return "ok", ""
    return "calibrate", "derived"


# --- guarded pin write: one lock, one re-checked replace -------------------
ENGINE_PIN_RELATIVE = "engine-home/config.yaml"
INNER_ENGINE_PIN_RELATIVE = "engine-home/inner-config.yaml"
INNER_ENGINE_HOME_RELATIVE = "engine-home/inner-home"
#: Exclusive lock spanning one read -> decide -> replace of the pin file.
ENGINE_PIN_LOCK = ".engine-pin.lock"


def validate_engine_pin_relative(name: str) -> str:
    if name not in {ENGINE_PIN_RELATIVE, INNER_ENGINE_PIN_RELATIVE}:
        raise ConfigError("引擎配置 pin 路径无效")
    return name


def engine_pin_target(root: Path, relative: str = ENGINE_PIN_RELATIVE) -> Path:
    return root / validate_engine_pin_relative(relative)


def engine_pin_lstat(root: Path, relative: str = ENGINE_PIN_RELATIVE) -> os.stat_result | None:
    """``lstat`` of the pin target (never follows a symlink), None when absent."""
    try:
        return os.lstat(engine_pin_target(root, relative))
    except OSError:
        return None


@contextlib.contextmanager
def engine_pin_lock(root: Path, relative: str = ENGINE_PIN_RELATIVE) -> Generator[None]:
    relative = validate_engine_pin_relative(relative)
    """Serialize every read -> decide -> replace of one root's pin file.

    Two turns (or a turn and the launcher's pre-dispatch calibration) may
    calibrate the same root at once; without this each can validate one text
    and then replace another writer's fresher file.  The lock file lives in the
    0700 data root, is mode 0600, and its content is never read.
    """
    relative = validate_engine_pin_relative(relative)
    try:
        fd = os.open(
            root / (ENGINE_PIN_LOCK if relative == ENGINE_PIN_RELATIVE else ".inner-engine-pin.lock"),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
    except OSError:
        raise ConfigError("引擎配置锁不可用") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError:
            raise ConfigError("引擎配置锁不可用") from None
        yield
    finally:
        os.close(fd)


def engine_pin_replace(
    root: Path, text: str, *, seen: os.stat_result, relative: str = ENGINE_PIN_RELATIVE
) -> bool:
    relative = validate_engine_pin_relative(relative)
    """Atomically write ``text`` over the pin file, or refuse a swapped target.

    ``seen`` is the ``lstat`` the caller validated while holding
    :func:`engine_pin_lock`.  A different device/inode -- or a target that is
    no longer a regular file -- means something outside the lock swapped the
    file between the check and the replace; that write is refused (``False``)
    instead of landing on a file whose content was never checked.
    """
    target = engine_pin_target(root, relative)
    try:
        fd, temporary = tempfile.mkstemp(prefix=".engine-repin-", dir=target.parent)
    except OSError:
        return False
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        current = engine_pin_lstat(root, relative)
        if current is None or not stat.S_ISREG(current.st_mode):
            return False
        if (current.st_dev, current.st_ino) != (seen.st_dev, seen.st_ino):
            return False
        os.replace(temporary, target)
        directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return True
    finally:
        Path(temporary).unlink(missing_ok=True)


def default_config_path() -> Path:
    return Path.home() / ".jarvis" / "config.json"


def _protected_roots() -> tuple[Path, ...]:
    roots = [Path("/Volumes/扩展硬盘/hermes"), Path.home() / ".hermes"]
    for name in ("HERMES_HOME", "HERMES_ROOT", "HERMES_DIR", "HERMES_REPO_ROOT"):
        value = os.environ.get(name)
        if value:
            roots.append(Path(value).absolute().resolve())
    return tuple(roots)


def _safe_path(path: Path) -> Path:
    path = path.absolute()
    if ".." in path.parts:
        raise ConfigSecurityError("路径不能包含目录遍历")
    # 2026-11-16 自查：祖先链放行**系统别名**（macOS /var /tmp /etc）；
    # 目标本身是符号链接仍然拒绝——配置本体绝不允许是软链。
    from path_guard import is_system_alias
    if path.is_symlink():
        raise ConfigSecurityError("配置路径不能包含符号链接")
    for part in path.parents:
        if part.is_symlink() and not is_system_alias(part):
            raise ConfigSecurityError("配置路径不能包含符号链接")
    if any(
        path == root or path in root.parents or root in path.parents for root in _protected_roots()
    ):
        raise ConfigSecurityError("配置路径不能指向宿主 Hermes")
    return path


def _check_owner_mode(path: Path, *, directory: bool) -> os.stat_result:
    try:
        info = path.stat()
    except OSError as exc:
        raise ConfigSecurityError("配置路径不可读") from exc
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(info.st_mode) or info.st_uid != os.getuid():
        raise ConfigSecurityError("配置路径必须是当前用户拥有的专用路径")
    mode = stat.S_IMODE(info.st_mode)
    if directory and mode != 0o700:
        raise ConfigSecurityError("配置目录必须为 0700")
    if not directory and (mode != 0o600 or info.st_nlink != 1):
        raise ConfigSecurityError("配置文件必须为无硬链接的 0600 文件")
    return info


def _validate_parent(path: Path, *, create: bool) -> None:
    parent = path.parent
    if create:
        missing: list[Path] = []
        current = parent
        while not current.exists():
            missing.append(current)
            current = current.parent
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
    _check_owner_mode(parent, directory=True)


def validate_config(
    values: Mapping[str, object], *, test_port: int | None = None
) -> dict[str, object]:
    if set(values) != set(CONFIG_FIELDS):
        raise ConfigError("配置必须只包含六个非 secret 模型字段")
    result = dict(values)
    for name in ("model", "provider", "base_url", "api_mode"):
        value = result[name]
        if not isinstance(value, str) or not value or len(value) > 4096:
            raise ConfigError("配置文本字段无效")
    if result["provider"] not in {"custom", "openai", "openrouter"}:
        raise ConfigError("provider 不在允许范围")
    if result["api_mode"] not in {"chat_completions", "responses"}:
        raise ConfigError("api_mode 不在允许范围")
    context_length = result["context_length"]
    if type(context_length) is not int or not 65536 <= context_length <= 2_000_000:
        raise ConfigError("context_length 必须是明确的有界整数")
    if result["reasoning_effort"] not in {
        None,
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
    }:
        raise ConfigError("reasoning_effort 不在允许范围")
    endpoint = urlsplit(cast(str, result["base_url"]))
    if (
        endpoint.username
        or endpoint.password
        or endpoint.query
        or endpoint.fragment
        or not endpoint.hostname
    ):
        raise ConfigError("base_url 不得含凭据、查询或片段")
    if test_port is None:
        if endpoint.scheme != "https" or (endpoint.port or 443) != 443:
            raise ConfigError("普通模式只允许 HTTPS 443 endpoint")
    elif (
        endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1" or endpoint.port != test_port
    ):
        raise ConfigError("loopback endpoint 仅允许显式 test mode")
    return result


def _validate_key_file(value: object) -> Path:
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        raise ConfigError("备用路由 key_file 必须是路径文本")
    path = Path(value)
    if not path.is_absolute():
        raise ConfigSecurityError("备用路由 key_file 必须是绝对路径")
    # Same path policy read_key applies later (traversal, symlink, host Hermes).
    return _safe_path(path)


def validate_document(
    values: Mapping[str, object], *, test_port: int | None = None
) -> tuple[dict[str, object], tuple[FallbackRoute, ...]]:
    """Validate a whole config document: primary route plus optional fallbacks.

    Without ``fallbacks`` this is exactly ``validate_config``. Every backup
    route goes through the very same ``validate_config`` as the primary one;
    duplicates (of the primary or of each other) are rejected so one route
    identity never appears twice in a group.
    """
    if FALLBACKS_FIELD not in values:
        return validate_config(values, test_port=test_port), ()
    if set(values) != set(CONFIG_FIELDS | {FALLBACKS_FIELD}):
        raise ConfigError("配置只能包含六个模型字段与可选 fallbacks")
    primary = validate_config(
        {name: values[name] for name in CONFIG_FIELDS}, test_port=test_port
    )
    raw: object = values[FALLBACKS_FIELD]
    if not isinstance(raw, list):
        raise ConfigError("fallbacks 必须是列表")
    items = cast(list[object], raw)
    if not 1 <= len(items) <= MAX_FALLBACKS:
        raise ConfigError("fallbacks 须为 1 至 4 条备用路由；不用备用路由时请省略该字段")
    seen = {sha256_config(primary)}
    fallbacks: list[FallbackRoute] = []
    for item in items:
        if not isinstance(item, dict):
            raise ConfigError("备用路由必须是 JSON object")
        entry = cast(dict[str, object], item)
        if set(entry) != set(FALLBACK_FIELDS):
            raise ConfigError("备用路由必须只包含六个模型字段与 key_file")
        route = validate_config({name: entry[name] for name in CONFIG_FIELDS}, test_port=test_port)
        digest = sha256_config(route)
        if digest in seen:
            raise ConfigError("备用路由不得与主路由或其他备用路由重复")
        seen.add(digest)
        fallbacks.append(
            FallbackRoute(MappingProxyType(route), _validate_key_file(entry["key_file"]), digest)
        )
    return primary, tuple(fallbacks)


def _lenient_fallbacks(
    raw: object, primary: Mapping[str, object], *, test_port: int | None
) -> tuple[tuple[FallbackRoute, ...], int]:
    """Runtime-only view: keep every valid backup route, drop the broken ones.

    One mistyped backup route must not take voice/web/the daemon down with it
    (the primary route alone is enough to serve Sir). Dropped entries are
    logged by position and error class only -- never by value. ``jarvis config
    check`` / ``check`` / ``write_config`` keep the strict whole-document
    validation, so the operator still sees every error.
    """
    if not isinstance(raw, list):
        _LOG.warning("config_fallbacks_ignored reason=not_a_list")
        return (), 1
    items = cast(list[object], raw)
    if not 1 <= len(items) <= MAX_FALLBACKS:
        _LOG.warning("config_fallbacks_ignored reason=count")
        return (), max(1, len(items))
    seen = {sha256_config(primary)}
    fallbacks: list[FallbackRoute] = []
    for index, item in enumerate(items, start=1):
        try:
            if not isinstance(item, dict):
                raise ConfigError("备用路由必须是 JSON object")
            entry = cast(dict[str, object], item)
            if set(entry) != set(FALLBACK_FIELDS):
                raise ConfigError("备用路由必须只包含六个模型字段与 key_file")
            route = validate_config(
                {name: entry[name] for name in CONFIG_FIELDS}, test_port=test_port
            )
            digest = sha256_config(route)
            if digest in seen:
                raise ConfigError("备用路由不得与主路由或其他备用路由重复")
            key_file = _validate_key_file(entry["key_file"])
        except ConfigError as exc:
            _LOG.warning(
                "config_fallback_ignored index=%d error_type=%s", index, type(exc).__name__
            )
            continue
        seen.add(digest)
        fallbacks.append(FallbackRoute(MappingProxyType(route), key_file, digest))
    return tuple(fallbacks), len(items) - len(fallbacks)


def _document(
    primary: Mapping[str, object], fallbacks: Sequence[FallbackRoute]
) -> dict[str, object]:
    document = dict(primary)
    if fallbacks:
        document[FALLBACKS_FIELD] = [
            {**dict(item.values), "key_file": str(item.key_file)} for item in fallbacks
        ]
    return document


def document_values(snapshot: ConfigSnapshot) -> dict[str, object]:
    """The full canonical document (primary + fallbacks) of a snapshot."""
    return _document(snapshot.values, snapshot.fallbacks)


def read_config(
    path: Path | None = None, *, test_port: int | None = None, strict_fallbacks: bool = True
) -> ConfigSnapshot:
    """Read and validate the product config.

    ``strict_fallbacks=False`` is the runtime view used by voice/web/daemon:
    only the primary route (and the document shape) must validate; a broken
    backup route is logged and treated as not configured. Such a snapshot is
    read-only -- its ``document_sha256`` covers the surviving routes only and
    must never be used as ``expected_sha256`` for a write.
    """
    target = _safe_path(path or default_config_path())
    _validate_parent(target, create=False)
    info = _check_owner_mode(target, directory=False)
    if info.st_size > MAX_CONFIG_BYTES:
        raise ConfigError("配置超过大小限制")
    try:
        value: object = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError("配置不是可读 JSON") from exc
    if not isinstance(value, dict):
        raise ConfigError("配置必须是 JSON object")
    document = cast(Mapping[str, object], value)
    dropped = 0
    if strict_fallbacks or FALLBACKS_FIELD not in document:
        primary, fallbacks = validate_document(document, test_port=test_port)
    else:
        if set(document) != set(CONFIG_FIELDS | {FALLBACKS_FIELD}):
            raise ConfigError("配置只能包含六个模型字段与可选 fallbacks")
        primary = validate_config(
            {name: document[name] for name in CONFIG_FIELDS}, test_port=test_port
        )
        fallbacks, dropped = _lenient_fallbacks(
            document[FALLBACKS_FIELD], primary, test_port=test_port
        )
    return ConfigSnapshot(
        target,
        MappingProxyType(primary),
        sha256_config(primary),
        fallbacks,
        sha256_config(_document(primary, fallbacks)),
        dropped,
    )


def read_thought_config(
    path: Path, *, test_port: int | None = None
) -> tuple[dict[str, object], Path]:
    """Read a private, single-route thought config and its dedicated key path."""
    if not path.is_absolute():
        raise ConfigSecurityError("思考配置须为绝对路径")
    target = _safe_path(path)
    _validate_parent(target, create=False)
    info = _check_owner_mode(target, directory=False)
    if info.st_size > MAX_CONFIG_BYTES:
        raise ConfigError("思考配置超过大小限制")
    try:
        value: object = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError("思考配置不是可读 JSON") from exc
    if not isinstance(value, dict) or set(value) != CONFIG_FIELDS | {"key_file"}:
        raise ConfigError("思考配置须恰含六个路由字段与 key_file，禁止 fallbacks")
    document = cast(Mapping[str, object], value)
    route = validate_config(
        {name: document[name] for name in CONFIG_FIELDS}, test_port=test_port
    )
    key_file = _validate_key_file(document["key_file"])
    _validate_parent(key_file, create=False)
    return route, key_file


def _lock_path(target: Path) -> Path:
    return target.with_name("." + target.name + ".lock")


def write_config(
    path: Path | None,
    values: Mapping[str, object],
    *,
    expected_sha256: str | None = None,
    test_port: int | None = None,
) -> ConfigSnapshot:
    target = _safe_path(path or default_config_path())
    primary, fallbacks = validate_document(values, test_port=test_port)
    values = _document(primary, fallbacks)
    _validate_parent(target, create=True)
    lock = _lock_path(target)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        current: ConfigSnapshot | None = None
        if target.exists():
            current = read_config(target, test_port=test_port)
            # Whole-document hash: a six-field write can never silently drop
            # configured fallbacks (equal to .sha256 when there are none).
            if expected_sha256 is None or expected_sha256 != current.document_sha256:
                raise ConfigConflictError("配置已存在或已改变，必须提供匹配的 expected_sha256")
        elif expected_sha256 is not None:
            raise ConfigConflictError("配置尚不存在，expected_sha256 不匹配")
        payload = _canonical(values)
        temporary_fd, temporary_name = tempfile.mkstemp(prefix=".config-", dir=target.parent)
        try:
            os.fchmod(temporary_fd, 0o600)
            with os.fdopen(temporary_fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, target)
            directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            Path(temporary_name).unlink(missing_ok=True)
    finally:
        os.close(fd)
    return read_config(target, test_port=test_port)


def _read_key_fd(fd: int) -> str:
    if fd < 0:
        raise CredentialError("凭据 FD 无效")
    try:
        info = os.fstat(fd)
    except OSError as exc:
        raise CredentialError("凭据 FD 不可读") from exc
    if not stat.S_ISFIFO(info.st_mode) and not (
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.getuid()
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_nlink == 1
    ):
        raise CredentialError("凭据 FD 必须是匿名管道或当前用户拥有的 0600 文件")
    data = bytearray()
    while True:
        if not select.select([fd], [], [], 5)[0]:
            raise CredentialError("凭据 FD 读取超时")
        block = os.read(fd, MAX_KEY_BYTES + 1 - len(data))
        if not block:
            break
        data.extend(block)
        if len(data) > MAX_KEY_BYTES:
            raise CredentialError("凭据超过大小限制")
    try:
        value = data.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise CredentialError("凭据必须是 UTF-8 文本") from exc
    if not 8 <= len(value) <= MAX_KEY_BYTES or any(c.isspace() or ord(c) < 32 for c in value):
        raise CredentialError("凭据必须是单行非空文本")
    return value


def read_key(*, key_file: Path | None = None, key_fd: int | None = None) -> str:
    """Read one provider key from its dedicated 0600 file or anonymous pipe.

    The value never enters logs, exceptions or the config document; it is
    registered with ``subprocess_env`` so later tool output that happens to
    contain it is redacted instead of persisted into an audit trail.
    """
    if (key_file is None) == (key_fd is None):
        raise CredentialError("必须选择专用 key-file 或 key-fd")
    if key_file is not None:
        try:
            target = _safe_path(key_file)
        except ConfigSecurityError as exc:
            raise CredentialError("凭据路径必须是无符号链接的专用文件") from exc
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise CredentialError("凭据文件不可读") from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise CredentialError("凭据文件必须是当前用户拥有的 0600 普通文件")
            return _register_secret(_read_key_fd(fd))
        finally:
            os.close(fd)
    return _register_secret(_read_key_fd(cast(int, key_fd)))


def _register_secret(value: str) -> str:
    """Remember the value for redaction (process-local, never logged or stored)."""
    import subprocess_env

    subprocess_env.register_secret(value)
    return value


def bind_route(
    values: Mapping[str, object], data_root: Path, *, test_port: int | None = None
) -> RouteBinding:
    validated = validate_config(values, test_port=test_port)
    root = _safe_path(data_root)
    _check_owner_mode(root, directory=True)
    config_digest = sha256_config(validated)
    data_digest = sha256_text(str(root))
    binding_digest = sha256_text(
        json.dumps(
            {
                "version": BINDING_VERSION,
                "config_sha256": config_digest,
                "data_root_sha256": data_digest,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return RouteBinding(
        MappingProxyType(validated),
        root,
        config_digest,
        data_digest,
        binding_digest,
    )


def snapshot_route_digests(snapshot: ConfigSnapshot) -> tuple[str, ...]:
    """Ordered route identities of a snapshot: primary first, then fallbacks."""
    return (snapshot.sha256, *(item.sha256 for item in snapshot.fallbacks))


def route_group_sha256(route_digests: Sequence[str]) -> str:
    """Identity of an ORDERED route group (order is failover priority)."""
    return sha256_text(
        json.dumps(
            {"version": ROUTE_GROUP_VERSION, "routes": list(route_digests)},
            sort_keys=True,
            separators=(",", ":"),
        )
    )


class RouteGroupRecord(NamedTuple):
    """Parsed ``route-group.json``: ordered route hashes and their engine pins."""

    group_sha256: str
    routes: tuple[str, ...]
    # sha256 of the exact engine-home/config.yaml text of each route, same order.
    engine_pins: tuple[str, ...]


def _is_digest(item: object) -> bool:
    return isinstance(item, str) and len(item) == 64 and not item.strip("0123456789abcdef")


def route_group_pin_bytes(route_digests: Sequence[str], engine_pin_digests: Sequence[str]) -> bytes:
    """Canonical ``route-group.json`` payload; contains hashes only.

    ``engine_pin_digests[i]`` is the sha256 of the engine pin text route ``i``
    writes (``chat_launcher.engine_pin_text``); it lets any later reader tell
    an approved-route pin from a foreign one without the route values.
    """
    if (
        not route_digests
        or len(engine_pin_digests) != len(route_digests)
        or not all(_is_digest(item) for item in (*route_digests, *engine_pin_digests))
    ):
        raise ConfigError("路由组必须由路由哈希组成")
    return json.dumps(
        {
            "version": ROUTE_GROUP_VERSION,
            "group_sha256": route_group_sha256(route_digests),
            "routes": list(route_digests),
            "engine_pins": list(engine_pin_digests),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def read_route_group(data_root: Path) -> RouteGroupRecord | None:
    """The route group approved for a data root, or None when none is pinned.

    The pin is what makes automatic failover safe against a swapped config: a
    daemon may only move a data root between routes of the group pinned here.
    A malformed, oversize, symlinked or non-private pin (including a record of
    another version) is an error -- callers treat it as "not approved" --
    never silently ignored.
    """
    target = _safe_path(data_root / ROUTE_GROUP_PIN)
    if not target.exists():
        return None
    info = _check_owner_mode(target, directory=False)
    if info.st_size > MAX_ROUTE_GROUP_PIN_BYTES:
        raise ConfigError("路由组记录超过大小限制")
    try:
        value: object = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError("路由组记录不可读") from exc
    if not isinstance(value, dict):
        raise ConfigError("路由组记录无效")
    record = cast(dict[str, object], value)
    routes, pins = record.get("routes"), record.get("engine_pins")
    if (
        set(record) != {"version", "group_sha256", "routes", "engine_pins"}
        or record.get("version") != ROUTE_GROUP_VERSION
        or not isinstance(routes, list)
        or not isinstance(pins, list)
    ):
        raise ConfigError("路由组记录无效")
    digests, engine_pins = cast(list[object], routes), cast(list[object], pins)
    if not all(isinstance(item, str) for item in (*digests, *engine_pins)):
        raise ConfigError("路由组记录无效")
    canonical = route_group_pin_bytes(cast(list[str], digests), cast(list[str], engine_pins))
    if json.loads(canonical) != record:
        raise ConfigError("路由组记录哈希不一致")
    return RouteGroupRecord(
        cast(str, record["group_sha256"]),
        tuple(cast(list[str], digests)),
        tuple(cast(list[str], engine_pins)),
    )


def read_route_group_pin(data_root: Path) -> str | None:
    """The route-group hash pinned to a data root (see ``read_route_group``)."""
    record = read_route_group(data_root)
    return None if record is None else record.group_sha256


def create_route_group_pin(
    data_root: Path, route_digests: Sequence[str], engine_pin_digests: Sequence[str]
) -> bool:
    """Create the pin only if absent (first writer wins, like the engine pin).

    Returns True when this call created it. Never overwrites an existing pin:
    replacing an approved group is switch_model's explicit migration job.
    """
    root = _safe_path(data_root)
    _check_owner_mode(root, directory=True)
    payload = route_group_pin_bytes(route_digests, engine_pin_digests)
    target = root / ROUTE_GROUP_PIN
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        return False
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    return True


def check(path: Path | None = None, *, test_port: int | None = None) -> dict[str, object]:
    try:
        target = _safe_path(path or default_config_path())
        if not target.exists():
            return {"ok": False, "error": "missing"}
        snapshot = read_config(target, test_port=test_port)
    except FileNotFoundError:
        return {"ok": False, "error": "missing"}
    except ConfigError as exc:
        return {"ok": False, "error": type(exc).__name__}
    result: dict[str, object] = {"ok": True, "path": str(snapshot.path), "sha256": snapshot.sha256}
    if snapshot.fallbacks:
        # Only present when fallbacks exist, so the original output is unchanged.
        result["document_sha256"] = snapshot.document_sha256
        result["fallbacks"] = len(snapshot.fallbacks)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    check_parser = subparsers.add_parser(
        "check", help="read and validate config without side effects"
    )
    check_parser.add_argument("--config", type=Path)
    args = parser.parse_args(argv)
    if args.command == "check":
        result = check(args.config)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result.get("ok") else 1
    return 2


def self_evaluate() -> dict[str, object]:
    """Describe source capabilities and gaps without accessing private state."""
    from datetime import datetime

    return {
        "module": "product_config",
        "domain": "non-secret product model routing configuration and explicit credential channel "
        "boundary",
        "current_version": "strict six-field route schema with optional validated fallbacks "
        "(same per-route validation, data-root route-group pin), SHA-256 optimistic writes "
        "with flock/fsync, private key-file or file-descriptor input and route binding "
        "hashes",
        "known_limitations": [
            "Filesystem ownership and mode checks are a local single-user boundary, "
            "not an OS sandbox; path validation is not descriptor-relative for "
            "every ancestor.",
            "Configuration validation checks endpoint syntax and HTTPS policy, not "
            "DNS destination, provider availability or model compatibility.",
            "Credential FD reads use a five-second wait per block rather than a "
            "single whole-read deadline, and credentials remain Python text in "
            "caller memory.",
        ],
        "improvement_directions": [
            "Adopt descriptor-relative path traversal to narrow time-of-check "
            "versus time-of-use replacement races.",
            "Add explicit route compatibility diagnostics and bounded "
            "whole-read credential deadlines without persisting or logging "
            "secrets.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


if __name__ == "__main__":
    raise SystemExit(main())
