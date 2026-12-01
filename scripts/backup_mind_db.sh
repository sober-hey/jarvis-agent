#!/bin/sh
# ENG-008 (AUDIT_COWORK_20261023): this used to be the whole implementation
# (mind.db only, default-umask 0644/0755 output, `sha256sum` which does not
# exist on macOS -- so on the current production host it exited 1 right after
# a successful backup and the retention cleanup below it never ran). The real
# implementation is now scripts/backup_data.py (every *.db under the data
# root, 0700/0600 output, manifest + integrity_check, age-based retention,
# portable hashlib). This file is kept only so existing launchd/cron/systemd
# timers that call `backup_mind_db.sh [DEST]` keep working unchanged.
#
# Note one behavior change: JARVIS_BACKUP_KEEP used to be a backup *count*
# (`tail -n +$((KEEP+1))`); scripts/backup_data.py treats it as a day count
# (age-based retention, like the rest of the tool). See deploy/README.md.
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"
exec python3 -B "$DIR/backup_data.py" backup "$@"
