#!/usr/bin/env python3
"""Render the engine-home config fragment for delegation + auxiliary models.

Inputs
------
* ``deploy/engine-config.template.yaml`` — secret-free mapping (provider
  endpoints, models, budgets, auxiliary slots). Checked into git.
* optionally an existing ``config.yaml`` (``--base``). The template is merged
  *over* it, so keys the template does not mention (the main chat model,
  ``compression.enabled``, ...) survive untouched — the single-turn chat path
  keeps behaving exactly as before.
* the runtime key files (``/etc/jarvis/*.key``). Their **values are never
  read into the rendered file, logs, or stdout**: the renderer only stats them
  (exists / mode / readable / non-empty) so we fail loudly instead of writing a
  config whose ``key_env`` can never resolve. Values are injected into the child
  process environment at runtime by ``packaging/product_config.py``.

Dry run is the default; nothing is written. ``--apply --out PATH`` writes the
merged document atomically with mode 0600.
"""

from __future__ import annotations

# Direct script execution must also find the shared product layout.
import sys as _site_sys
from pathlib import Path as _SitePath

_site_repo = next(
    p for p in _SitePath(__file__).resolve().parents if (p / "packaging/site_paths.py").is_file()
)
_site_sys.path.insert(0, str(_site_repo / "packaging"))
import argparse  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import stat  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

from site_paths import site_path as _site_path  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TEMPLATE = REPO_ROOT / "deploy" / "engine-config.template.yaml"
ENGINE_PLUGINS_DIR = REPO_ROOT / "packaging" / "engine_plugins"
PLUGIN_KINDS = ("image_gen", "video_gen", "web", "guard")

# key_env name -> (override env var, default key file)
KEY_FILES: dict[str, tuple[str, str]] = {
    "JARVIS_DEEPSEEK_KEY": (
        "JARVIS_KEYFILE_DEEPSEEK",
        _site_path("/etc/jarvis/deepseek-official.key"),
    ),
    "JARVIS_DASHSCOPE_KEY": ("JARVIS_KEYFILE_DASHSCOPE", _site_path("/etc/jarvis/dashscope.key")),
    "JARVIS_77API_KEY": ("JARVIS_KEYFILE_77API", _site_path("/etc/jarvis/api.key")),
    "JARVIS_GPTCOMING_KEY": (
        "JARVIS_KEYFILE_GPTCOMING",
        _site_path("/etc/jarvis/gptcoming-ds.key"),
    ),
    "JARVIS_77API_GPT_KEY": ("JARVIS_KEYFILE_77API_GPT", _site_path("/etc/jarvis/77api-gpt.key")),
    "JARVIS_77API_CLAUDE_KEY": (
        "JARVIS_KEYFILE_77API_CLAUDE",
        _site_path("/etc/jarvis/77api-claude.key"),
    ),
    "JARVIS_77API_CLAUDE_095_KEY": (
        "JARVIS_KEYFILE_77API_CLAUDE_095",
        _site_path("/etc/jarvis/77api-claude-095.key"),
    ),
}

#: Claude 分组的两个 key 是**可选**的：没有 key 时把对应 provider 从渲染结果里
#: 去掉即可，不能让整份 config 的 ``--apply`` 失败（deepseek/77api/dashscope 才是
#: 聊天主链路必需的）。红队 rc2 low：以前缺 Claude key 时整份 refused。
OPTIONAL_KEY_ENVS: tuple[str, ...] = (
    "JARVIS_77API_CLAUDE_KEY",
    "JARVIS_77API_CLAUDE_095_KEY",
    # GPT 线只服务红队评审通道：没有 key 就剪掉 provider（评审通道随即 fail closed 报
    # lane_provider_unmapped），不能因此让整份 config 渲染失败。
    "JARVIS_77API_GPT_KEY",
)

SECRET_FIELD_NAMES = {"api_key", "apikey", "token", "secret", "password", "access_key"}
SECRET_VALUE_RE = re.compile(r"(sk-[A-Za-z0-9_\-]{8,}|[A-Za-z0-9_\-]{32,})")


class TemplateError(ValueError):
    """Template contains something we refuse to render."""


class NotReady(RuntimeError):
    """Key material is not usable; refusing to write a config that cannot auth."""


def _load_yaml(text: str) -> Any:
    try:
        import yaml  # type: ignore
    except Exception:  # pragma: no cover - engine venv always ships PyYAML
        return json.loads(text)
    return yaml.safe_load(text)


def load_template(path: Path) -> dict[str, Any]:
    doc = _load_yaml(path.read_text(encoding="utf-8"))
    if not isinstance(doc, dict):
        raise TemplateError(f"{path}: template must be a mapping")
    return doc


def _walk(node: Any, trail: tuple[str, ...] = ()):
    if isinstance(node, dict):
        for key, value in node.items():
            yield trail + (str(key),), value
            yield from _walk(value, trail + (str(key),))
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            yield from _walk(value, trail + (str(idx),))


def audit_template(doc: dict[str, Any]) -> dict[str, Any]:
    """Reject inline credentials, collect the key_env names the template needs."""
    problems: list[str] = []
    key_envs: list[str] = []
    for trail, value in _walk(doc):
        name = trail[-1].lower()
        if name in SECRET_FIELD_NAMES and isinstance(value, str) and value.strip():
            problems.append(f"{'.'.join(trail)}: inline credential is forbidden; use key_env")
        if name == "key_env" and isinstance(value, str):
            key_envs.append(value)
        if isinstance(value, str) and SECRET_VALUE_RE.fullmatch(value.strip()):
            problems.append(f"{'.'.join(trail)}: value looks like a credential")
    if problems:
        raise TemplateError("; ".join(problems))
    return {"key_env": sorted(set(key_envs))}


def key_file_status(name: str) -> dict[str, Any]:
    if name not in KEY_FILES:
        return {"key_env": name, "status": "unknown-key-env", "file": None}
    env_var, default = KEY_FILES[name]
    path = Path(os.environ.get(env_var) or default)
    info: dict[str, Any] = {"key_env": name, "file": str(path)}
    try:
        st = path.stat()
    except FileNotFoundError:
        info["status"] = "missing"
        return info
    except PermissionError:
        info["status"] = "denied"
        return info
    mode = stat.S_IMODE(st.st_mode)
    info["mode"] = oct(mode)
    if mode & 0o077:
        info["status"] = "insecure-mode"
    elif not os.access(path, os.R_OK):
        info["status"] = "denied"
    elif st.st_size == 0:
        info["status"] = "empty"
    else:
        info["status"] = "ready"
    return info


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _pruned_key_envs(statuses: list[dict[str, Any]]) -> set[str]:
    """真正可以剪枝的可选 key：**只有**「文件不存在」这一种状态。

    红队 rc3 low：以前 ``status != "ready"`` 一律静默剪掉，权限/属主异常
    （篡改迹象）和空文件都被当成「没配」，删掉 provider 还报 ``ok=True``。
    现在只有 ``missing`` 剪枝；其它异常状态让 ``ok=False``、``--apply`` 拒绝写。
    """
    return {
        str(item.get("key_env") or "")
        for item in statuses
        if str(item.get("key_env") or "") in OPTIONAL_KEY_ENVS
        and str(item.get("status") or "") == "missing"
    }


def _drop_references(node: Any, names: set[str], *, path: str = "") -> tuple[Any, list[str]]:
    """递归删掉对被剪 provider 的引用（整份 doc 扫，不只 delegation）。

    模板里可能的引用点：``delegation.fallback_providers``、``auxiliary`` 槽、
    ``model.provider`` 默认值。留着就是悬空引用，``--apply`` 之后引擎起不来。
    """
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        removed: list[str] = []
        for key, value in node.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(value, str) and value in names:
                removed.append(where)
                continue
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                kept = [item for item in value if item not in names]
                if len(kept) != len(value):
                    removed.append(where)
                out[key] = kept
                continue
            out[key], dropped = _drop_references(value, names, path=where)
            removed.extend(dropped)
        return out, removed
    if isinstance(node, list):
        out_items: list[Any] = []
        removed = []
        for index, item in enumerate(node):
            where = f"{path}[{index}]"
            if isinstance(item, str) and item in names:
                removed.append(where)
                continue
            if isinstance(item, dict) and str(item.get("provider") or "") in names:
                removed.append(where)
                continue
            cleaned, dropped = _drop_references(item, names, path=where)
            out_items.append(cleaned)
            removed.extend(dropped)
        return out_items, removed
    return node, []


def _prune_missing_optional_providers(
    doc: dict[str, Any], statuses: list[dict[str, Any]], missing: set[str] | None = None
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Drop providers whose (optional) key file is missing, so ``--apply`` can succeed.

    Claude 分组的两个 key 不是聊天主链路的必需品：**文件不存在**就整块去掉（连同
    整份 doc 里对它的引用），而不是让整份 config 写不出去。权限/属主/空文件异常
    不剪枝（那是篡改迹象，交给 ``ok=False``）。必需 key 缺失仍由 :func:`render`
    的 ``ok=False`` 拦住。

    返回 ``(doc, disabled_providers, pruned_references)``。
    """
    if missing is None:
        missing = _pruned_key_envs(statuses)
    if not missing:
        return doc, [], []
    pruned = dict(doc)
    providers = pruned.get("providers")
    disabled: list[str] = []
    if isinstance(providers, dict):
        kept = {}
        for name, entry in providers.items():
            key_env = str((entry or {}).get("key_env") or "") if isinstance(entry, dict) else ""
            if key_env in missing:
                disabled.append(str(name))
                continue
            kept[name] = entry
        pruned["providers"] = kept
    if not disabled:
        return doc, [], []
    # 引用清理放在 providers 之外的所有块上：delegation/auxiliary/model 都可能是引用点。
    cleaned: dict[str, Any] = {}
    references: list[str] = []
    for key, value in pruned.items():
        if key == "providers":
            cleaned[key] = value
            continue
        cleaned[key], dropped = _drop_references(value, set(disabled), path=str(key))
        references.extend(dropped)
    return cleaned, disabled, references


def render(
    template_path: Path = DEFAULT_TEMPLATE,
    base_path: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    template = load_template(template_path)
    audit = audit_template(template)
    statuses = [key_file_status(name) for name in audit["key_env"]]
    base: dict[str, Any] = {}
    if base_path is not None and Path(base_path).exists():
        loaded = _load_yaml(Path(base_path).read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            base = loaded
    merged = _deep_merge(base, template)
    pruned_envs = _pruned_key_envs(statuses)
    merged, disabled, pruned_references = _prune_missing_optional_providers(
        merged, statuses, pruned_envs
    )
    # 只有「文件不存在」的可选 key 被剪掉；其余非 ready（权限/属主/空文件）一律
    # 拦住 --apply —— 那是篡改迹象，不能静默剪枝后报 ok（红队 rc3 low）。
    unready = [
        s["key_env"] for s in statuses if s["status"] != "ready" and s["key_env"] not in pruned_envs
    ]
    report = {
        "template": str(template_path),
        "base": str(base_path) if base_path else None,
        "blocks": sorted(template.keys()),
        "key_env": statuses,
        "disabled_providers": disabled,
        "pruned_references": pruned_references,
        "not_ready": unready,
        "ok": not unready,
    }
    return merged, report


def _dump(doc: dict[str, Any]) -> str:
    try:
        import yaml  # type: ignore

        return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)
    except Exception:  # pragma: no cover
        return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def write_config(doc: dict[str, Any], out_path: Path) -> None:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".engine-config.", dir=str(out_path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(_dump(doc))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, out_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def plan_engine_plugins(source: Path | None = None) -> list[tuple[str, Path]]:
    """Return ``[(kind, plugin_dir)]`` for every bundled engine plug-in."""
    src = Path(source or ENGINE_PLUGINS_DIR)
    plan: list[tuple[str, Path]] = []
    if not src.is_dir():
        return plan
    for kind in PLUGIN_KINDS:
        kind_dir = src / kind
        if not kind_dir.is_dir():
            continue
        for child in sorted(kind_dir.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if ".." in child.name or "/" in child.name:
                raise TemplateError(f"unsafe plug-in name: {child.name!r}")
            if not (child / "__init__.py").is_file():
                continue
            plan.append((kind, child))
    return plan


def deploy_engine_plugins(plugins_home: Path, source: Path | None = None) -> dict[str, Any]:
    """Copy bundled plug-ins into ``<engine-home>/plugins/<kind>/<name>/``.

    User plug-in directories are auto-discovered by the engine; nothing under
    ``components/agent_engine/upstream`` is touched, so the vendor manifest hash
    check stays valid.
    """
    import shutil

    home = Path(plugins_home)
    plan = plan_engine_plugins(source)
    deployed: list[str] = []
    for kind, plugin_dir in plan:
        dest = home / kind / plugin_dir.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            plugin_dir,
            dest,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        if kind == "web" and plugin_dir.name == "deepseek":
            shutil.copyfile(REPO_ROOT / "packaging/search.py", dest / "jarvis_search.py")
        deployed.append(f"{kind}/{plugin_dir.name}")
    return {"plugins_home": str(home), "deployed": deployed, "count": len(deployed)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    ap.add_argument("--base", default=None, help="existing config.yaml to merge under the template")
    ap.add_argument("--out", default=None, help="destination config.yaml (required with --apply)")
    ap.add_argument(
        "--plugins-home",
        default=None,
        help="engine plug-in dir to populate (default: <out dir>/plugins)",
    )
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    ap.add_argument("--json", action="store_true", help="print the merged document as JSON")
    args = ap.parse_args(argv)

    try:
        doc, report = render(Path(args.template), Path(args.base) if args.base else None)
    except TemplateError as exc:
        print(f"render_engine_config: template rejected: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    else:
        print("--- merged document (dry) ---")
        print(_dump(doc))

    if not args.apply:
        plan = [f"{kind}/{plugin_dir.name}" for kind, plugin_dir in plan_engine_plugins()]
        print(json.dumps({"engine_plugins_plan": plan}, ensure_ascii=False))
        return 0
    if not args.out:
        print("render_engine_config: --apply requires --out", file=sys.stderr)
        return 2
    if not report["ok"]:
        print(
            "render_engine_config: refusing to write, key material not ready: "
            + ", ".join(report["not_ready"]),
            file=sys.stderr,
        )
        return 3
    write_config(doc, Path(args.out))
    print(f"wrote {args.out} (0600)")

    plugins_home = (
        Path(args.plugins_home) if args.plugins_home else Path(args.out).parent / "plugins"
    )
    try:
        result = deploy_engine_plugins(plugins_home)
    except (OSError, TemplateError) as exc:
        print(
            f"render_engine_config: config written but plug-in copy failed: {exc}", file=sys.stderr
        )
        return 4
    print(json.dumps({"engine_plugins": result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
