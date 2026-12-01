"""Formal red-team round on ae5d6b4b (candidate 8): three real code defects.

H2  step_engine_route: a provider that is already an engine provider (AUX_PROVIDER_ROUTES key) returned
    before the roster was loaded -> no registration / disabled / fail-closed check.  Every spelling now goes
    through the roster first; the legitimate AUX_PROVIDER_ROUTES callers (auxiliary slots) never used this
    function, so no explicit extra entry point is needed.
M2  deliverable_text: the internal-metadata filter ran inside code fences too, so user code such as
    ``引擎工具调用记录 = 1`` lost its line.  Inside a fence no line is ever dropped (only absolute internal
    paths are replaced).
H5  _copy_fd_private: ``os.write`` return value was ignored (short write -> silently incomplete private copy).
    Now: loop until written, no-progress -> error, fstat size must equal bytes read, else the copy is not trusted.
"""

from __future__ import annotations

import inspect
import os

import pytest

import chat_launcher
import company_runner as cr
import product_config as pc
import task_workers as tw
from test_company_runner import catalogued_company_models, make_service, plan_two_steps  # noqa: F401 (autouse roster fixture)
from test_golive_r6 import _entries, _job
from test_golive_shadow_r5 import _write_roster
from test_golive_shadow_r5 import Allowed, _engine, env  # noqa: F401  (fixtures)

BAD_KEY = "/etc/jarvis/not-in-binding-table.key"


# ------------------------------------------------------------------ A / H2: direct engine provider is not a bypass
def _disable_models_named(model_name):
    def mutate(body):
        for entry in body["models"].values():
            if entry.get("model") == model_name:
                entry["key_file"] = BAD_KEY
    return mutate


def _disable_relays(*names):
    def mutate(body):
        for name in names:
            body["relays"][name]["key_file"] = BAD_KEY
    return mutate


def test_h2_direct_engine_provider_disabled_model_is_not_dispatched(tmp_path):
    _write_roster(tmp_path, _disable_models_named("deepseek-flash"))
    with pytest.raises(pc.ConfigError, match="worker_provider_unmapped"):
        pc.step_engine_route("jarvis-deepseek", "deepseek-flash", root=tmp_path)


def test_h2_direct_engine_provider_disabled_relay_is_not_dispatched(tmp_path):
    _write_roster(tmp_path, _disable_relays("deepseek", "deepseek-official"))
    with pytest.raises(pc.ConfigError, match="worker_provider_unmapped"):
        pc.step_engine_route("jarvis-deepseek", "deepseek-flash", root=tmp_path)


def test_h2_direct_engine_provider_unregistered_model_is_not_dispatched(tmp_path):
    _write_roster(tmp_path)
    with pytest.raises(pc.ConfigError, match="worker_provider_unmapped"):
        pc.step_engine_route("jarvis-deepseek", "some-unlisted-model", root=tmp_path)


def test_h2_direct_engine_provider_registered_model_on_another_engine_is_not_dispatched(tmp_path):
    _write_roster(tmp_path)
    # gpt-6.1-sol is registered, but on the 77api line (engine provider jarvis-77api), not on jarvis-deepseek
    with pytest.raises(pc.ConfigError, match="worker_provider_unmapped"):
        pc.step_engine_route("jarvis-deepseek", "gpt-6.1-sol", root=tmp_path)


def test_h2_direct_engine_provider_missing_roster_is_not_dispatched(tmp_path):
    with pytest.raises(pc.ConfigError, match="worker_roster_unavailable"):
        pc.step_engine_route("jarvis-deepseek", "deepseek-flash", root=tmp_path)


def test_h2_direct_engine_provider_roster_load_error_is_not_dispatched(tmp_path, monkeypatch):
    import model_roster
    _write_roster(tmp_path)
    monkeypatch.setattr(model_roster, "load_existing", lambda root: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(pc.ConfigError, match="worker_roster_unavailable"):
        pc.step_engine_route("jarvis-deepseek", "deepseek-flash", root=tmp_path)


def test_h2_direct_engine_provider_every_aux_route_key_checks_the_roster(tmp_path):
    # no roster at all: not a single AUX_PROVIDER_ROUTES key may be returned unchecked
    for key in pc.AUX_PROVIDER_ROUTES:
        with pytest.raises(pc.ConfigError, match="worker_roster_unavailable"):
            pc.step_engine_route(key, "any-model", root=tmp_path)


def _drop_models(*ids):
    def mutate(body):
        for model_id in ids:
            body["models"].pop(model_id, None)
    return mutate


def test_h2_direct_engine_provider_registered_enabled_model_still_resolves(tmp_path):
    # one enabled entry per (engine provider, model): the normal, unambiguous configuration
    _write_roster(tmp_path, _drop_models("deepseek-flash-official"))
    assert pc.step_engine_route("jarvis-deepseek", "deepseek-flash", root=tmp_path)[:2] == (
        "deepseek-flash", "jarvis-deepseek")
    got = pc.step_engine_route("jarvis-77api", "gpt-6.1-sol", root=tmp_path)
    assert got[:2] == ("gpt-6.1-sol", "jarvis-77api") and got[2] is not None   # entry is attached now


def _shadow_shaped(body):
    """Same shape as the roster the shadow really ran on (R9 shadow ROOT/company/roster.json: 2 models on the
    lines deepseek-official / 77api-gpt, no same-model duplicates).  Built from the default roster so the key
    files sit in the test's allowed key dir; the real roster is additionally resolved by the shadow run itself."""
    keep = {"deepseek-flash": "deepseek-official", "gpt-6.1-sol": "77api-gpt"}
    body["models"] = {k: {**v, "relay": keep[k]} for k, v in body["models"].items() if k in keep}
    body["relays"] = {k: v for k, v in body["relays"].items() if k in keep.values()}
    body["active_roles"] = {}


def _write_shadow_roster(root):
    _write_roster(root, _shadow_shaped)


@pytest.mark.parametrize("provider,model,engine", [
    ("deepseek-official", "deepseek-flash", "jarvis-deepseek"),     # roster line name spelling
    ("jarvis-deepseek", "deepseek-flash", "jarvis-deepseek"),       # direct engine provider spelling
    ("77api-gpt", "gpt-6.1-sol", "jarvis-77api"),
    ("jarvis-77api", "gpt-6.1-sol", "jarvis-77api"),
])
def test_h2_shadow_actual_roster_still_resolves(tmp_path, provider, model, engine):
    _write_shadow_roster(tmp_path)
    got = pc.step_engine_route(provider, model, root=tmp_path)
    assert got[:2] == (model, engine) and got[2] is not None


def _second_deepseek_flash(**overrides):
    def mutate(body):
        _shadow_shaped(body)
        body["relays"]["deepseek-alt"] = {**body["relays"]["deepseek-official"]}
        body["models"]["deepseek-flash-alt"] = {**body["models"]["deepseek-flash"], "id": "deepseek-flash-alt",
                                                "relay": "deepseek-alt", **overrides}
    return mutate


def test_h2_direct_engine_provider_two_enabled_same_model_different_routes_is_ambiguous(tmp_path):
    # same engine provider (jarvis-deepseek), same model, two enabled entries on different routes
    _write_roster(tmp_path, _second_deepseek_flash(base_url="https://api.deepseek.com/v1"))
    with pytest.raises(pc.ConfigError, match="worker_provider_ambiguous"):
        pc.step_engine_route("jarvis-deepseek", "deepseek-flash", root=tmp_path)


def test_h2_direct_engine_provider_two_enabled_same_model_same_route_is_ambiguous(tmp_path):
    # no de-duplication by model: even a verbatim duplicate entry is not accepted as "one"
    _write_roster(tmp_path, _second_deepseek_flash())
    with pytest.raises(pc.ConfigError, match="worker_provider_ambiguous"):
        pc.step_engine_route("jarvis-deepseek", "deepseek-flash", root=tmp_path)


def test_h2_executor_direct_engine_provider_ambiguous_entries_are_not_dispatched(env, monkeypatch):
    import sandbox_backend as linux_sandbox
    ex, root, ledger, calls = _engine(env)
    _write_roster(root, _second_deepseek_flash(base_url="https://api.deepseek.com/v1"))
    monkeypatch.setattr(linux_sandbox, "available", lambda: True)
    import delegation_lane as _lane
    monkeypatch.setattr(_lane, "sandbox_available", lambda: True)
    tid = tw.submit_company_step(ledger, "company:c-amb:r1:s0", "step", task_id="c-amb", index=0, round_=1,
                                 step={"role": "执行部", "model_id": "deepseek-flash",
                                       "provider": "jarvis-deepseek", "effort": "low"})
    job = root / "job-amb"; job.mkdir()
    calls.clear()
    with pytest.raises(chat_launcher.NotDispatched, match="worker_provider_ambiguous"):
        ex(ledger.get(tid), "prompt", job, Allowed())
    assert not calls and not (job / "task.json").exists()


def test_h2_auxiliary_slot_callers_do_not_depend_on_the_step_route(tmp_path):
    # the legitimate AUX_PROVIDER_ROUTES readers resolve without any roster and never call step_engine_route
    for fn in (pc.engine_auxiliary, pc.engine_aux_key_env):
        assert "step_engine_route" not in inspect.getsource(fn)
    assert pc.engine_auxiliary({}, root=tmp_path) == {}


def test_h2_executor_direct_engine_provider_disabled_model_is_not_dispatched(env, monkeypatch):
    import sandbox_backend as linux_sandbox
    ex, root, ledger, calls = _engine(env)
    _write_roster(root, _disable_models_named("deepseek-flash"))
    monkeypatch.setattr(linux_sandbox, "available", lambda: True)
    import delegation_lane as _lane
    monkeypatch.setattr(_lane, "sandbox_available", lambda: True)
    tid = tw.submit_company_step(ledger, "company:c-direct:r1:s0", "step", task_id="c-direct", index=0, round_=1,
                                 step={"role": "执行部", "model_id": "deepseek-flash",
                                       "provider": "jarvis-deepseek", "effort": "low"})
    job = root / "job-direct"; job.mkdir()
    calls.clear()
    with pytest.raises(chat_launcher.NotDispatched, match="worker_provider_unmapped"):
        ex(ledger.get(tid), "prompt", job, Allowed())
    assert not calls and not (job / "task.json").exists()


def test_h2_executor_direct_engine_provider_without_roster_is_not_dispatched(env, monkeypatch):
    import sandbox_backend as linux_sandbox
    ex, root, ledger, calls = _engine(env)
    monkeypatch.setattr(linux_sandbox, "available", lambda: True)
    import delegation_lane as _lane
    monkeypatch.setattr(_lane, "sandbox_available", lambda: True)
    tid = tw.submit_company_step(ledger, "company:c-direct2:r1:s0", "step", task_id="c-direct2", index=0, round_=1,
                                 step={"role": "执行部", "model_id": "deepseek-flash",
                                       "provider": "jarvis-deepseek", "effort": "low"})
    job = root / "job-direct2"; job.mkdir()
    calls.clear()
    with pytest.raises(chat_launcher.NotDispatched, match="worker_roster_unavailable"):
        ex(ledger.get(tid), "prompt", job, Allowed())
    assert not calls and not (job / "task.json").exists()


# ------------------------------------------------------------------ B / M2: nothing inside a fence is dropped
def test_m2_fence_keeps_lines_that_look_like_internal_metadata():
    raw = ("```python\n引擎工具调用记录 = 1\n引擎会话库共 = 3\n主机核验产物清单 = []\n"
           "- 工具 x 参数摘要 = 'a'\n```\n")
    out = cr.deliverable_text(raw)
    for kept in ("引擎工具调用记录 = 1", "引擎会话库共 = 3", "主机核验产物清单 = []", "- 工具 x 参数摘要 = 'a'"):
        assert kept in out, kept


def test_m2_fence_keeps_strings_and_comments_with_metadata_shapes():
    raw = ("```python\n# lane count helper\n# 引擎工具调用记录 来自哪里\n"
           "- out.txt | 55 字节 | sha256=abcdef0123456789\n```\n")
    out = cr.deliverable_text(raw)
    assert "# lane count helper" in out and "# 引擎工具调用记录 来自哪里" in out
    assert "- out.txt | 55 字节 | sha256=abcdef0123456789" in out


def test_m2_fence_metadata_named_line_still_gets_internal_path_replaced():
    raw = "```python\n引擎工具调用记录 = '/Volumes/扩展硬盘/软件开发/JARVIS/run/x/tasks/t-0123456789ab/a.txt'\n```\n"
    out = cr.deliverable_text(raw)
    assert "引擎工具调用记录 = '" in out and "软件开发/JARVIS" not in out and cr.INTERNAL_PATH_PLACEHOLDER in out


def test_m2_outside_fence_the_same_metadata_lines_are_still_removed():
    raw = "正文开头\n引擎工具调用记录（工人环境自带记录，未经主机证实）：\n引擎会话库共 2 次工具调用\n正文结尾\n"
    out = cr.deliverable_text(raw)
    assert "正文开头" in out and "正文结尾" in out
    assert "引擎工具调用记录" not in out and "引擎会话库" not in out


def test_m2_line_after_a_closed_fence_is_filtered_again():
    raw = "```python\n引擎工具调用记录 = 1\n```\n引擎工具调用记录\n结尾\n"
    out = cr.deliverable_text(raw)
    assert out.count("引擎工具调用记录") == 1 and "结尾" in out


# ------------------------------------------------------------------ C / H5: short write
def _stub_write(monkeypatch, behaviour, dest_name="state.db"):
    """Intercept os.write on the private copy's fd only (the read side is untouched)."""
    real_write, real_open = os.write, os.open
    fds = set()

    def fake_open(path, *a, **k):
        fd = real_open(path, *a, **k)
        if os.path.basename(str(path)).startswith(dest_name) and (a and a[0] & os.O_WRONLY):
            fds.add(fd)
        return fd

    def fake_write(fd, data):
        return behaviour(real_write, fd, data) if fd in fds else real_write(fd, data)

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "write", fake_write)
    return fds


def _src(tmp_path, size=5000):
    src = tmp_path / "src.bin"
    src.write_bytes(bytes(range(256)) * (size // 256 + 1))
    src.write_bytes(src.read_bytes()[:size])
    return src


def test_h5_short_writes_are_looped_until_the_whole_copy_is_written(tmp_path, monkeypatch):
    src = _src(tmp_path)
    _stub_write(monkeypatch, lambda real, fd, data: real(fd, bytes(data[:7])))
    fd = os.open(src, os.O_RDONLY)
    dest = tmp_path / "state.db"
    try:
        copied = tw._copy_fd_private(fd, str(dest), 1 << 20)
    finally:
        os.close(fd)
    assert copied == 5000 and dest.read_bytes() == src.read_bytes()


def test_h5_write_that_makes_no_progress_is_an_error_not_a_silent_partial_copy(tmp_path, monkeypatch):
    src = _src(tmp_path)
    _stub_write(monkeypatch, lambda real, fd, data: 0)
    fd = os.open(src, os.O_RDONLY)
    try:
        with pytest.raises(OSError):
            tw._copy_fd_private(fd, str(tmp_path / "state.db"), 1 << 20)
    finally:
        os.close(fd)


def test_h5_write_that_claims_success_but_stores_less_is_detected_by_size_check(tmp_path, monkeypatch):
    src = _src(tmp_path)
    _stub_write(monkeypatch, lambda real, fd, data: (real(fd, bytes(data[:10])), len(data))[1])
    fd = os.open(src, os.O_RDONLY)
    try:
        with pytest.raises(OSError):
            tw._copy_fd_private(fd, str(tmp_path / "state.db"), 1 << 20)
    finally:
        os.close(fd)


def test_h5_manifest_with_short_writes_still_reads_the_complete_log(tmp_path, monkeypatch):
    job = _job(tmp_path)
    _stub_write(monkeypatch, lambda real, fd, data: real(fd, bytes(data[:7])), dest_name="state.db")
    text = tw.host_manifest(job, *_entries(job))
    assert "共 2 次工具调用" in text and "工具 write_file" in text


def test_h5_manifest_marks_an_untrusted_copy_as_restricted_and_does_not_query_it(tmp_path, monkeypatch):
    job = _job(tmp_path)
    _stub_write(monkeypatch, lambda real, fd, data: (real(fd, bytes(data[:10])), len(data))[1], dest_name="state.db")
    text = tw.host_manifest(job, *_entries(job))
    assert "读取受限" in text and "副本不完整" in text and "未采信" in text
    assert "次工具调用" not in text and "工具 write_file" not in text


def test_h5_normal_copy_is_unchanged(tmp_path):
    job = _job(tmp_path)
    text = tw.host_manifest(job, *_entries(job))
    assert "共 2 次工具调用" in text and "副本不完整" not in text
