"""Python port of the error-guidance half of ``organ-compiler.ts``.

Upstream: digital-life-core v1.0.1, commit d984665, MIT (see NOTICE),
``vendor/digital-life-core/organ-compiler.ts`` lines 28-151.  Only the
model-facing guidance is ported: engine chain names/labels, ``explainCompileError``,
``humanizeCompileError`` and ``needsTransform``.  The actual TypeScript engines
(esbuild / tsc / Node strip) have no counterpart in this Python host and are
intentionally not faked.

Strings are copied verbatim.  Regexes use ``re.ASCII`` because JavaScript's
``\\w`` / ``\\b`` are ASCII-only, unlike Python's defaults.
"""

from __future__ import annotations

import re

# organ-compiler.ts:32-44
COMPILER_CHAIN: tuple[str, ...] = (
    "esbuild-wasm",
    "esbuild",
    "typescript",
    "node-strip",
)

ENGINE_LABEL: dict[str, str] = {
    "esbuild-wasm": "esbuild-wasm（内置 wasm，跨平台一致）",
    "esbuild": "esbuild（本机原生二进制）",
    "typescript": "typescript（ts.transpileModule）",
    "node-strip": "node-strip（Node 内置类型擦除，零依赖）",
}

_ENUM_SIGNAL = re.compile(
    r"(not supported|Strip|unsupported|requires transformation)", re.IGNORECASE | re.ASCII
)
_NAMESPACE = re.compile(r"namespace", re.IGNORECASE | re.ASCII)
_PARAMETER_PROPERTY = re.compile(r"parameter propert", re.IGNORECASE | re.ASCII)
_DECLARE = re.compile(r"\bdeclare\b", re.IGNORECASE | re.ASCII)
_IMPORT_REQUIRE = re.compile(r"import\s*=|require", re.IGNORECASE | re.ASCII)
_DECORATOR = re.compile(r"(experimental decorators|decorator)", re.IGNORECASE | re.ASCII)

_NEEDS_ENUM = re.compile(
    r"^\s*export\s+enum\b|^\s*(?:declare\s+)?enum\s+\w", re.MULTILINE | re.ASCII
)
_NEEDS_NAMESPACE = re.compile(
    r"^\s*(?:export\s+)?namespace\s+\w", re.MULTILINE | re.ASCII
)
_NEEDS_CTOR_PROP = re.compile(
    r"constructor\s*\([^)]*\b(?:private|public|protected|readonly)\b",
    re.MULTILINE | re.ASCII,
)


def explain_compile_error(message: str) -> str | None:
    """organ-compiler.ts:104-126; returns the same one-line next step or None."""
    raw = str(message).strip()
    if not raw:
        return None
    if "enum" in raw.lower() and _ENUM_SIGNAL.search(raw):
        return "用了 enum —— 写 `const Level = { low: 1, high: 2 } as const` 代替"
    if _NAMESPACE.search(raw):
        return "用了 namespace —— 器官里不需要命名空间，直接写顶层 const / function"
    if _PARAMETER_PROPERTY.search(raw):
        return "用了构造器参数属性（constructor(private x)）—— 改成在构造器里显式 this.x = x"
    if _DECLARE.search(raw):
        return "用了 declare —— 器官里不需要，删掉即可"
    if _IMPORT_REQUIRE.search(raw):
        return "用了 import = / require —— 器官不许 import 任何东西，ABI 由宿主注入"
    if _DECORATOR.search(raw):
        return "用了装饰器 —— 器官不支持"
    return None


def humanize_compile_error(message: str) -> str:
    """organ-compiler.ts:129-135; ``原文（下一步）`` or the untouched original."""
    hint = explain_compile_error(message)
    return f"{message}（{hint}）" if hint else message


def needs_transform(source: str) -> dict[str, object]:
    """organ-compiler.ts:140-151; the strip-only engine's pre-flight check."""
    if _NEEDS_ENUM.search(source):
        return {"needed": True, "reason": "enum"}
    if _NEEDS_NAMESPACE.search(source):
        return {"needed": True, "reason": "namespace"}
    if _NEEDS_CTOR_PROP.search(source):
        return {"needed": True, "reason": "构造器参数属性"}
    return {"needed": False}


__all__ = [
    "COMPILER_CHAIN",
    "ENGINE_LABEL",
    "explain_compile_error",
    "humanize_compile_error",
    "needs_transform",
]
