#!/usr/bin/env python3
"""PolyBrain — Multi-model orchestration for Hermes Agent.

Upstream: PolyBrain by LatticeAG, GPL-3.0.  This file is a JARVIS-maintained
fork of ``scripts/orchestrate.py``; JARVIS ships it as an installed patch (see
``packaging/polybrain_patch/PATCHES.json``) instead of editing the upstream tree.

JARVIS patch changelog (each item maps to a defect reproduced on the ECS host):

1. Timeout no longer discards output.  Upstream used
   ``subprocess.run(..., timeout=...)``, which raises ``TimeoutExpired`` and
   throws away everything the child had already printed; the run artefacts
   contained 0-byte ``task_T1.md`` files.  Every chat now runs under
   ``Popen`` with an incremental stdout reader, a process-group kill, and a
   ``--run-budget`` hint so Hermes wraps up by itself at ~80% of the budget.
   Partial text is kept and marked ``INCOMPLETE`` in the artefact and manifest.
2. Empty research now stops the pipeline.  Upstream fed ``""`` into the
   synthesizer, which silently answered from its own memory.  If every
   researcher/builder output is empty the run fails (exit 2) and writes
   ``FAILED.json`` with the per-task reason; synthesis never starts.
3. Sequential stages run in dependency order.  Upstream executed
   synthesizer/verifier tasks strictly in spec order, so a verifier placed
   before the synthesizer received an empty synthesis and "verified" nothing.
   Synthesizers now run first; verifiers declared before the synthesizer are
   pointed at the research bundle (their actual input) with an explicit label.
4. Search goes through a server-usable backend.  The task's ``toolsets`` were
   never passed to ``hermes chat`` at all, so researchers used the engine's
   default web tools — ``ddgs`` times out after 30 s per call on the ECS host
   and every result inflates context until compression (50-80 s per call)
   dominates the budget.  The orchestrator now prefetches a bounded evidence
   pack through JARVIS ``packaging/search.py`` (DeepSeek Search when a key is
   mounted, keyless 360/Sogou otherwise) and hands the researcher local
   snapshots; the role's toolsets are passed through with ``-t``.

Exit codes: 0 ok, 2 research empty, 3 synthesis empty, 4 verification empty,
5 run budget exhausted, 6 orchestrator produced no valid JSON.

Usage:
  python orchestrate.py --objective "..."
  echo "Your objective" | python orchestrate.py
"""

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

BASE_DIR = Path(__file__).resolve().parents[1]
CONFIG_PATH = BASE_DIR / "config.yaml"

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:  # pragma: no cover - import guard
    import polybrain_evidence as evidence_mod
except Exception:  # pragma: no cover
    evidence_mod = None

DEFAULT_RUN_BUDGET_SEC = 1200
MIN_STAGE_SEC = 30.0
MIN_REMAINING_SEC = 60.0

# Spec tool names -> Hermes toolset names.
TOOL_TO_TOOLSET = {
    "web_search": "web",
    "web_extract": "web",
    "web_fetch": "web",
    "web": "web",
    "browser": "browser",
    "read_file": "file",
    "write_file": "file",
    "file": "file",
    "terminal": "terminal",
    "execute_code": "terminal",
    "search_files": "file",
}

ROLE_DEFAULT_TOOLSETS = {
    "researcher": "file",
    "builder": "terminal,file",
    "synthesizer": "file",
    "verifier": "file",
}

EXIT_RESEARCH_EMPTY = 2
EXIT_SYNTHESIS_EMPTY = 3
EXIT_VERIFICATION_EMPTY = 4
EXIT_BUDGET = 5
EXIT_ORCHESTRATOR = 6


# ── Helpers ──────────────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def extract_json(text: str) -> str:
    """Try to salvage JSON from text that may contain prose or markdown."""
    text = (text or "").strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start:end + 1]
    return text


def load_config(path: Path | None = None):
    cfg_path = Path(path) if path else CONFIG_PATH
    if not cfg_path.exists():
        raise SystemExit(f"Config not found: {cfg_path}\nRun: python scripts/validate_config.py")
    return yaml.safe_load(cfg_path.read_text()) or {}


def resolve_toolsets(
    task: dict[str, Any],
    role: str,
    cfg: dict[str, Any],
    *,
    evidence_available: bool = False,
) -> str:
    """Translate a task's ``toolsets`` list into a Hermes ``-t`` value.

    When a prefetched evidence pack exists, a researcher's network toolsets are
    replaced by ``file``: the sources are already on disk, and the engine's
    default web backend costs ~30 s per call on this host.
    """
    names = task.get("toolsets")
    mapped: list[str] = []
    if isinstance(names, str):
        names = [names]
    if isinstance(names, list):
        for name in names:
            value = TOOL_TO_TOOLSET.get(str(name).strip().lower())
            if value and value not in mapped:
                mapped.append(value)
    if not mapped:
        configured = (cfg.get("toolsets") or {}).get(role)
        if isinstance(configured, str) and configured.strip():
            mapped = [p.strip() for p in configured.split(",") if p.strip()]
        elif isinstance(configured, list) and configured:
            mapped = [TOOL_TO_TOOLSET.get(str(p).strip().lower(), str(p).strip()) for p in configured]
        else:
            mapped = [p for p in ROLE_DEFAULT_TOOLSETS.get(role, "file").split(",") if p]
    if role == "researcher" and evidence_available:
        mapped = [t for t in mapped if t not in ("web", "browser")] + ["file"]
        seen: list[str] = []
        for name in mapped:
            if name and name not in seen:
                seen.append(name)
        mapped = seen
    return ",".join(mapped)


def _kill_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_with_capture(cmd: Any, timeout: float) -> dict[str, Any]:
    """Run a command (argv list or shell string), retaining partial output.

    Upstream called ``subprocess.run(..., timeout=...)``; on ``TimeoutExpired``
    the child's stdout was discarded entirely. Here stdout is drained by a
    reader thread while the child runs, so a killed child still leaves the text
    it already produced.
    """
    started = time.monotonic()
    errfile = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        cmd,
        shell=isinstance(cmd, str),
        stdout=subprocess.PIPE,
        stderr=errfile,
        text=True,
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    chunks: list[str] = []

    def _reader() -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                chunks.append(line)
        except Exception:
            pass

    thread = threading.Thread(target=_reader, daemon=True)
    thread.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill_group(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=10)
            except Exception:
                pass

    thread.join(timeout=5.0)
    try:
        if proc.stdout is not None:
            proc.stdout.close()
    except Exception:
        pass
    try:
        errfile.seek(0)
        stderr_text = errfile.read()
    except Exception:
        stderr_text = ""
    finally:
        errfile.close()

    return {
        "stdout": "".join(chunks),
        "stderr": stderr_text,
        "returncode": proc.returncode,
        "timed_out": timed_out,
        "elapsed": round(time.monotonic() - started, 1),
    }


def build_chat_cmd(query_file, model, provider, toolsets=None, max_turns=None, run_budget=None):
    """Build a hermes chat argv list.

    The prompt travels in a file (``--query-file``) instead of ``-q``: nothing
    is shell-interpreted, so quotes, ``$(...)`` and backticks in a subtask
    prompt cannot be expanded. Upstream built a shell string with
    ``json.dumps`` and ran it through ``shell=True``.
    """
    binary = os.environ.get("POLYBRAIN_HERMES", "hermes").strip() or "hermes"
    parts = [binary, "chat", "--query-file", str(query_file), "-m", str(model)]
    if provider:
        parts += ["--provider", str(provider)]
    parts += ["-Q", "--source", "polybrain"]
    if toolsets:
        parts += ["-t", str(toolsets)]
    if max_turns:
        parts += ["--max-turns", str(int(max_turns))]
    if run_budget and run_budget > 0:
        parts += ["--run-budget", str(int(run_budget))]
    return parts


def run_chat(
    prompt,
    model,
    provider,
    label,
    timeout=300,
    retry_count=1,
    toolsets=None,
    max_turns=None,
):
    """Run one hermes chat, keeping partial output on timeout.

    Returns a dict: ``text``, ``returncode``, ``timed_out``, ``complete``,
    ``attempts``, ``elapsed``, ``error``.
    """
    budget_hint = max(30.0, float(timeout) - 30.0)
    query_file = Path(tempfile.mkstemp(prefix="polybrain_prompt_", suffix=".txt")[1])
    query_file.write_text(prompt, encoding="utf-8")
    cmd = build_chat_cmd(
        query_file,
        model,
        provider,
        toolsets=toolsets,
        max_turns=max_turns,
        run_budget=budget_hint,
    )
    attempts = max(1, int(retry_count) + 1)
    result: dict[str, Any] = {
        "text": "",
        "returncode": -1,
        "timed_out": False,
        "complete": False,
        "attempts": 0,
        "elapsed": 0.0,
        "error": "",
    }
    try:
        for attempt in range(1, attempts + 1):
            print(f"  [{label}] attempt {attempt}/{attempts} (timeout {timeout:.0f}s, -t {toolsets or 'default'})...", file=sys.stderr)
            try:
                raw = _run_with_capture(cmd, timeout=timeout)
            except Exception as exc:  # pragma: no cover - defensive
                result.update(error=f"{type(exc).__name__}: {exc}", attempts=attempt)
                print(f"  [{label}] error: {exc}", file=sys.stderr)
                continue

            text = raw["stdout"].strip()
            result.update(
                text=text,
                returncode=raw["returncode"],
                timed_out=raw["timed_out"],
                attempts=attempt,
                elapsed=round(result["elapsed"] + raw["elapsed"], 1),
                complete=bool(text) and not raw["timed_out"] and raw["returncode"] == 0,
                error="" if not raw["timed_out"] else f"timeout after {timeout:.0f}s",
            )
            if text:
                if raw["timed_out"]:
                    print(f"  [{label}] TIMEOUT after {timeout:.0f}s — kept partial output ({len(text)} chars)", file=sys.stderr)
                return result
            if raw["timed_out"]:
                # Retrying a full-length timeout only burns the run budget.
                print(f"  [{label}] TIMEOUT after {timeout:.0f}s with 0 chars — not retrying", file=sys.stderr)
                return result
            tail = (raw["stderr"] or "").strip().splitlines()[-3:]
            print(f"  [{label}] attempt {attempt} returned nothing (rc={raw['returncode']}): {' | '.join(tail)}", file=sys.stderr)
            result["error"] = "empty_output"
        return result
    finally:
        try:
            query_file.unlink()
        except Exception:
            pass


# ── Prompts ──────────────────────────────────────────────────────────────────

def build_orchestrator_prompt(objective):
    return (
        "Return JSON only.\n"
        "Schema: {tasks:[{id,role,goal,context,toolsets,expected_output}],notes}.\n"
        "role must be one of: researcher, builder, synthesizer, verifier.\n"
        "2 to 5 tasks. No markdown, no code fences.\n"
        f"Objective: {objective}"
    )


def build_orchestrator_prompt_retry(objective):
    return (
        "JSON ONLY. No other text.\n"
        "{\n"
        '  "tasks": [\n'
        "    {\n"
        '      "id": "t1",\n'
        '      "role": "researcher",\n'
        '      "goal": "...",\n'
        '      "context": "...",\n'
        '      "toolsets": ["web"],\n'
        '      "expected_output": "..."\n'
        "    }\n"
        "  ],\n"
        '  "notes": "..."\n'
        "}\n"
        f"Objective: {objective}"
    )


def build_researcher_prompt(goal, context, evidence_block=""):
    lines = [
        "You are the Researcher.",
        "Evidence rule: every claim must come from the evidence provided below (local snapshots); "
        "do not add facts from memory. If the evidence does not cover something, say so.",
        "Tool budget: at most 8 tool calls. Read the most relevant snapshot files, then write the answer.",
        "Output format (strict):",
        "1. 5-10 bullet claims, each ending with a citation (URL).",
        "2. A 'Sources' section listing the exact URLs you cited.",
    ]
    if evidence_block:
        lines.append("")
        lines.append("Evidence pack (already fetched by the orchestrator):")
        lines.append(evidence_block)
    else:
        lines.append("No prefetched evidence: use your web tools and cite exact URLs.")
    lines.append("")
    lines.append(f"Task: {goal}")
    lines.append(f"Context: {context}")
    return "\n".join(lines)


def build_builder_prompt(goal, context):
    return (
        "You are the Builder. Use terminal/file tools as needed.\n"
        "Provide steps and outputs with clear documentation.\n"
        f"Task: {goal}\nContext: {context}"
    )


def build_synthesizer_prompt(objective, outputs_joined):
    return (
        "Combine subtask outputs into a unified deliverable.\n"
        "Rules:\n"
        "- ONLY use claims that already include citations in the subtask outputs.\n"
        "- Preserve citations inline (URL in parentheses).\n"
        "- If a claim lacks a citation, omit it.\n"
        "- Sections marked INCOMPLETE may be truncated; rely on what is present.\n"
        f"Objective: {objective}\n\nSubtask outputs:\n{outputs_joined}"
    )


def build_verifier_prompt(target_label, target_text, evidence_block=""):
    lines = [
        f"Verify the {target_label} ONLY against cited sources in the evidence below.",
        "Rules:",
        "- If a claim has no citation, mark it INVALID.",
        "- If the citation does not support the claim, mark it INVALID.",
        "- Also report any citation URL that is missing from the evidence index (unreachable/unfetched).",
        "Output format:",
        "- PASS/FAIL per bullet with short justification.",
        "- If any FAIL, provide a corrected bullet using ONLY cited evidence.",
        "",
        f"{target_label}:",
        target_text,
    ]
    if evidence_block:
        lines += ["", "Evidence index:", evidence_block]
    return "\n".join(lines)


# ── Artefacts ───────────────────────────────────────────────────────────────

def _write_artifact(run_dir: Path, name: str, text: str, meta: dict[str, Any]) -> Path:
    path = run_dir / name
    body = text
    if meta.get("timed_out"):
        body = (
            f"<!-- POLYBRAIN_INCOMPLETE: timed out after {meta.get('elapsed')}s at {_now()}; "
            f"kept {len(text)} chars -->\n"
            + text
        )
    path.write_text(body, encoding="utf-8")
    return path


def _fail(run_dir: Path, manifest: dict[str, Any], code: int, reason: str, detail: Any) -> int:
    failure = {"status": "failed", "reason": reason, "detail": detail, "at": _now()}
    (run_dir / "FAILED.json").write_text(json.dumps(failure, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest.update(status="failed", failure=failure, finished_at=_now())
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[fail] {reason}: {json.dumps(detail, ensure_ascii=False)[:500]}", file=sys.stderr)
    print(f"[fail] 流水线中止，未产出答案。artifacts={run_dir}", file=sys.stderr)
    return code


# ── Main ────────────────────────────────────────────────────────────────────

def main(argv=None):
    parser = argparse.ArgumentParser(description="PolyBrain orchestrator (JARVIS patched fork)")
    parser.add_argument("--objective", default=None, help="objective text (else stdin/TTY prompt)")
    parser.add_argument("--run-dir", default=None, help="explicit artefact directory")
    parser.add_argument("--budget", type=float, default=None, help="wall-clock budget for the whole run (s)")
    parser.add_argument("--max-sources", type=int, default=6, help="evidence snapshots to prefetch")
    args = parser.parse_args(argv)

    cfg = load_config()
    settings = cfg.get("settings", {}) or {}
    max_parallel = settings.get("max_parallel", 3)
    timeout = float(settings.get("timeout_sec", 480))
    retry_count = int(settings.get("retry_count", 1))
    orch_timeout = float(settings.get("orchestrator_timeout_sec", 300))
    orch_retry = int(settings.get("orchestrator_retry_count", 1))
    max_turns = int(settings.get("max_turns", 40))
    budget = float(args.budget or settings.get("run_budget_sec", DEFAULT_RUN_BUDGET_SEC))
    artifacts_root = Path(settings.get("artifacts_dir", ".hermes/plans/polybrain"))

    run_id = time.strftime("%Y%m%d_%H%M%S")
    run_dir = Path(args.run_dir) if args.run_dir else artifacts_root / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    objective = (args.objective or "").strip()
    if not objective:
        if not sys.stdin.isatty():
            objective = sys.stdin.read().strip()
        else:
            objective = input("Objective: ").strip()
    if not objective:
        raise SystemExit("No objective provided.")

    deadline = time.monotonic() + budget
    manifest: dict[str, Any] = {
        "run_id": run_id,
        "objective": objective,
        "status": "running",
        "started_at": _now(),
        "budget_sec": budget,
        "stage_timeout_sec": timeout,
        "stages": [],
        "evidence": {},
    }
    (run_dir / "objective.txt").write_text(objective + "\n", encoding="utf-8")

    def remaining() -> float:
        return deadline - time.monotonic()

    def stage_timeout(default: float) -> float:
        return max(MIN_STAGE_SEC, min(float(default), remaining()))

    def record(name: str, role: str, res: dict[str, Any], **extra: Any) -> None:
        entry = {
            "name": name,
            "role": role,
            "chars": len(res.get("text", "")),
            "returncode": res.get("returncode"),
            "timed_out": res.get("timed_out"),
            "complete": res.get("complete"),
            "attempts": res.get("attempts"),
            "elapsed": res.get("elapsed"),
            "error": res.get("error", ""),
        }
        entry.update(extra)
        manifest["stages"].append(entry)

    # ── Phase 0: Orchestrate ──────────────────────────────────────────────
    orch_model = cfg["models"]["orchestrator"]
    orch_provider = cfg.get("providers", {}).get("orchestrator", "").strip()

    task_spec = None
    for attempt in range(orch_retry + 1):
        if remaining() < MIN_REMAINING_SEC:
            return _fail(run_dir, manifest, EXIT_BUDGET, "run_budget_exhausted", {"phase": "orchestrator"})
        prompt = build_orchestrator_prompt(objective) if attempt == 0 else build_orchestrator_prompt_retry(objective)
        print(f"[orchestrator] attempt {attempt + 1}...", file=sys.stderr)
        orch_res = run_chat(
            prompt,
            orch_model,
            orch_provider,
            "orchestrator",
            timeout=stage_timeout(orch_timeout),
            retry_count=1,
            toolsets="file",
            max_turns=4,
        )
        (run_dir / f"orchestrator_raw_{attempt}.txt").write_text(orch_res["text"], encoding="utf-8")
        record(f"orchestrator_raw_{attempt}", "orchestrator", orch_res)
        for candidate in (orch_res["text"], extract_json(orch_res["text"])):
            try:
                task_spec = json.loads(candidate)
                break
            except Exception:
                task_spec = None
        if task_spec:
            break

    if not isinstance(task_spec, dict):
        return _fail(run_dir, manifest, EXIT_ORCHESTRATOR, "orchestrator_invalid_json", {"attempts": orch_retry + 1})

    (run_dir / "orchestrator.json").write_text(json.dumps(task_spec, ensure_ascii=False, indent=2), encoding="utf-8")

    tasks = [t for t in task_spec.get("tasks", []) if isinstance(t, dict) and t.get("role") in ("researcher", "builder", "synthesizer", "verifier")]
    print(f"[orchestrator] {len(tasks)} tasks parsed.", file=sys.stderr)
    if not tasks:
        return _fail(run_dir, manifest, EXIT_ORCHESTRATOR, "orchestrator_no_tasks", {"keys": sorted(task_spec)})

    parallel_tasks = [t for t in tasks if t["role"] in ("researcher", "builder")]
    synth_tasks = [t for t in tasks if t["role"] == "synthesizer"]
    verifier_tasks = [t for t in tasks if t["role"] == "verifier"]
    spec_index = {id(t): i for i, t in enumerate(tasks)}

    # ── Evidence pack (search backend that actually works on this host) ───
    evidence_summary: dict[str, Any] = {"ok": False, "reason": "skipped"}
    evidence_block = ""
    evidence_enabled = os.environ.get("POLYBRAIN_EVIDENCE", "1").strip().lower() not in ("0", "off", "false", "no")
    if evidence_mod is not None and parallel_tasks and evidence_enabled and remaining() > MIN_REMAINING_SEC + 30:
        print("[evidence] prefetching sources via JARVIS search backend...", file=sys.stderr)
        try:
            evidence_summary = evidence_mod.collect(
                objective,
                extra_queries=[t.get("goal", "") for t in parallel_tasks if t.get("role") == "researcher"],
                outdir=run_dir / "raw_sources",
                max_sources=max(1, args.max_sources),
                deadline=deadline,
            )
        except Exception as exc:
            evidence_summary = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        print(
            f"[evidence] ok={evidence_summary.get('ok')} sources="
            f"{len([s for s in evidence_summary.get('sources', []) if s.get('path')])} "
            f"elapsed={evidence_summary.get('elapsed_sec')}s reason={evidence_summary.get('reason') or '-'}",
            file=sys.stderr,
        )
        if evidence_summary.get("ok"):
            evidence_block = evidence_mod.index_for_prompt(evidence_summary)
    manifest["evidence"] = {
        "ok": bool(evidence_summary.get("ok")),
        "reason": evidence_summary.get("reason", ""),
        "elapsed_sec": evidence_summary.get("elapsed_sec"),
        "index_path": evidence_summary.get("index_path", ""),
        "backend": evidence_summary.get("backend"),
        "queries": evidence_summary.get("queries", []),
        "sources": [
            {k: s.get(k) for k in ("url", "path", "status", "chars", "error", "via")}
            for s in evidence_summary.get("sources", [])
        ],
    }

    # ── Phase 1: researchers + builders in parallel ───────────────────────
    task_outputs: dict[str, dict[str, Any]] = {}

    def execute_parallel_task(task):
        role = task["role"]
        model = cfg["models"].get(role) or cfg["models"].get("fallback")
        provider = cfg.get("providers", {}).get(role, "").strip()
        goal = task.get("goal", "")
        context = task.get("context", "")
        if role == "researcher":
            prompt = build_researcher_prompt(goal, context, evidence_block)
        else:
            prompt = build_builder_prompt(goal, context)
        toolsets = resolve_toolsets(task, role, cfg, evidence_available=bool(evidence_block))
        res = run_chat(
            prompt,
            model,
            provider,
            f"task_{task['id']}_{role}",
            timeout=stage_timeout(timeout),
            retry_count=retry_count,
            toolsets=toolsets,
            max_turns=max_turns,
        )
        return task["id"], res, toolsets

    if parallel_tasks:
        if remaining() < MIN_REMAINING_SEC:
            return _fail(run_dir, manifest, EXIT_BUDGET, "run_budget_exhausted", {"phase": "research"})
        print(f"[executor] Running {len(parallel_tasks)} tasks in parallel (max {max_parallel})...", file=sys.stderr)
        with ThreadPoolExecutor(max_workers=max(1, int(max_parallel))) as ex:
            futures = [ex.submit(execute_parallel_task, t) for t in parallel_tasks]
            for f in futures:
                tid, res, toolsets = f.result()
                role = next(t["role"] for t in parallel_tasks if t["id"] == tid)
                task_outputs[tid] = dict(res, role=role)
                _write_artifact(run_dir, f"task_{tid}.md", res["text"], res)
                record(f"task_{tid}", role, res, toolsets=toolsets)
                print(f"  [task_{tid}] done (rc={res['returncode']}, {len(res['text'])} chars, timed_out={res['timed_out']})", file=sys.stderr)

    # ── Gate 1: no usable research stops the run ──────────────────────────
    completed = [
        tid for tid, res in task_outputs.items()
        if res["text"].strip() and not res["timed_out"] and res["returncode"] == 0
    ]
    timed_out = [tid for tid, res in task_outputs.items() if res["timed_out"]]
    if parallel_tasks and not completed:
        # Partial text from a killed child is kept as evidence (see task_*.md),
        # but a run whose researchers all died is not an answer: fail loudly
        # instead of handing "" to the synthesizer like upstream did.
        reason = "research_timeout" if timed_out else "research_outputs_empty"
        detail = {
            "reason": (
                "研究员/构建者全部超时，未产出可用输出；合成阶段不启动"
                if timed_out else
                "研究员/构建者的输出全部为空（模型无输出）；合成阶段不启动"
            ),
            "partial_outputs_kept": [
                {"id": tid, "chars": len(res["text"])} for tid, res in task_outputs.items() if res["text"].strip()
            ],
            "tasks": [
                {
                    "id": tid,
                    "role": res["role"],
                    "timed_out": res["timed_out"],
                    "returncode": res["returncode"],
                    "attempts": res["attempts"],
                    "elapsed": res["elapsed"],
                    "chars": len(res["text"]),
                    "error": res["error"],
                }
                for tid, res in task_outputs.items()
            ],
            "evidence": manifest["evidence"].get("reason", ""),
        }
        return _fail(run_dir, manifest, EXIT_RESEARCH_EMPTY, reason, detail)

    def bundle(ids=None) -> str:
        parts = []
        for tid, res in task_outputs.items():
            if ids is not None and tid not in ids:
                continue
            text = res["text"].strip()
            if not text:
                continue
            mark = "" if not res["timed_out"] else " (INCOMPLETE: 子进程超时，内容被截断)"
            parts.append(f"### 子任务 {tid} [{res['role']}]{mark}\n{text}")
        return "\n\n".join(parts)

    research_bundle = bundle()

    # ── Phase 2: synthesizers first, then verifiers (dependency order) ────
    synthesis_text = ""
    first_synth_index = min((spec_index[id(t)] for t in synth_tasks), default=len(tasks))

    def _run_synth(task) -> int | None:
        nonlocal synthesis_text
        role = "synthesizer"
        model = cfg["models"].get(role) or cfg["models"].get("fallback")
        provider = cfg.get("providers", {}).get(role, "").strip()
        prompt = build_synthesizer_prompt(objective, research_bundle)
        res = run_chat(
            prompt,
            model,
            provider,
            f"task_{task['id']}_synthesizer",
            timeout=stage_timeout(timeout),
            retry_count=retry_count,
            toolsets=resolve_toolsets(task, role, cfg),
            max_turns=max_turns,
        )
        task_outputs[task["id"]] = dict(res, role=role)
        _write_artifact(run_dir, f"task_{task['id']}.md", res["text"], res)
        record(f"task_{task['id']}", role, res, toolsets=resolve_toolsets(task, role, cfg))
        print(f"  [task_{task['id']}] done (rc={res['returncode']}, {len(res['text'])} chars, timed_out={res['timed_out']})", file=sys.stderr)
        if res["text"].strip():
            synthesis_text = res["text"].strip()
            (run_dir / "synthesis.md").write_text(synthesis_text, encoding="utf-8")
            return None
        return _fail(run_dir, manifest, EXIT_SYNTHESIS_EMPTY, "synthesizer_output_empty", {
            "task": task["id"],
            "timed_out": res["timed_out"],
            "returncode": res["returncode"],
            "error": res["error"],
            "note": "合成阶段为空，不产出答案",
        })

    for task in synth_tasks:
        if remaining() < MIN_REMAINING_SEC:
            return _fail(run_dir, manifest, EXIT_BUDGET, "run_budget_exhausted", {"phase": "synthesis"})
        print("[synthesizer] running...", file=sys.stderr)
        failure = _run_synth(task)
        if failure is not None:
            return failure

    if not synth_tasks and not verifier_tasks:
        manifest.update(status="ok", finished_at=_now())
        (run_dir / "run_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nRun complete. Artifacts in {run_dir}", file=sys.stderr)
        return 0

    failed_verifications: list[dict[str, Any]] = []
    for task in verifier_tasks:
        if remaining() < MIN_REMAINING_SEC:
            return _fail(run_dir, manifest, EXIT_BUDGET, "run_budget_exhausted", {"phase": "verification"})
        role = "verifier"
        model = cfg["models"].get(role) or cfg["models"].get("fallback")
        provider = cfg.get("providers", {}).get(role, "").strip()
        # A verifier declared before the synthesizer cannot review a synthesis
        # that does not exist yet: its object is the research bundle (upstream
        # handed it the synthesis text or nothing at all).
        if spec_index[id(task)] < first_synth_index:
            target_label, target_text = "研究阶段输出（研究员/构建者的原始产出）", research_bundle
        else:
            target_label, target_text = "合成稿", synthesis_text or research_bundle
        prompt = build_verifier_prompt(target_label, target_text, evidence_block)
        print(f"[verifier] running (target: {target_label})...", file=sys.stderr)
        res = run_chat(
            prompt,
            model,
            provider,
            f"task_{task['id']}_verifier",
            timeout=stage_timeout(timeout),
            retry_count=retry_count,
            toolsets=resolve_toolsets(task, role, cfg),
            max_turns=max_turns,
        )
        task_outputs[task["id"]] = dict(res, role=role)
        _write_artifact(run_dir, f"task_{task['id']}.md", res["text"], res)
        record(f"task_{task['id']}", role, res, toolsets=resolve_toolsets(task, role, cfg), target=target_label)
        print(f"  [task_{task['id']}] done (rc={res['returncode']}, {len(res['text'])} chars, timed_out={res['timed_out']})", file=sys.stderr)
        if res["text"].strip():
            (run_dir / "verification.md").write_text(res["text"], encoding="utf-8")
        else:
            failed_verifications.append({"task": task["id"], "timed_out": res["timed_out"], "error": res["error"]})

    if failed_verifications:
        return _fail(run_dir, manifest, EXIT_VERIFICATION_EMPTY, "verifier_output_empty", {
            "tasks": failed_verifications,
            "note": "核查阶段为空，无法交付",
        })

    manifest.update(status="ok", finished_at=_now(), total_elapsed_sec=round(budget - remaining(), 1))
    (run_dir / "run_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nRun complete. Artifacts in {run_dir}", file=sys.stderr)
    if synthesis_text:
        print(synthesis_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
