"""WorkBuddy 令牌续期：阈值判断、dry-run、请求形状、原子写回、失败通知（全部离线）。"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

import wb_refresh as wbr

NOW = 1_700_000_000_000
DAY = 86_400_000


def account(index, *, access_days, refresh_days, refresh_token=True):
    item = {
        "id": "acct-%d" % index,
        "nickname": "nick-%d" % index,
        "domain": "www.codebuddy.cn",
        "uid": "uid-%d" % index,
        "access_token": "old-access-%d" % index,
        "expiresAt": NOW + int(access_days * DAY),
        "refreshExpiresAt": NOW + int(refresh_days * DAY),
    }
    if refresh_token:
        item["refresh_token"] = "old-refresh-%d" % index
    return item


class Response:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")


class Recorder:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return Response(self.payload)


def write(path: Path, accounts):
    path.write_text(json.dumps(accounts), encoding="utf-8")
    os.chmod(path, 0o600)


def test_plan_thresholds():
    accounts = [
        account(0, access_days=30, refresh_days=60),   # 健康
        account(1, access_days=3, refresh_days=60),    # access 该刷
        account(2, access_days=30, refresh_days=15),   # refresh 该刷
        account(3, access_days=30, refresh_days=5),    # refresh 快到期（预警）
    ]
    plan = wbr.plan(accounts, now_ms=NOW)
    assert plan[0]["needs_refresh"] is False and plan[0]["expiring_soon"] is False
    assert plan[1]["needs_refresh"] is True and plan[1]["reasons"] == ["access"]
    assert plan[2]["needs_refresh"] is True and plan[2]["reasons"] == ["refresh"]
    assert plan[3]["needs_refresh"] is True and plan[3]["expiring_soon"] is True


def test_plan_treats_missing_expiry_as_refresh():
    plan = wbr.plan([{"access_token": "x", "refresh_token": "y"}], now_ms=NOW)
    assert plan[0]["needs_refresh"] is True
    assert plan[0]["reasons"] == ["access", "refresh"]


def test_dry_run_does_not_touch_network_or_files(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=3)])
    before = path.read_bytes()
    recorder = Recorder(payload={"data": {"data": {}}})
    notes = []
    report = wbr.run(
        accounts_path=path,
        dry_run=True,
        now_ms=NOW,
        opener=recorder,
        notifier=lambda text, subject: notes.append(text),
        lock_path=tmp_path / "lock",
    )
    assert report["dry_run"] is True
    assert report["refreshed"] == []
    assert recorder.requests == []
    assert notes == []
    assert path.read_bytes() == before
    assert "old-access-0" not in json.dumps(report)


def test_refresh_posts_to_official_endpoint_with_expected_headers(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25)])
    recorder = Recorder(
        payload={"data": {"data": {"access_token": "new-a", "refresh_token": "new-r",
                                   "expires_in": 3600, "refresh_expires_in": 7200}}}
    )
    report = wbr.run(accounts_path=path, now_ms=NOW, opener=recorder,
                     notifier=lambda *a: None, lock_path=tmp_path / "lock")
    assert report["refreshed"] == [0]
    request = recorder.requests[0]
    assert request.full_url == "https://www.codebuddy.cn/v2/plugin/auth/token/refresh"
    assert request.get_method() == "POST"
    assert request.data == b"{}"
    headers = {key.lower(): value for key, value in request.headers.items()}
    assert headers["x-refresh-token"] == "old-refresh-0"
    assert headers["x-auth-refresh-source"] == "plugin"
    assert headers["content-type"] == "application/json"
    assert "authorization" not in headers  # 刷新只用 refresh token


def test_successful_refresh_updates_file_atomically(tmp_path):
    path = tmp_path / "accounts.json"
    accounts = [account(0, access_days=1, refresh_days=25), account(1, access_days=30, refresh_days=60)]
    write(path, accounts)
    recorder = Recorder(
        payload={"data": {"data": {"access_token": "new-a", "refresh_token": "new-r",
                                   "expires_in": 3600, "refresh_expires_in": 7200}}}
    )
    wbr.run(accounts_path=path, now_ms=NOW, opener=recorder, notifier=lambda *a: None,
            lock_path=tmp_path / "lock")
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after[0]["access_token"] == "new-a"
    assert after[0]["refresh_token"] == "new-r"
    assert abs(after[0]["expiresAt"] - (NOW + 3600_000)) < 2000
    assert abs(after[0]["refreshExpiresAt"] - (NOW + 7200_000)) < 2000
    assert after[1] == accounts[1]  # 健康的号一个字节都不动
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob("accounts.json.*.tmp"))


def test_payload_accepts_both_envelopes():
    flat = {"data": {"access_token": "a", "refresh_token": "r"}}
    deep = {"data": {"data": {"access_token": "a", "refresh_token": "r"}}}
    assert wbr._payload(flat)["access_token"] == "a"
    assert wbr._payload(deep)["access_token"] == "a"
    assert wbr._payload({"access_token": "a"})["access_token"] == "a"
    assert wbr._payload({"unexpected": 1}) == {}


def test_refresh_failure_notifies_by_index_only_and_keeps_tokens(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25)])
    before = path.read_bytes()
    notes = []
    recorder = Recorder(error=urllib.error.URLError("boom"))
    report = wbr.run(accounts_path=path, now_ms=NOW, opener=recorder,
                     notifier=lambda text, subject: notes.append((text, subject)),
                     lock_path=tmp_path / "lock")
    assert report["refreshed"] == []
    assert report["failed"] and report["failed"][0]["index"] == 0
    assert path.read_bytes() == before
    assert notes, "刷新失败必须发通知"
    text = notes[0][0]
    assert "第 1 个号" in text
    assert "old-access-0" not in text and "old-refresh-0" not in text


def test_http_error_body_is_reported_without_tokens(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25)])

    def opener(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, 401, "Unauthorized", {}, None
        )

    notes = []
    report = wbr.run(accounts_path=path, now_ms=NOW, opener=opener,
                     notifier=lambda text, subject: notes.append(text),
                     lock_path=tmp_path / "lock")
    assert report["failed"][0]["error"].startswith("http_401")
    assert "old-refresh-0" not in json.dumps(report)


def test_expiring_refresh_token_warns_even_without_network(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=30, refresh_days=60),
                 account(1, access_days=30, refresh_days=5, refresh_token=False)])
    notes = []
    report = wbr.run(accounts_path=path, now_ms=NOW, opener=Recorder(),
                     notifier=lambda text, subject: notes.append(text),
                     lock_path=tmp_path / "lock")
    assert report["refreshed"] == []
    assert report["failed"][0]["error"] == "no_refresh_token"
    joined = "\n".join(notes)
    assert "第 2 个号" in joined
    assert "天" in joined
    assert "old-access-1" not in joined


def test_healthy_accounts_do_nothing(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=30, refresh_days=60)])
    before = path.read_bytes()
    notes = []
    recorder = Recorder(payload={"data": {"data": {}}})
    report = wbr.run(accounts_path=path, now_ms=NOW, opener=recorder,
                     notifier=lambda text, subject: notes.append(text),
                     lock_path=tmp_path / "lock")
    assert report["refreshed"] == [] and report["failed"] == []
    assert recorder.requests == []
    assert notes == []
    assert path.read_bytes() == before


def test_missing_refresh_token_does_not_call_network(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25, refresh_token=False)])
    recorder = Recorder(payload={"data": {"data": {}}})
    report = wbr.run(accounts_path=path, now_ms=NOW, opener=recorder,
                     notifier=lambda *a: None, lock_path=tmp_path / "lock")
    assert report["failed"][0]["error"] == "no_refresh_token"
    assert recorder.requests == []


def test_missing_access_token_in_response_keeps_old_tokens(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25)])
    before = path.read_bytes()
    report = wbr.run(accounts_path=path, now_ms=NOW,
                     opener=Recorder(payload={"data": {"data": {"refresh_token": "new-r"}}}),
                     notifier=lambda *a: None, lock_path=tmp_path / "lock")
    assert report["failed"][0]["error"] == "missing_access_token"
    assert path.read_bytes() == before


def test_cli_dry_run_prints_verdicts(tmp_path, capsys):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25)])
    assert wbr.main(["--accounts", str(path), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "第 1 个号" in out and "需要刷新" in out and "dry-run" in out
    assert "old-access-0" not in out


# ── 红队 r1 修复：失败响应正文不许把令牌带进报告/邮件 ─────────────────────────


def _http_error(url, code, body):
    import io

    return urllib.error.HTTPError(url, code, "Unauthorized", {}, io.BytesIO(body))


def test_http_error_body_echoing_tokens_is_scrubbed(tmp_path):
    accounts = [account(0, access_days=1, refresh_days=25), account(1, access_days=1, refresh_days=25)]
    path = tmp_path / "accounts.json"
    write(path, accounts)
    body = json.dumps(
        {
            "code": 401,
            "message": "token expired: old-refresh-0",
            "echo": "old-access-0 old-refresh-1 Bearer old-access-1",
            "trace": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b",
        }
    ).encode("utf-8")

    def opener(request, timeout):
        raise _http_error(request.full_url, 401, body)

    notes = []
    report = wbr.run(
        accounts_path=path,
        now_ms=NOW,
        opener=opener,
        notifier=lambda text, subject: notes.append(text),
        lock_path=tmp_path / "lock",
    )
    dumped = json.dumps(report, ensure_ascii=False)
    joined = "\n".join(notes)
    # 负控：正文里确实有令牌（否则这条测不出东西）
    assert b"old-refresh-0" in body and b"old-access-1" in body
    assert notes, "刷新失败必须发通知"
    for token in ("old-access-0", "old-refresh-0", "old-refresh-1", "old-access-1"):
        assert token not in dumped, f"令牌 {token!r} 漏进报告"
        assert token not in joined, f"令牌 {token!r} 漏进邮件"
    # 白名单之外的字段整段丢弃，不是截断后保留
    assert "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b" not in dumped
    assert "echo" not in report["failed"][0]["error"]


def test_http_error_detail_keeps_only_whitelisted_diagnostics(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25)])
    body = json.dumps({"code": 14018, "message": "quota exceeded", "trace": "secret-blob-xyz"}).encode()

    def opener(request, timeout):
        raise _http_error(request.full_url, 500, body)

    report = wbr.run(
        accounts_path=path,
        now_ms=NOW,
        opener=opener,
        notifier=lambda *a: None,
        lock_path=tmp_path / "lock",
    )
    error = report["failed"][0]["error"]
    assert error.startswith("http_500")
    assert "14018" in error and "quota exceeded" in error
    assert "secret-blob-xyz" not in error


def test_non_json_error_body_is_dropped_entirely():
    raw = 'Internal error, header X-Refresh-Token: old-refresh-0 and Bearer abcdefghijklmnop'
    assert wbr._safe_detail(raw, ["old-refresh-0"]) == ""
    assert "old-refresh-0" not in wbr._safe_detail('{"code": 500, "message": "old-refresh-0"}', ["old-refresh-0"])


def test_notify_redacts_before_sending():
    seen = []
    wbr.notify("第 1 个号失败：tok-secret-value", notifier=lambda text, subject: seen.append(text),
               secrets=["tok-secret-value"])
    assert seen and "tok-secret-value" not in seen[0]
    assert "[REDACTED]" in seen[0]
# ── 红队 r2 high：续期成功后立即落盘，不留「已轮换但没写回」的窗口 ───────────────


def _fresh(index, access="new-a", refresh="new-r"):
    return {"data": {"data": {"access_token": "%s-%d" % (access, index),
                              "refresh_token": "%s-%d" % (refresh, index),
                              "expires_in": 3600, "refresh_expires_in": 7200}}}


def test_first_account_is_persisted_before_the_second_is_refreshed(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25),
                 account(1, access_days=1, refresh_days=25)])
    seen = {}
    calls = {"n": 0}

    def opener(request, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return Response(_fresh(0))
        # 轮到第二个号时，第一个号的新令牌必须已经落盘
        seen["accounts"] = json.loads(path.read_text(encoding="utf-8"))
        raise urllib.error.URLError("boom")

    report = wbr.run(accounts_path=path, now_ms=NOW, opener=opener,
                     notifier=lambda *a: None, lock_path=tmp_path / "lock")
    assert seen["accounts"][0]["access_token"] == "new-a-0"
    assert seen["accounts"][0]["refresh_token"] == "new-r-0"
    assert report["refreshed"] == [0]
    assert report["failed"][0]["index"] == 1


def test_interrupted_run_keeps_the_rotated_token_on_disk(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25),
                 account(1, access_days=1, refresh_days=25)])
    calls = {"n": 0}

    def opener(request, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return Response(_fresh(0))
        raise KeyboardInterrupt  # 进程被打断（systemd TimeoutStartSec / Ctrl-C）

    with pytest.raises(KeyboardInterrupt):
        wbr.run(accounts_path=path, now_ms=NOW, opener=opener,
                notifier=lambda *a: None, lock_path=tmp_path / "lock")
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after[0]["access_token"] == "new-a-0"
    assert after[0]["refresh_token"] == "new-r-0"
    assert after[1]["refresh_token"] == "old-refresh-1"  # 没被碰过的号原样


def test_persist_failure_alerts_and_stops_further_refreshes(tmp_path, monkeypatch):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25),
                 account(1, access_days=1, refresh_days=25)])
    notes = []
    requests = {"n": 0}

    def opener(request, timeout):
        requests["n"] += 1
        return Response(_fresh(requests["n"] - 1))

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(wbr, "write_accounts", boom)
    report = wbr.run(accounts_path=path, now_ms=NOW, opener=opener,
                     notifier=lambda text, subject: notes.append(text),
                     lock_path=tmp_path / "lock")
    assert report["aborted"]["index"] == 0
    assert "persist_OSError" in report["aborted"]["error"]
    assert report["refreshed"] == [0]
    assert requests["n"] == 1, "落盘失败后不许再轮换下一个号"
    assert notes and "写回账号库失败" in notes[0]


def test_persist_merges_manual_edits_instead_of_overwriting_them(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25),
                 account(1, access_days=30, refresh_days=60)])
    calls = {"n": 0}

    def opener(request, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            # 刷新第 0 号期间，外部（人工）改了第 1 号的昵称
            current = json.loads(path.read_text(encoding="utf-8"))
            current[1]["nickname"] = "手工改的"
            write(path, current)
        return Response(_fresh(0))

    wbr.run(accounts_path=path, now_ms=NOW, opener=opener,
            notifier=lambda *a: None, lock_path=tmp_path / "lock")
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after[0]["access_token"] == "new-a-0"
    assert after[1]["nickname"] == "手工改的", "写回只许替换本次刷新的号"


def test_write_accounts_fsyncs_the_directory(tmp_path, monkeypatch):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25)])
    seen = []
    real = wbr.fsync_dir

    def spy(target, **kwargs):
        seen.append((str(target), kwargs.get("strict")))
        return real(target, **kwargs)

    monkeypatch.setattr(wbr, "fsync_dir", spy)
    wbr.write_accounts(path, json.loads(path.read_text(encoding="utf-8")))
    assert seen and seen[0][0] == str(tmp_path)
    assert seen[0][1] is True, "账号库目录必须严格 fsync，失败要抛"


def test_persist_refuses_to_write_the_wrong_account(tmp_path):
    path = tmp_path / "accounts.json"
    write(path, [account(0, access_days=1, refresh_days=25)])
    with pytest.raises(wbr.RefreshError) as excinfo:
        wbr.persist_refreshed(path, 0, {"id": "acct-9", "access_token": "x"})
    assert "accounts_entry_missing" in str(excinfo.value)
    # 负控：同一个号找得到时写回成功
    refreshed = wbr.persist_refreshed(path, 0, {"id": "acct-0", "access_token": "ok"})
    assert refreshed[0]["access_token"] == "ok"


# ── 红队 r2 medium：先脱敏再截断（截断不能把令牌切成查不出来的碎片） ────────────


def _hex_token(length=80):
    return ("0123456789abcdef" * 8)[:length]


def test_long_lowercase_hex_token_cut_by_truncation_does_not_leak(tmp_path):
    token = _hex_token()
    path = tmp_path / "accounts.json"
    accounts = [account(0, access_days=1, refresh_days=25)]
    accounts[0]["refresh_token"] = token
    write(path, accounts)
    # 前缀 100 个字符 + 令牌：旧实现先截到 120 再脱敏，会留下 20 个令牌字符
    body = json.dumps({"code": 401, "message": "x" * 100 + token}).encode("utf-8")

    def opener(request, timeout):
        raise _http_error(request.full_url, 401, body)

    notes = []
    report = wbr.run(accounts_path=path, now_ms=NOW, opener=opener,
                     notifier=lambda text, subject: notes.append(text),
                     lock_path=tmp_path / "lock")
    dumped = json.dumps(report, ensure_ascii=False) + "\n".join(notes)
    assert b"x" * 100 in body  # 负控：正文确实长到这地步，截断一定发生在令牌中间
    assert not any(token[i:i + 12] in dumped for i in range(len(token) - 11))
    assert "x" * 20 in dumped, "诊断正文本身还要能看见（不是把整条消息都扔了）"


def test_url_encoded_token_is_scrubbed():
    token = "a+b/c=d&e"
    encoded = urllib.parse.quote(token, safe="")
    assert encoded != token
    out = wbr._safe_detail(json.dumps({"message": "token=" + encoded}), [token])
    assert encoded not in out and token not in out
    # 负控：不给令牌时同一段原样留着
    assert encoded in wbr._safe_detail(json.dumps({"message": "token=" + encoded}), [])


def test_short_fragments_are_not_over_redacted():
    token = _hex_token(40)
    text = "code abcdefghij short"
    assert wbr._safe_reason(text, [token]) == text
