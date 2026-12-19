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
