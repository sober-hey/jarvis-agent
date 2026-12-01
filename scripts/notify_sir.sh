#!/bin/bash
if [ "$(uname -s)" = "Darwin" ]; then
  printf '%s\n' "unsupported on macOS: requires Linux deployment/maintenance; use local supervisor" >&2
  exit 78
fi
# JARVIS 发给 Sir 的一封邮件（2026-10-28 Sir 令：通信窗口改为邮件，不再用 iMessage）。
# 用法：notify_sir.sh "正文" ["主题"]；正文末尾自动加落款 JARVIS。root 或 jarvis 用户都可调。
set -u
body=${1:?正文}
subject=${2:-}
text=$(printf '%s\n\nJARVIS\n' "$body")
PY=/opt/jarvis/packaging/runtime/engine-venv/bin/python3
if [ "$(id -u)" = 0 ]; then
  exec runuser -u jarvis -- "$PY" -B /opt/jarvis/packaging/smtp_notify.py "$text" ${subject:+"$subject"}
fi
exec "$PY" -B /opt/jarvis/packaging/smtp_notify.py "$text" ${subject:+"$subject"}
