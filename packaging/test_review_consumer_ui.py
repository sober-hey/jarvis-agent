"""Server-only consumer checks against captured real client source.

Ops functions/JS execute offline; Swift checks are source wiring only, not a build.
"""
import ast
import datetime
import json
from pathlib import Path
import sqlite3
import subprocess
import time
from types import SimpleNamespace
import urllib.parse

import pytest

SOURCES = Path(__file__).resolve().parents[1] / "docs/reports/redteam-parallel-evidence/ui-fix/consumer-sources"


def ops_namespace(tmp_path):
    tree = ast.parse((SOURCES / "ops/home.py").read_text())
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                 and node.name in {"_review_pending", "_core", "_ago_text"}]
    assert len(functions) == 3
    namespace = {"sqlite3": sqlite3, "time": time, "urllib": urllib,
                 "os": __import__("os"), "json": json,
                 "config": SimpleNamespace(JARVIS_DATA=str(tmp_path)),
                 "K": SimpleNamespace(ts_any=lambda value: value, ago=lambda value: "刚刚"),
                 "_now": lambda: datetime.datetime(2026, 11, 3, tzinfo=datetime.timezone.utc)}
    exec(compile(ast.Module(body=functions, type_ignores=[]), "ops/home.py", "exec"), namespace)
    return namespace


def test_ops_latest_snapshot_counts_review_not_failure_or_running(tmp_path):
    namespace = ops_namespace(tmp_path)
    path = tmp_path / "mind.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE entries(seq INTEGER PRIMARY KEY, category TEXT, payload TEXT)")
        job = {"job_id": "job-a", "state": "REVIEWING", "review_pending": True,
               "execution_completed": True, "approved": False}
        db.execute("INSERT INTO entries VALUES(1,'k0_review_pending',?)", (json.dumps({"jobs": [job, job]}),))
    before = path.read_bytes()
    view = namespace["_core"]({}, {}, [])
    assert view["label"] == "已执行，审查中"
    assert view["review_pending_tasks"] == 1
    assert view["running_tasks"] == 0
    assert "通过前不采纳结果" in view["detail"]
    assert path.read_bytes() == before  # read-only access
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO entries VALUES(2,'k0_review_pending',?)", ('{"jobs":[]}',))
    assert namespace["_core"]({}, {}, [])["review_pending_tasks"] == 0
    assert namespace["_core"]({}, {}, [])["label"] == "待命中"


@pytest.mark.parametrize("payload", ['not-json', '{"jobs":null}', '[1]', '"x"', 'x' * 1048577])
def test_ops_bad_snapshot_is_unknown_not_zero(tmp_path, payload):
    namespace = ops_namespace(tmp_path)
    with sqlite3.connect(tmp_path / "mind.db") as db:
        db.execute("CREATE TABLE entries(seq INTEGER PRIMARY KEY, category TEXT, payload TEXT)")
        db.execute("INSERT INTO entries VALUES(1,'k0_review_pending',?)", (payload,))
    assert namespace["_review_pending"]() is None


def test_ops_missing_source_is_unknown_and_not_created(tmp_path):
    assert ops_namespace(tmp_path)["_review_pending"]() is None
    assert not (tmp_path / "mind.db").exists()


def test_actual_ops_js_renders_separate_review_label_and_unknown():
    script = r'''
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const element = () => ({children: [], textContent: '', append(...v) {this.children.push(...v)}, appendChild(v) {this.children.push(v)}, replaceChildren() {this.children = []}});
const box = element();
const sandbox = {window: {}, setInterval: () => 0, addEventListener: () => {}, document: {getElementById: id => id === 'coreGrid' ? box : null, createElement: element}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(process.argv[1], 'utf8'), sandbox);
for (const [value, expected] of [[2,'2 个'], [0,'0 个'], [null,'—']]) {
  sandbox.renderCoreStats({review_pending_tasks: value, running_tasks: 0}, {}, {});
  const cells = box.children.map(c => c.children.map(n => n.textContent));
  assert(cells.some(([label, n]) => label === '已执行，审查中' && n === expected));
  assert(cells.some(([label, n]) => label === '在跑任务' && n === '0 个'));
}
console.log('ops review rendering: 3 states passed');
'''
    result = subprocess.run(["node", "-e", script, str(SOURCES / "ops/panels.js")], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert "3 states passed" in result.stdout


def test_watch_real_sources_decode_and_render_review_projection():
    backend = (SOURCES / "watch/JarvisBackend.swift").read_text()
    task_type = backend.split("public struct TaskListItem:", 1)[1].split("public struct TaskListPage:", 1)[0]
    assert 'case reviewPending = "review_pending"' in task_type
    assert 'case statusLabel = "status_label"' in task_type
    assert 'state == "running" && phase == "reviewing" && reviewPending == true' in task_type
    assert 'if isReviewPending { return "已执行，审查中" }' in task_type
    watch_tasks = (SOURCES / "watch/WatchTasks.swift").read_text()
    assert "ForEach(backgroundFiltered)" in watch_tasks and "Text(task.displayStatus)" in watch_tasks
    assert "model.backgroundTasks.filter" in watch_tasks
    home = (SOURCES / "watch/WatchHome.swift").read_text()
    assert 'Text("运行中 \\(model.backgroundTasks.count)")' not in home
    assert '$0.isReviewPending' in home
