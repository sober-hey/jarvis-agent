#!/opt/jarvis/.venv/bin/python3
"""JARVIS 出站通知：邮件通道（服务器上唯一可用的主动联系通道）。

用法：
    jarvis-notify "正文" ["主题"]
    printf '长正文' | jarvis-notify - "主题"

配置：/etc/jarvis/smtp.env（0600，属主 jarvis），键：
    SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASS / MAIL_FROM / MAIL_TO

设计约束（与 outreach.py 一致）：
- 只做「发」这一件事，不读收件箱，不建队列，不重试到死（最多 2 次，指数退避）。
- 失败把原因写到 stderr 并以非 0 退出，不吞掉。
- 正文长度上限 100KB，防止误把整库倒进邮件。
"""
from __future__ import annotations

try:
    from site_paths import site_path as _site_path
except ImportError:
    from packaging.site_paths import site_path as _site_path

import os
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage
from pathlib import Path

CONFIG = Path(os.environ.get("JARVIS_SMTP_ENV", _site_path("/etc/jarvis/smtp.env")))
MAX_BODY = 100 * 1024


def load_config(path: Path = CONFIG) -> dict[str, str]:
    if not path.is_file():
        raise SystemExit(f"缺少 SMTP 配置：{path}")
    data: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        data[key.strip()] = value.strip()
    for key in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASS", "MAIL_FROM", "MAIL_TO"):
        if not data.get(key):
            raise SystemExit(f"SMTP 配置缺 {key}")
    return data


def build(body: str, subject: str, cfg: dict[str, str]) -> EmailMessage:
    mail = EmailMessage()
    mail["From"] = cfg["MAIL_FROM"]
    mail["To"] = cfg["MAIL_TO"]
    mail["Subject"] = subject
    mail["X-JARVIS-Channel"] = "email"
    mail.set_content(body)
    return mail


def send(mail: EmailMessage, cfg: dict[str, str], attempts: int = 2) -> None:
    context = ssl.create_default_context()
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with smtplib.SMTP_SSL(cfg["SMTP_HOST"], int(cfg["SMTP_PORT"]), context=context, timeout=30) as smtp:
                smtp.login(cfg["SMTP_USER"], cfg["SMTP_PASS"])
                smtp.send_message(mail)
            return
        except Exception as exc:  # noqa: BLE001 - 逐类记录，不吞
            last = exc
            if attempt < attempts:
                time.sleep(2 ** attempt)
    raise SystemExit(f"SMTP 发送失败：{type(last).__name__}: {last}")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        raise SystemExit(__doc__)
    body = argv[1]
    if body == "-":
        body = sys.stdin.read()
    body = body.strip()
    if not body:
        raise SystemExit("正文为空，不发送")
    if len(body.encode()) > MAX_BODY:
        raise SystemExit(f"正文超过 {MAX_BODY} 字节，拒绝发送")
    subject = argv[2] if len(argv) > 2 else body.splitlines()[0][:40]
    cfg = load_config()
    send(build(body, subject, cfg), cfg)
    print(f"sent to {cfg['MAIL_TO']} via {cfg['SMTP_HOST']}")
    return 0


def self_evaluate() -> dict[str, object]:
    return {
        "module": "smtp_notify",
        "domain": "outbound SMTP mail notification helper (ops alerts, manual messages)",
        "current_version": "smtplib SMTP_SSL with a required config file and a 100 KiB body cap",
        "available": True,
        "known_limitations": [
            "No product code path calls it yet: it is only reachable as a CLI, so nothing proves delivery end to end.",
            "Credential handling trusts the config file; there is no retry, queue or bounce handling.",
        ],
    }


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
