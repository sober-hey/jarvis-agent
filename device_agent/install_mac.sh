#!/bin/sh
# Install (or remove) the SSH entry for the device-side JARVIS agent.
#
# Writes ONLY two places:
#   ~/.jarvis-device-agent/     (agent copy, config.json, jobs/)
#   ~/.ssh/authorized_keys      (exactly one restricted line)
#
# It does NOT write ~/.jarvis-device-agent/codex-verified.json: that record
# only exists after the real-codex checks in docs/runbooks/DEVICE_AGENT_BRIDGE.md
# are done by hand, and until then the agent refuses every run.
#
# No sudo, no launchd/systemd unit, no other key lines touched. Idempotent:
# a second run finds its own line and changes nothing.
#
# Usage:
#   ./install_mac.sh <public-key-file> [--python /usr/bin/python3] [--from 100.101.248.77]
#   ./install_mac.sh --uninstall
set -eu

FROM_ADDR="100.101.248.77"
PYTHON="/usr/bin/python3"
KEYFILE=""
MODE="install"
HERE=$(cd "$(dirname "$0")" && pwd)

usage() {
    cat <<'EOF'
Usage: install_mac.sh <public-key-file> [options]
       install_mac.sh --uninstall

Options:
  --python PATH   Interpreter used by the forced command (default /usr/bin/python3)
  --from ADDR     Source address restriction (default 100.101.248.77)
  --uninstall     Remove this agent's authorized_keys line and installed copy
  -h, --help      Show this help
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --uninstall) MODE="uninstall"; shift ;;
        --python)
            [ $# -ge 2 ] || { echo "missing value for --python" >&2; exit 2; }
            PYTHON="$2"; shift 2 ;;
        --from)
            [ $# -ge 2 ] || { echo "missing value for --from" >&2; exit 2; }
            FROM_ADDR="$2"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        --*) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
        *)
            if [ -n "$KEYFILE" ]; then
                echo "only one public key file is accepted" >&2; exit 2
            fi
            KEYFILE="$1"; shift ;;
    esac
done

: "${HOME:?HOME must be set}"
DEST="$HOME/.jarvis-device-agent"
AGENT_SRC="$HERE/jarvis_device_agent.py"
AGENT_DST="$DEST/jarvis_device_agent.py"
AUTH_DIR="$HOME/.ssh"
AUTH="$AUTH_DIR/authorized_keys"

case "$HOME" in
    *'"'*) echo "HOME must not contain a double quote" >&2; exit 2 ;;
    *'
'*) echo "HOME must not contain a newline" >&2; exit 2 ;;
esac
case "$DEST" in
    *'"'*) echo "install path must not contain a double quote" >&2; exit 2 ;;
esac

# The forced command is a shell string inside authorized_keys; the destination
# has no spaces (HOME with spaces is rejected by ssh itself), so plain
# concatenation stays unambiguous.
FORCED_CMD="$PYTHON $AGENT_DST"
MARKER="command=\"$FORCED_CMD\""

write_default_config() {
    [ -f "$DEST/config.json" ] && return 0
    umask 077
    cat > "$DEST/config.json" <<EOF
{
  "engine": "claude",
  "model": null,
  "allowed_workdirs": ["$HOME/我的包装库"],
  "extra_path": ["/usr/local/bin", "/opt/homebrew/bin"],
  "max_job_seconds": 1800,
  "max_tail_chars": 4000,
  "max_turns": 40
}
EOF
    chmod 600 "$DEST/config.json"
    echo "wrote $DEST/config.json"
}

install_agent() {
    [ -f "$AGENT_SRC" ] || { echo "missing $AGENT_SRC" >&2; exit 1; }
    [ -n "$KEYFILE" ] || { echo "a public key file is required" >&2; usage >&2; exit 2; }
    [ -f "$KEYFILE" ] || { echo "no such public key file: $KEYFILE" >&2; exit 1; }

    umask 077
    mkdir -p "$DEST/jobs"
    chmod 700 "$DEST" "$DEST/jobs"
    write_default_config

    cp "$AGENT_SRC" "$AGENT_DST"
    chmod 700 "$AGENT_DST"

    KEY_LINE=$(tr -d '\r' < "$KEYFILE" | sed -n '/^[^#[:space:]]/p' | head -n 1)
    [ -n "$KEY_LINE" ] || { echo "public key file has no key line: $KEYFILE" >&2; exit 1; }
    case "$KEY_LINE" in
        ssh-*|ecdsa-*|sk-ssh-*|sk-ecdsa-*) : ;;
        *) echo "not an SSH public key line: $KEYFILE" >&2; exit 1 ;;
    esac

    mkdir -p "$AUTH_DIR"
    chmod 700 "$AUTH_DIR"
    [ -f "$AUTH" ] || : >> "$AUTH"
    chmod 600 "$AUTH"

    if grep -Fq "$MARKER" "$AUTH"; then
        wanted=$(printf 'restrict,%s,from="%s" %s' "$MARKER" "$FROM_ADDR" "$KEY_LINE")
        if grep -Fxq "$wanted" "$AUTH"; then
            echo "authorized_keys already contains this agent's entry; nothing to change"
            echo "agent: $AGENT_DST"
            return 0
        fi
        # Same forced command, different key (or from=): replace only our line,
        # leave every other line byte-identical and in place.
        tmp="$AUTH.jarvis-device-agent.$$"
        grep -Fv "$MARKER" "$AUTH" > "$tmp" || true
        cat "$tmp" > "$AUTH"
        rm -f "$tmp"
        replaced=" (replaced the previous key line)"
    else
        replaced=""
    fi

    # Keep the file newline-terminated without touching existing bytes.
    if [ -s "$AUTH" ] && [ "$(tail -c 1 "$AUTH" | wc -l | tr -d ' ')" -eq 0 ]; then
        printf '\n' >> "$AUTH"
    fi
    printf 'restrict,%s,from="%s" %s\n' "$MARKER" "$FROM_ADDR" "$KEY_LINE" >> "$AUTH"
    chmod 600 "$AUTH"

    wanted=$(printf 'restrict,%s,from="%s" %s' "$MARKER" "$FROM_ADDR" "$KEY_LINE")
    if ! grep -Fxq "$wanted" "$AUTH"; then
        echo "failed to add the authorized_keys entry" >&2
        exit 1
    fi
    echo "installed: $AGENT_DST"
    echo "authorized_keys: wrote one restricted line${replaced} (from=$FROM_ADDR)"
}

uninstall_agent() {
    if [ -f "$AUTH" ] && grep -Fq "$MARKER" "$AUTH"; then
        tmp="$AUTH.jarvis-device-agent.$$"
        grep -Fv "$MARKER" "$AUTH" > "$tmp" || true
        cat "$tmp" > "$AUTH"
        rm -f "$tmp"
        chmod 600 "$AUTH"
        echo "authorized_keys: removed this agent's line"
    else
        echo "authorized_keys: nothing to remove"
    fi
    if [ -f "$AGENT_DST" ]; then
        rm -f "$AGENT_DST"
        echo "removed $AGENT_DST"
    fi
    if [ -d "$DEST" ]; then
        echo "kept $DEST (config.json and job records) -- delete it manually if unwanted"
    fi
}

case "$MODE" in
    install) install_agent ;;
    uninstall) uninstall_agent ;;
esac
