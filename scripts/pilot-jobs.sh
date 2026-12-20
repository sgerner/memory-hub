#!/usr/bin/env bash
# A single invocation is bounded. Cron retries use the persisted cursor.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
export HUB_HOME=${HUB_HOME:-"$HOME/.local/share/personal-hub"}
case "${1:-}" in
    events)
        if [[ -n "${HUB_AGENT_TOKEN:-}" ]]; then
            export HUB_AGENT_TOKEN
        fi
        if [[ -n "${HUB_AGENT_URL:-}" ]]; then
            export HUB_AGENT_URL
        fi
        if [[ -n "${HUB_STATUS_DIR:-}" ]]; then
            export HUB_STATUS_DIR
        else
            status_dir=$(python3 -B -c '
import os, pathlib
values = {}
env_path = pathlib.Path(".env")
if env_path.is_file() and not env_path.is_symlink():
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, val = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if key not in ("HUB_STATUS_DIR", "MEMORY_DATA_DIR"):
            continue
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("\"", "\x27"):
            val = val[1:-1]
        if val:
            values[key] = val
if values.get("HUB_STATUS_DIR"):
    print(os.path.expanduser(values["HUB_STATUS_DIR"]))
else:
    data_dir = os.environ.get("MEMORY_DATA_DIR", "").strip() or values.get("MEMORY_DATA_DIR", "")
    if data_dir:
        print(os.path.join(os.path.expanduser(data_dir), "status"))
' 2>/dev/null || true)
            if [[ -n "$status_dir" ]]; then
                export HUB_STATUS_DIR="$status_dir"
            fi
        fi
        pump=(python3 -B scripts/hub-pump.py --history-batches 3 --limit 100)
        if [[ ! -f "$HUB_HOME/proactive.enabled" || -L "$HUB_HOME/proactive.enabled" ]]; then
            exec "${pump[@]}"
        fi
        if "${pump[@]}"; then
            exec python3 -B scripts/hub-proactive.py
        else
            result=$?
            python3 -B scripts/hub-proactive.py --pump-failed --no-drafts || true
            exit "$result"
        fi
        ;;
    headers)
        exec 9>"$HUB_HOME/.repair.lock"
        flock -n 9 || exit 0
        [[ ! -f "$HUB_HOME/headers.done" ]] || exit 0
        result=$(docker exec email-worker python backfill_thread_headers.py --apply --resume --limit 250 2>>"$HUB_HOME/header-errors.log" | tail -1)
        printf '%s %s\n' "$(date -u +%FT%TZ)" "$result"
        python3 -c 'import json,sys,pathlib
stats=json.loads(sys.argv[1])
if stats.get("errors") != 0: sys.exit(1)
if not stats["eligible"] and not stats.get("pending"): pathlib.Path(sys.argv[2]).touch()' "$result" "$HUB_HOME/headers.done"
        ;;
    *) echo "Expected events or headers" >&2; exit 2;;
esac
