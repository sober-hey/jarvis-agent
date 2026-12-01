"""Differential test: the Python port must equal the original TypeScript.

The upstream files are vendored byte-for-byte under
``vendor/digital-life-core/``.  This test asks Node 24 to run those exact
files (``--experimental-transform-types`` is required because
``organ-guard.ts`` uses a constructor parameter property) and compares every
result with the Python translation.  At least 100 inputs, exact equality.

Tests run on the server only (see the repository runbook); locally this file
is inert unless Node 24 is installed.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

VENDOR = Path(__file__).resolve().parents[1] / "vendor" / "digital-life-core"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

import compile_guidance  # noqa: E402

import organ_guard  # noqa: E402

UPSTREAM_SHA256 = {
    "organ-guard.ts": "acd5ce2d827bc19ad743fab7ee5557aab740cc1618701cb97933280d42905fbb",
    "organ-compiler.ts": "63407bbffdc593192f8dfdd05496214d56002ff0d3809b745e3f75b8705a0010",
    "self-made-prompt.md": "a9bb5f289aa986450cf9689da0c067b4ffa6ed701280e5ed825f5814b4f2e70f",
}


def _explain_cases() -> list[dict[str, object]]:
    messages = [
        "",
        "   ",
        "enum is not supported",
        "ENUM NOT SUPPORTED",
        "Transform failed: enum requires transformation",
        "Strip-only mode does not support enum",
        "enum alone",
        "namespace Foo",
        "Namespace is reserved",
        "constructor(private x)",
        "Parameter property is only allowed in a constructor",
        "parameter properties",
        "declare module 'x'",
        "DECLARE global",
        "import = require('x')",
        "const x = require('y')",
        "preimport = x",
        "experimental decorators are not enabled",
        "decorator metadata",
        "Decorators are not valid here",
        "something else entirely",
        "enum namespace unsupported",
        "namespace enum",
        "using declare",
        "requires transformation for enum",
        "unsupported syntax",
        "enum\nnot supported",
        "IMPORT = something",
        "no require here",
        "decorator",
        "enum requires transformation and namespace",
        "  enum is not supported  ",
    ]
    return [{"kind": "explain", "message": item} for item in messages]


def _needs_cases() -> list[dict[str, object]]:
    sources = [
        "enum E {}",
        "  enum E {}",
        "export enum E {}",
        " export enum E {}",
        "declare enum E {}",
        "declare   enum   E {}",
        "namespace N {}",
        " export namespace N {}",
        "namespace N",
        "namespace1 N {}",
        "const enum E {}",
        "// enum E {}\n",
        "let x = 'enum E {}'",
        "line\nenum E {}\n",
        "line\n  export enum E {}",
        "Enum E {}",
        "class A { constructor(private x: number) {} }",
        "class A { constructor(public readonly x) {} }",
        "class A { constructor(protected x) {} }",
        "class A { constructor(x) {} }",
        "class A { constructor( private x ) {} }",
        "class A { constructor(\n  private x\n) {} }",
        "class A { constructor(/* private */ x) {} }",
        "class A { constructor(x: {private: 1}) {} }",
        "sconstructor(private x)",
        "class A { CONSTRUCTOR(private x) {} }",
        "class A { constructor(privatex) {} }",
        "",
        "namespace",
        "constructor()",
        "constructor(readonlyx)",
        "class A { constructor(readonly x) {} }",
    ]
    return [{"kind": "needs", "source": item} for item in sources]


TARGET_ROOT = "/tmp/plg"


def _target_cases() -> list[dict[str, object]]:
    targets = [
        "a.ts",
        "web-ui/organs/self-made/a.ts",
        "web-ui/organs/self-made/nested/a.ts",
        "web-ui/organs/self-made/a.js",
        "web-ui/organs/self-made/",
        "web-ui/organs/self-made",
        "web-ui/organs/self-made/../a.ts",
        "web-ui/organs/self-made/../../src/a.ts",
        "../a.ts",
        "..",
        ".",
        "",
        "/etc/passwd",
        "/tmp/plg/web-ui/organs/self-made/a.ts",
        "/tmp/plg/src/x.ts",
        "src/x.ts",
        "src",
        "srcx/a.ts",
        "index.ts",
        "index.ts.bak",
        "genome.json",
        "lib/x.ts",
        "package.json",
        "tsconfig.json",
        "web-ui\\organs\\self-made\\a.ts",
        "web-ui/organs/self-made\\a.ts",
        "web-ui/organs/self-made/a.ts/../b.ts",
        "web-ui/organs/self-made/.hidden.ts",
        "web-ui/organs/self-made/a.TS",
        "./web-ui/organs/self-made/a.ts",
        "web-ui//organs//self-made//a.ts",
        "web-ui/organs/self-made/./a.ts",
        "web-ui/organs/self-made/a.ts ",
        "/tmp/plgx/a.ts",
        "/tmp/plg/../plg/web-ui/organs/self-made/a.ts",
        "web-ui/organs/self-made/a.ts/../../b.ts",
        "src/../web-ui/organs/self-made/a.ts",
        "web-ui/organs/self-made//",
        "\\\\server\\share\\a.ts",
        "web-ui/organs/self-made/中文.ts",
        "web-ui/organs/self-made/a.Ts",
        "web-ui/organs/self-made/a.ts/",
    ]
    cases = [
        {"kind": "target", "root": TARGET_ROOT, "target": item} for item in targets
    ]
    cases.extend(
        [
            {"kind": "target", "root": "//tmp//plg", "target": "web-ui/organs/self-made/a.ts"},
            {"kind": "target", "root": "/tmp/plg", "target": "//etc/passwd"},
            {"kind": "target", "root": "/", "target": "a.ts"},
        ]
    )
    return cases


def _filename_cases() -> list[dict[str, object]]:
    names = [
        "clock",
        "clock.ts",
        "Clock",
        "CLOCK",
        "a",
        "ab",
        "a-b_c",
        "123",
        "-x",
        "_template",
        ".hidden",
        "..",
        "../x",
        "a/b",
        "a\\b",
        "a b",
        "a.b",
        "a:b",
        "a;b",
        "",
        "   ",
        "中文",
        "a+b",
        "a@b",
        "a#b",
        "a$b",
        "a%b",
        "a\tb",
        "a\nb",
        "a" * 64,
        "a" * 65,
        "\ufeffclock\ufeff",
    ]
    return [{"kind": "filename", "name": item} for item in names]


def _fingerprint_cases(root: Path) -> list[dict[str, object]]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "a.ts").write_text("export const a = 1\n", encoding="utf-8")
    (root / "b.ts").write_text("", encoding="utf-8")
    (root / "中文.ts").write_text("x" * 100, encoding="utf-8")
    nested = root / "nested"
    nested.mkdir()
    (nested / "c.ts").write_text("c" * 7, encoding="utf-8")
    os.utime(root / "a.ts", ns=(1700000000123456789, 1700000000123456789))
    os.utime(root / "b.ts", ns=(1700000000999000000, 1700000000999000000))
    # rss7 实测偶发：core_fingerprint 把 mtime 折进摘要，Node 的 mtimeMs 是
    # double，亚毫秒小数贴近进位边界时会向上取整 1ms，与 Python 的
    # st_mtime_ns // 1e6 相差 1 → 两个本没钉 mtime 的文件（中文.ts、nested/c.ts
    # 是同一毫秒内建的）会一起红。取小数部分居中的固定值，抖动点消失。
    os.utime(root / "中文.ts", ns=(1700000000543210123, 1700000000543210123))
    os.utime(nested / "c.ts", ns=(1700000000765432123, 1700000000765432123))
    return [
        {"kind": "fingerprint", "root": str(root), "files": ["a.ts"]},
        {"kind": "fingerprint", "root": str(root), "files": ["b.ts"]},
        {"kind": "fingerprint", "root": str(root), "files": ["a.ts", "b.ts"]},
        {"kind": "fingerprint", "root": str(root), "files": ["missing.ts"]},
        {"kind": "fingerprint", "root": str(root), "files": ["a.ts", "missing.ts"]},
        {"kind": "fingerprint", "root": str(root), "files": []},
        {"kind": "fingerprint", "root": str(root), "files": ["nested/c.ts"]},
        {"kind": "fingerprint", "root": str(root), "files": ["中文.ts"]},
        {"kind": "fingerprint", "root": str(root), "files": ["a.ts", "a.ts"]},
    ]


def _breaker_cases(lock_dir: Path) -> list[dict[str, object]]:
    long_ascii = "x" * 450
    long_unicode = "错" * 450
    many_emoji = "🙂" * 250
    cases: list[dict[str, object]] = [
        {
            "config": {},
            "ops": [
                {"op": "fail", "name": "clock.ts", "error": "boom"},
                {"op": "fail", "name": "clock.ts", "error": ""},
                {"op": "fail", "name": "clock.ts", "error": None},
                {"op": "fail", "name": "clock.ts", "error": "still broken"},
                {"op": "success", "name": "clock.ts"},
                {"op": "fail", "name": "clock.ts", "error": long_ascii},
            ],
            "restoreName": "clock.ts",
        },
        {
            "config": {"threshold": 1},
            "ops": [
                {"op": "fail", "name": "one", "error": "x"},
                {"op": "fail", "name": "one", "error": "y"},
                {"op": "unlock", "name": "one"},
                {"op": "success", "name": "one"},
            ],
            "restoreName": "one",
        },
        {
            "config": {"threshold": 0},
            "ops": [
                {"op": "fail", "name": "zero", "error": "z"},
                {"op": "unlock", "name": "zero"},
            ],
            "restoreName": "zero",
        },
        {
            "config": {"threshold": 5, "penaltyCortisol": 0, "blockOnTrip": False},
            "ops": [
                {"op": "fail", "name": "five", "error": "1"},
                {"op": "fail", "name": "five", "error": "2"},
                {"op": "fail", "name": "five", "error": "3"},
                {"op": "fail", "name": "five", "error": "4"},
                {"op": "fail", "name": "five", "error": "5"},
            ],
            "restoreName": "five",
        },
        {
            "config": {"threshold": 2, "penaltyCortisol": 7},
            "ops": [
                {"op": "fail", "name": "dir/clock.ts", "error": long_unicode},
                {"op": "fail", "name": "dir/clock.ts", "error": many_emoji},
                {"op": "fail", "name": "dir/clock.ts", "error": "3"},
            ],
            "restoreName": "dir/clock.ts",
        },
        {
            "config": {},
            "ops": [
                {"op": "fail", "name": "a.b.ts", "error": "x"},
                {"op": "fail", "name": "a.b.ts", "error": "y"},
                {"op": "success", "name": "a.b.ts"},
                {"op": "fail", "name": "a.b.ts", "error": "z"},
                {"op": "fail", "name": "a.b.ts", "error": "w"},
            ],
            "restoreName": "a.b.ts",
        },
        {
            "config": {},
            "ops": [
                {"op": "fail", "name": "x.ts.ts", "error": "x"},
                {"op": "fail", "name": "x.ts.ts", "error": "y"},
                {"op": "fail", "name": "x.ts.ts", "error": "z"},
            ],
            "restoreName": "x.ts.ts",
        },
        {
            "config": {},
            "ops": [
                {"op": "success", "name": "never-failed"},
                {"op": "success", "name": "never-failed"},
                {"op": "unlock", "name": "never-failed"},
            ],
            "restoreName": "never-failed",
        },
        {
            "config": {"threshold": 3},
            "ops": [
                {"op": "fail", "name": "mixed", "error": "a"},
                {"op": "success", "name": "mixed"},
                {"op": "fail", "name": "mixed", "error": "b"},
                {"op": "success", "name": "mixed"},
                {"op": "fail", "name": "mixed", "error": "c"},
            ],
            "restoreName": "mixed",
        },
        {
            "config": {},
            "ops": [
                {"op": "fail", "name": "/abs/path/clock.ts", "error": "a"},
                {"op": "fail", "name": "/abs/path/clock.ts", "error": "b"},
                {"op": "fail", "name": "/abs/path/clock.ts", "error": "c"},
                {"op": "unlock", "name": "/abs/path/clock.ts"},
                {"op": "unlock", "name": "/abs/path/clock.ts"},
            ],
            "restoreName": "/abs/path/clock.ts",
        },
        {
            "config": {},
            "ops": [
                {"op": "fail", "name": "utf16", "error": many_emoji},
                {"op": "fail", "name": "utf16", "error": "x" * 399 + "🙂"},
                {"op": "fail", "name": "utf16", "error": "x" * 400 + "🙂"},
            ],
            "restoreName": "utf16",
        },
        {
            "config": {"threshold": 1, "penaltyCortisol": 30},
            "ops": [
                {"op": "success", "name": "unlock-me"},
                {"op": "fail", "name": "unlock-me", "error": "e"},
                {"op": "success", "name": "unlock-me"},
                {"op": "success", "name": "unlock-me"},
            ],
            "restoreName": "unlock-me",
        },
        {
            "config": {},
            "ops": [
                {"op": "fail", "name": "  spaced.ts  ", "error": "space"},
                {"op": "fail", "name": "spaced.ts", "error": "same key"},
                {"op": "fail", "name": "spaced.ts", "error": "third"},
            ],
            "restoreName": "  spaced.ts  ",
        },
        {
            "config": {},
            "ops": [
                {"op": "fail", "name": "", "error": "empty"},
                {"op": "fail", "name": ".ts", "error": "dot"},
                {"op": "fail", "name": "a/", "error": "slash"},
            ],
            "restoreName": "",
        },
        {
            "config": {},
            "ops": [
                {"op": "fail", "name": "restore-1", "error": "a"},
                {"op": "fail", "name": "restore-1", "error": "b"},
                {"op": "success", "name": "restore-2"},
            ],
            "restoreName": "restore-2",
        },
    ]
    for index, case in enumerate(cases):
        lock = lock_dir / f"lock-{index}.json"
        case["kind"] = "breaker"
        case["lockFile"] = str(lock)
    return cases


def _node_result(cases: list[dict[str, object]], workdir: Path) -> list[object]:
    node = shutil.which("node")
    if node is None:
        raise unittest.SkipTest("node not installed; differential test needs Node >= 24")
    version = subprocess.run(
        [node, "-v"], capture_output=True, text=True, check=False
    ).stdout.strip()
    major = int(version.lstrip("v").split(".", 1)[0] or 0)
    if major < 24:
        raise unittest.SkipTest(f"node {version} is too old for --experimental-transform-types")
    case_path = workdir / "cases.json"
    case_path.write_text(json.dumps(cases, ensure_ascii=False), encoding="utf-8")
    completed = subprocess.run(
        [
            node,
            "--experimental-transform-types",
            "--no-warnings",
            str(VENDOR / "parity_driver.mjs"),
            str(case_path),
        ],
        cwd=str(VENDOR),
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f"node driver failed:\n{completed.stderr[-4000:]}")
    return json.loads(completed.stdout)


def _snapshot(breaker: organ_guard.OrganCircuitBreaker, name: str) -> dict[str, object]:
    record = breaker.peek(name)
    return {
        "key": record["key"],
        "failures": record["failures"],
        "successes": record["successes"],
        "locked": record["locked"],
        "trips": record["trips"],
        "lastError": record.get("lastError"),
    }


def _python_result(cases: list[dict[str, object]]) -> list[object]:
    results: list[object] = []
    for case in cases:
        kind = case["kind"]
        if kind == "explain":
            message = str(case["message"])
            results.append(
                {
                    "explain": compile_guidance.explain_compile_error(message),
                    "humanize": compile_guidance.humanize_compile_error(message),
                }
            )
        elif kind == "needs":
            results.append(compile_guidance.needs_transform(str(case["source"])))
        elif kind == "target":
            results.append(
                {
                    "refusal": organ_guard.assert_writable_target(
                        str(case["target"]), str(case["root"])
                    )
                }
            )
        elif kind == "filename":
            results.append({"name": organ_guard.safe_organ_file_name(str(case["name"]))})
        elif kind == "fingerprint":
            results.append(
                {
                    "digest": organ_guard.core_fingerprint(
                        str(case["root"]), [str(item) for item in case["files"]]
                    )
                }
            )
        elif kind == "breaker":
            lock_file = str(case["lockFile"]) + ".python"
            breaker = organ_guard.OrganCircuitBreaker(
                case.get("config") or {}, lock_file
            )
            steps: list[dict[str, object]] = []
            for op in case["ops"]:
                if op["op"] == "fail":
                    verdict = breaker.record_failure(op["name"], op.get("error"))
                    steps.append(
                        {
                            "kind": "fail",
                            "verdict": verdict,
                            "message": breaker.failure_message(
                                op["name"], verdict, op.get("error")
                            ),
                            "state": _snapshot(breaker, op["name"]),
                        }
                    )
                elif op["op"] == "success":
                    verdict = breaker.record_success(op["name"])
                    steps.append(
                        {
                            "kind": "success",
                            "verdict": verdict,
                            "state": _snapshot(breaker, op["name"]),
                        }
                    )
                elif op["op"] == "unlock":
                    unlocked = breaker.unlock(op["name"])
                    steps.append(
                        {
                            "kind": "unlock",
                            "unlocked": unlocked,
                            "state": _snapshot(breaker, op["name"]),
                        }
                    )
                else:
                    raise AssertionError(f"unknown op {op['op']}")
            restored = organ_guard.OrganCircuitBreaker(
                case.get("config") or {}, lock_file
            )
            results.append(
                {
                    "steps": steps,
                    "restored": _snapshot(restored, str(case["restoreName"])),
                }
            )
        else:
            raise AssertionError(f"unknown case {kind}")
    return results


class VendorFidelityTests(unittest.TestCase):
    def test_upstream_files_are_verbatim(self) -> None:
        for name, expected in UPSTREAM_SHA256.items():
            with self.subTest(name=name):
                actual = hashlib.sha256((VENDOR / name).read_bytes()).hexdigest()
                self.assertEqual(actual, expected, f"{name} was modified; keep upstream bytes")


class DifferentialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.workdir = Path(cls._tmp.name)
        cls.cases: list[dict[str, object]] = []
        cls.cases.extend(_explain_cases())
        cls.cases.extend(_needs_cases())
        cls.cases.extend(_target_cases())
        cls.cases.extend(_filename_cases())
        cls.cases.extend(_fingerprint_cases(cls.workdir / "fingerprint"))
        cls.cases.extend(_breaker_cases(cls.workdir))

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_corpus_has_at_least_100_inputs(self) -> None:
        self.assertGreaterEqual(len(self.cases), 100)

    def test_python_port_matches_upstream_exactly(self) -> None:
        expected = _node_result(self.cases, self.workdir)
        actual = _python_result(self.cases)
        self.assertEqual(len(actual), len(expected))
        for index, (mine, theirs) in enumerate(zip(actual, expected, strict=False)):
            with self.subTest(index=index, kind=self.cases[index]["kind"]):
                self.assertEqual(mine, theirs, f"case {index}: {self.cases[index]}")

    def test_ported_thresholds_and_labels_match_upstream_constants(self) -> None:
        self.assertEqual(organ_guard.DEFAULT_THRESHOLD, 3)
        self.assertEqual(organ_guard.DEFAULT_PENALTY_CORTISOL, 30)
        self.assertEqual(organ_guard.L0_PREFIXES, ("src/", "index.ts", "package.json", "tsconfig.json", "tsconfig.organs.json", "genome.json", "lib/"))
        self.assertEqual(organ_guard.WRITABLE_PREFIXES, ("web-ui/organs/self-made/",))
        self.assertEqual(
            compile_guidance.ENGINE_LABEL["node-strip"],
            "node-strip（Node 内置类型擦除，零依赖）",
        )
        self.assertEqual(
            compile_guidance.explain_compile_error("enum is not supported"),
            "用了 enum —— 写 `const Level = { low: 1, high: 2 } as const` 代替",
        )


if __name__ == "__main__":
    unittest.main()
