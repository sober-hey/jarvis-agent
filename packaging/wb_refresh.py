"""WorkBuddy 令牌续期：服务器上不依赖 Mac 的 workbuddy-switch。

接口来源（只读源码定位，不运行、不改任何 Mac 账号文件）：
- 刷新请求的形状来自 CodeBuddy 官方 CLI 的账号级认证实现
  ``@tencent-ai/codebuddy-code@2.161.4`` 的
  ``dist-server/codebuddy.js`` / ``dist/codebuddy.js``：
  ``AccountScopedExternalLinkAuthenticationProvider.refreshSession`` 发
  ``POST /v2${prefixPath}/auth/token/refresh``，头带
  ``X-Refresh-Token: <refresh_token>`` 与 ``X-Auth-Refresh-Source: plugin``，
  body 为 ``{}``，从响应 ``data.data`` 取新的 access/refresh 令牌。
  国内版产品的 ``prefixPath`` 是 ``plugin``、域名是 ``www.codebuddy.cn``。
- workbuddy-switch 的 npm 包本体只是一层壳（``bin/workbuddy-switch.js`` 调
  ``node_modules/workbuddy-switch-darwin-arm64/bin/wb-switch-darwin-arm64``），
  里面同样出现 ``https://www.codebuddy.cn`` + ``/v2/plugin`` +
  ``X-Refresh-Token`` + ``X-Auth-Refresh-Source``，与本模块用的接口一致。

阈值：access 剩余 < 7 天、或 refresh 剩余 < 20 天就刷新；refresh 剩余 < 10 天
或刷新失败时给 Sir 发邮件（只写第几个号，不写任何令牌）。**每个号刷新成功后立即**
原子写回（文件锁内重读 → 只替换该号 → fsync 文件与目录 → ``os.replace``），不等
循环结束：服务端已经把 refresh token 轮换了，新值只留在内存里就等于随时会丢。
写回失败立即告警并停止后续刷新，绝不让更多号被轮换掉却落不了盘。
"""

from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from wb_pool import AccountPoolError, account_secrets, fsync_dir, load_accounts, redact

ACCOUNTS_PATH = Path(os.environ.get("JARVIS_WB_ACCOUNTS", _site_path("/etc/jarvis/wb-accounts.json")))
LOCK_PATH = Path(
    os.environ.get("JARVIS_WB_REFRESH_LOCK", _site_path("/var/lib/jarvis/loop-data/company/wb-refresh.lock"))
)
NOTIFY_BIN = os.environ.get("JARVIS_WB_NOTIFY", "/usr/local/bin/jarvis-notify")
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
DEFAULT_DOMAIN = "www.codebuddy.cn"
ACCESS_REFRESH_DAYS = 7.0
REFRESH_REFRESH_DAYS = 20.0
REFRESH_WARN_DAYS = 10.0
DAY_MS = 86_400_000
USER_AGENT = "jarvis-wb-refresh/1.0"
# 失败正文里允许保留的诊断字段（白名单，别的原样丢弃）。
_DETAIL_KEYS = ("code", "errorcode", "error_code", "message", "msg", "error", "errmsg")

Opener = Callable[[urllib.request.Request, float], Any]
Notifier = Callable[[str, str], None]


class RefreshError(RuntimeError):
    """一次刷新失败；消息里不允许出现令牌。"""


def _now_ms() -> int:
    return int(time.time() * 1000)


def read_accounts(path: Path | str | None = None) -> list[dict[str, Any]]:
    """账号文件契约只定义一次（wb_pool.load_accounts），这里只把错误换成续期语境。"""
    try:
        return load_accounts(path or ACCOUNTS_PATH)
    except (AccountPoolError, OSError, ValueError) as exc:
        raise RefreshError(str(exc)[:200]) from None


def plan(accounts: list[dict[str, Any]], now_ms: int | None = None) -> list[dict[str, Any]]:
    """逐号判断：要不要刷新、为什么、离过期还有几天。不联网、不写文件。"""
    now = _now_ms() if now_ms is None else int(now_ms)
    decisions = []
    for index, account in enumerate(accounts):
        access_days = (float(account.get("expiresAt") or 0) - now) / DAY_MS
        refresh_days = (float(account.get("refreshExpiresAt") or 0) - now) / DAY_MS
        reasons = []
        if access_days < ACCESS_REFRESH_DAYS:
            reasons.append("access")
        if refresh_days < REFRESH_REFRESH_DAYS:
            reasons.append("refresh")
        decisions.append(
            {
                "index": index,
                "needs_refresh": bool(reasons),
                "reasons": reasons,
                "access_days": round(access_days, 1),
                "refresh_days": round(refresh_days, 1),
                "expiring_soon": refresh_days < REFRESH_WARN_DAYS,
                "has_refresh_token": bool(account.get("refresh_token")),
            }
        )
    return decisions


#: Hosts allowed to receive the refresh token. The account record's ``domain``
#: field is writable data, so it must not be able to redirect a credential to an
#: arbitrary (or plain-http) host.
TRUSTED_DOMAIN_SUFFIXES = ("codebuddy.cn",)


def _trusted_url(url: str) -> bool:
    """Only https to an approved host, no userinfo, no odd port."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    if parsed.username or parsed.password:
        return False
    if parsed.port not in (None, 443):
        return False
    host = parsed.hostname.lower()
    return any(host == suffix or host.endswith("." + suffix) for suffix in TRUSTED_DOMAIN_SUFFIXES)


def _base_url(domain: str | None) -> str:
    value = (domain or DEFAULT_DOMAIN).strip().rstrip("/")
    if not value:
        value = DEFAULT_DOMAIN
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    return value


def _payload(body: Any) -> dict[str, Any]:
    """响应体 → 令牌数据。兼容 {"data":{...}} 与 {"data":{"data":{...}}}。"""
    if not isinstance(body, dict):
        return {}
    data = body.get("data")
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if isinstance(data, dict):
        return data
    return body if any(key in body for key in ("access_token", "accessToken")) else {}


def _pick(payload: dict[str, Any], *names: str) -> Any:
    for name in names:
        if payload.get(name) not in (None, ""):
            return payload[name]
    return None


def refresh_account(
    account: dict[str, Any],
    *,
    opener: Opener | None = None,
    timeout: float = 30.0,
    secrets: list[str] | None = None,
) -> dict[str, Any]:
    """向官方接口换一对新令牌，返回 {access_token, refresh_token, expires_in, refresh_expires_in}。

    只发 refresh_token；请求与响应里都不打日志。失败时只带状态码和白名单诊断
    字段——服务端回显的正文绝不原样进错误消息（见 ``_safe_detail``）。
    """
    token = str(account.get("refresh_token") or "")
    if not token:
        raise RefreshError("no_refresh_token")
    url = _base_url(str(account.get("domain") or "")) + REFRESH_PATH
    if not _trusted_url(url):
        # Never send a refresh token to a host the account record merely claims:
        # a modified wb-accounts.json would otherwise exfiltrate the credential.
        raise RefreshError("untrusted_domain")
    body = json.dumps({}).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    request.add_header("User-Agent", USER_AGENT)
    request.add_header("X-Refresh-Token", token)
    request.add_header("X-Auth-Refresh-Source", "plugin")
    domain = str(account.get("domain") or "").strip()
    if domain:
        request.add_header("X-Domain", domain.split("://")[-1].rstrip("/"))
    call = opener or (lambda req, t: urllib.request.urlopen(req, timeout=t))
    pool_secrets = list(secrets or [])
    if not pool_secrets:
        pool_secrets = account_secrets([account])
    try:
        response = call(request, timeout)
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = _safe_detail(exc.read().decode("utf-8", "replace"), pool_secrets)
        except Exception:  # noqa: BLE001 - 诊断文本可有可无
            detail = ""
        raise RefreshError(("http_%s %s" % (exc.code, detail)).strip()) from None
    except urllib.error.URLError as exc:
        raise RefreshError("network_%s" % type(exc.reason).__name__) from None
    except TimeoutError:
        raise RefreshError("network_timeout") from None
    except OSError as exc:
        raise RefreshError("network_%s" % type(exc).__name__) from None
    try:
        raw = response.read()
    except Exception as exc:  # noqa: BLE001
        raise RefreshError("read_%s" % type(exc).__name__) from None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RefreshError("invalid_json") from None
    data = _payload(parsed)
    access = _pick(data, "access_token", "accessToken")
    if not access:
        raise RefreshError("missing_access_token")
    return {
        "access_token": str(access),
        "refresh_token": _pick(data, "refresh_token", "refreshToken"),
        "expires_in": _pick(data, "expires_in", "expiresIn"),
        "refresh_expires_in": _pick(data, "refresh_expires_in", "refreshExpiresIn"),
        "token_type": _pick(data, "token_type", "tokenType"),
    }


def _apply(account: dict[str, Any], fresh: dict[str, Any], now_ms: int) -> None:
    account["access_token"] = fresh["access_token"]
    if fresh.get("refresh_token"):
        account["refresh_token"] = str(fresh["refresh_token"])
    expires_in = fresh.get("expires_in")
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        account["expiresAt"] = int(now_ms + float(expires_in) * 1000)
    refresh_expires_in = fresh.get("refresh_expires_in")
    if isinstance(refresh_expires_in, (int, float)) and refresh_expires_in > 0:
        account["refreshExpiresAt"] = int(now_ms + float(refresh_expires_in) * 1000)


def write_accounts(path: Path | str, accounts: list[dict[str, Any]]) -> None:
    """原子写回：同目录临时文件 + fsync 文件与目录 + os.replace，权限 0600。

    目录项也要 fsync：``os.replace`` 只保证替换是原子的，不保证新目录项已经落盘 ——
    掉电后可能回到旧文件（服务端那边却已经把 refresh token 轮换掉了）。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps(accounts, ensure_ascii=False, indent=1)
    handle, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        fsync_dir(target.parent, strict=True)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _locate(current: list[dict[str, Any]], account: dict[str, Any], index: int) -> int:
    """在刚重读的文件里找回「我们刚刷新的那个号」。

    优先按 id/uid 认；找不到或重名就报错 —— 宁可停下来告警，也不能把新令牌
    写到别的号头上。
    """
    for key in ("id", "uid"):
        identity = str(account.get(key) or "")
        if not identity:
            continue
        matches = [i for i, item in enumerate(current) if str(item.get(key) or "") == identity]
        if len(matches) == 1:
            return matches[0]
        raise RefreshError("accounts_entry_missing" if not matches else "accounts_entry_ambiguous")
    if index >= len(current):
        raise RefreshError("accounts_shrunk")
    return index


def persist_refreshed(
    path: Path | str, index: int, account: dict[str, Any]
) -> list[dict[str, Any]]:
    """把刚刷新成功的号立刻写回：文件锁内重读 → 只替换该号 → 原子写回。"""
    current = read_accounts(path)
    current[_locate(current, account, index)] = account
    write_accounts(path, current)
    return current


def _safe_detail(raw: str, secrets: list[str]) -> str:
    """把失败响应正文压成一句不含令牌的诊断。

    白名单取值：只认 ``code``/``message`` 这类标量字段（含 ``error``/``data`` 下
    一跳），其余原文一律丢弃。HTTP 错误正文是最容易被服务端回显令牌的地方，
    所以这里不做「截断后原样保留」。**先脱敏再截断**：反过来会把令牌切成
    半截，完整字面值对不上，片段就漏出去了。
    """
    text = ""
    try:
        parsed = json.loads(raw or "")
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        pieces: list[str] = []
        for container in (parsed, parsed.get("error"), parsed.get("data")):
            if not isinstance(container, dict):
                continue
            for key in _DETAIL_KEYS:
                value = container.get(key)
                if isinstance(value, bool):
                    continue
                if isinstance(value, (int, str)) and str(value).strip():
                    piece = f"{key}={str(value).strip()}"
                    if piece not in pieces:
                        pieces.append(piece)
            if pieces:
                break
        text = " ".join(pieces)
    return redact(text, secrets)[:120]


def _safe_reason(raw: str, secrets: list[str]) -> str:
    """非 HTTP 的失败原因（如 invalid_json）只保留错误类别，不落正文。"""
    return redact(raw or "", secrets)[:80]


def notify(
    text: str,
    subject: str = "JARVIS WorkBuddy 账号续期",
    notifier: Notifier | None = None,
    *,
    secrets: list[str] | None = None,
) -> bool:
    """给 Sir 发一封只带账号序号的邮件；失败不抛出（续期本身要能继续跑）。

    发出去之前统一脱敏：邮件正文是这个模块最容易把服务端回显文本带出去的地方。
    """
    text = redact(text or "", list(secrets or []))
    if notifier is not None:
        try:
            notifier(text, subject)
            return True
        except Exception:  # noqa: BLE001
            return False
    try:
        result = subprocess.run(
            [NOTIFY_BIN, text, subject],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


class _FileLock:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.handle: Any = None

    def __enter__(self) -> "_FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.handle = open(self.path, "a+", encoding="utf-8")
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc: object) -> None:
        if self.handle is not None:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()
            self.handle = None


def run(
    *,
    accounts_path: Path | str | None = None,
    dry_run: bool = False,
    now_ms: int | None = None,
    opener: Opener | None = None,
    notifier: Notifier | None = None,
    timeout: float = 30.0,
    lock_path: Path | str | None = None,
) -> dict[str, Any]:
    """判断 + 刷新 + 原子写回 + 必要时通知。dry_run 只判断，不联网、不写文件。"""
    path = Path(accounts_path or ACCOUNTS_PATH)
    if dry_run:
        accounts = read_accounts(path)
        decisions = plan(accounts, now_ms)
        return {
            "dry_run": True,
            "accounts_path": str(path),
            "decisions": decisions,
            "refreshed": [],
            "failed": [],
            "warned": [d["index"] for d in decisions if d["expiring_soon"]],
        }

    with _FileLock(Path(lock_path or LOCK_PATH)):
        accounts = read_accounts(path)
        pool_secrets = account_secrets(accounts)
        decisions = plan(accounts, now_ms)
        after = now_ms if now_ms is not None else _now_ms()
        refreshed: list[int] = []
        failed: list[dict[str, Any]] = []
        aborted: dict[str, Any] | None = None
        for decision in decisions:
            if not decision["needs_refresh"]:
                continue
            index = decision["index"]
            try:
                fresh = refresh_account(
                    accounts[index], opener=opener, timeout=timeout, secrets=pool_secrets
                )
            except RefreshError as exc:
                # 错误消息在 refresh_account 里已经只留白名单诊断；这里先脱敏再截断。
                failed.append({"index": index, "error": redact(str(exc), pool_secrets)[:200]})
                continue
            _apply(accounts[index], fresh, after)
            refreshed.append(index)
            try:
                # 立刻落盘，不等所有号刷完：服务端已经把 refresh token 轮换了，新值
                # 只在内存里，进程一挂（或下一个号卡住被 systemd 杀掉）就永久丢失，
                # 磁盘上只剩可能已失效的旧令牌。
                accounts = persist_refreshed(path, index, accounts[index])
            except Exception as exc:  # noqa: BLE001 - 落盘失败必须告警并停手
                reason = redact("persist_%s" % type(exc).__name__, pool_secrets)[:200]
                aborted = {"index": index, "error": reason}
                notify(
                    "WorkBuddy 账号池：第 %d 个号续期成功但写回账号库失败（%s），"
                    "已停止后续刷新，请人工处理（新令牌可能已失效，需要重新登录）。"
                    % (index + 1, reason),
                    notifier=notifier,
                    secrets=pool_secrets,
                )
                break
        if aborted is not None:
            return {
                "dry_run": False,
                "accounts_path": str(path),
                "decisions": decisions,
                "refreshed": refreshed,
                "failed": failed,
                "warned": [],
                "aborted": aborted,
            }

    current = plan(accounts, after)
    warned = [d["index"] for d in current if d["expiring_soon"]]
    for item in failed:
        notify(
            "WorkBuddy 账号池：第 %d 个号刷新失败（%s）。令牌未改动，请人工处理。"
            % (item["index"] + 1, item["error"]),
            notifier=notifier,
            secrets=pool_secrets,
        )
    for index in warned:
        days = current[index]["refresh_days"]
        notify(
            "WorkBuddy 账号池：第 %d 个号 refresh 令牌只剩 %.1f 天，请尽快重新登录续期。"
            % (index + 1, days),
            notifier=notifier,
            secrets=pool_secrets,
        )
    return {
        "dry_run": False,
        "accounts_path": str(path),
        "decisions": decisions,
        "refreshed": refreshed,
        "failed": failed,
        "warned": warned,
        "aborted": None,
    }


def self_evaluate() -> dict[str, Any]:
    return {
        "module": "wb_refresh",
        "domain": "WorkBuddy CodeBuddy OAuth refresh token renewal notification",
        "current_version": "Threshold-driven refresh via /v2/plugin/auth/token/refresh, per-account immediate atomic write-back (re-read under the refresh lock, replace only that account, fsync file and directory) with email alert",
        "known_limitations": [
            "The refresh endpoint/shape comes from reading the official CodeBuddy CLI source; it has not been exercised with a live rotation in this delivery (dry-run only), so a server-side contract change would surface as a failed refresh plus an email.",
            "Refreshing here and also on the Mac (workbuddy-switch) can make the two copies diverge; assume the server copy is authoritative once this timer is enabled.",
            "Notification is a single best-effort email; there is no retry queue.",
        ],
        "improvement_directions": [
            "Record a refresh audit trail (timestamps and outcomes only) for the console.",
            "Verify one real rotation during a maintenance window and pin the observed response shape as a regression test.",
        ],
        "last_evaluated_at": datetime.now(UTC).isoformat(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="WorkBuddy 账号令牌续期（默认读 /etc/jarvis/wb-accounts.json）")
    parser.add_argument("--accounts", default=str(ACCOUNTS_PATH), help="账号文件路径")
    parser.add_argument("--dry-run", action="store_true", help="只判断不刷新（不联网、不写文件）")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--timeout", type=float, default=30.0, help="单号刷新超时秒")
    args = parser.parse_args(argv)
    report = run(accounts_path=args.accounts, dry_run=args.dry_run, timeout=args.timeout)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    for decision in report["decisions"]:
        print(
            "第 %d 个号：access %.1f 天 / refresh %.1f 天 → %s%s"
            % (
                decision["index"] + 1,
                decision["access_days"],
                decision["refresh_days"],
                "需要刷新" if decision["needs_refresh"] else "无需刷新",
                ("（原因：%s）" % ",".join(decision["reasons"])) if decision["reasons"] else "",
            )
        )
    if report["dry_run"]:
        print("dry-run：未联网、未写文件。")
    else:
        print("已刷新：%s；失败：%d；预警：%s" % (report["refreshed"] or "无", len(report["failed"]), report["warned"] or "无"))
        if report.get("aborted"):
            print("写回账号库失败，已停止：第 %d 个号（%s）" % (report["aborted"]["index"] + 1, report["aborted"]["error"]))
    return 0 if not report["failed"] and not report.get("aborted") else 1


if __name__ == "__main__":
    sys.exit(main())
