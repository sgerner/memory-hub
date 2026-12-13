#!/bin/sh
set -eu

if ! command -v git >/dev/null 2>&1; then
  apk add --no-cache git >/dev/null
fi

repo_dir="${MEMORY_HUB_REPO_DIR:-/app}"
data_dir="${MEMORY_HUB_DATA_DIR:-/app/data/memory-hub}"
status_path="${MEMORY_HUB_UPDATER_STATUS_PATH:-$data_dir/status/updater.json}"
pending_rebuild_path="${MEMORY_HUB_UPDATER_PENDING_PATH:-$(dirname "$status_path")/.updater-pending-rebuild}"

cd "$repo_dir"

branch="${MEMORY_HUB_UPDATE_BRANCH:-main}"
interval="${MEMORY_HUB_UPDATE_INTERVAL_SECONDS:-900}"
configured_targets="${MEMORY_HUB_UPDATE_SERVICES:-}"
profiles="${MEMORY_HUB_UPDATE_PROFILES:-local-backend local-db local-ollama}"
repo_url="${MEMORY_HUB_UPDATE_REPO_URL:-https://github.com/sgerner/memory-hub.git}"
retry_base="${MEMORY_HUB_UPDATE_RETRY_SECONDS:-60}"
retry_max="${MEMORY_HUB_UPDATE_MAX_RETRY_SECONDS:-300}"
max_cycles="${MEMORY_HUB_UPDATE_MAX_CYCLES:-0}"

case "$interval" in
  ''|*[!0-9]*|0)
    interval=900
    ;;
esac

case "$retry_base" in
  ''|*[!0-9]*|0)
    retry_base=60
    ;;
esac

case "$retry_max" in
  ''|*[!0-9]*|0)
    retry_max=300
    ;;
esac

case "$max_cycles" in
  ''|*[!0-9]*)
    max_cycles=0
    ;;
esac

if [ "$retry_max" -gt "$interval" ]; then
  retry_max="$interval"
fi

if [ "$retry_base" -gt "$retry_max" ]; then
  retry_base="$retry_max"
fi

compose_profile_args=""
for profile in $profiles; do
  compose_profile_args="$compose_profile_args --profile $profile"
done

tmp_error_log=""
tmp_status_file=""
tmp_pending_file=""
last_success_at="null"
pending_rebuild=0
cycle_error=""
cycle_targets=""
remote_sha=""
local_sha=""

cleanup() {
  [ -z "$tmp_error_log" ] || rm -f "$tmp_error_log"
  [ -z "$tmp_status_file" ] || rm -f "$tmp_status_file"
  [ -z "$tmp_pending_file" ] || rm -f "$tmp_pending_file"
}

trap cleanup EXIT INT TERM

log() {
  printf '%s\n' "$*"
}

json_string() {
  escaped=$(printf '%s' "$1" | tr '\r\n\t' '   ' | sed 's/\\/\\\\/g; s/"/\\"/g')
  printf '"%s"' "$escaped"
}

json_or_null() {
  if [ -z "$1" ]; then
    printf 'null'
  else
    json_string "$1"
  fi
}

read_error_summary() {
  if [ -n "$tmp_error_log" ] && [ -s "$tmp_error_log" ]; then
    tr '\r\n\t' '   ' < "$tmp_error_log" | sed 's/[[:space:]][[:space:]]*/ /g; s/^ //; s/ $//' | cut -c1-500
  fi
}

load_last_success_at() {
  if [ ! -f "$status_path" ]; then
    printf 'null'
    return 0
  fi

  existing=$(sed -n 's/.*"last_success_at"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$status_path" | head -n 1)
  if [ -n "$existing" ]; then
    json_string "$existing"
  else
    printf 'null'
  fi
}

load_pending_rebuild() {
  if [ -f "$pending_rebuild_path" ]; then
    pending_rebuild=1
  else
    pending_rebuild=0
  fi
}

mark_pending_rebuild() {
  target_sha="${1:-pending}"
  pending_dir="$(dirname "$pending_rebuild_path")"
  if ! mkdir -p "$pending_dir" 2>/dev/null; then
    cycle_error="Failed to create pending rebuild state directory ${pending_dir}"
    return 1
  fi

  tmp_pending_file="${pending_rebuild_path}.$$.tmp"
  if printf '%s\n' "$target_sha" > "$tmp_pending_file" 2>/dev/null && mv "$tmp_pending_file" "$pending_rebuild_path" 2>/dev/null; then
    tmp_pending_file=""
    pending_rebuild=1
    return 0
  fi

  rm -f "$tmp_pending_file" 2>/dev/null || true
  tmp_pending_file=""
  cycle_error="Failed to persist pending rebuild state at ${pending_rebuild_path}"
  return 1
}

clear_pending_rebuild() {
  if [ -e "$pending_rebuild_path" ]; then
    if ! rm -f "$pending_rebuild_path" 2>/dev/null; then
      cycle_error="Failed to clear pending rebuild state at ${pending_rebuild_path}"
      return 1
    fi
  fi
  pending_rebuild=0
  return 0
}

write_status() {
  status="$1"
  started_at="$2"
  finished_json="$3"
  success_json="$4"
  error_json="$5"
  updated_at="$6"

  status_dir="$(dirname "$status_path")"
  if ! mkdir -p "$status_dir" 2>/dev/null; then
    log "Warning: unable to create status directory $status_dir"
    return 0
  fi

  tmp_status_file="${status_path}.$$.tmp"
  branch_json=$(json_string "$branch")
  repo_json=$(json_string "$repo_url")
  local_sha_json=$(json_or_null "$local_sha")
  remote_sha_json=$(json_or_null "$remote_sha")
  targets_json=$(json_or_null "$cycle_targets")
  if [ "$pending_rebuild" -eq 1 ]; then
    pending_rebuild_json="true"
  else
    pending_rebuild_json="false"
  fi

  if cat > "$tmp_status_file" <<EOF
{
  "service": "memory-hub-updater",
  "status": "$status",
  "last_cycle_started_at": "$started_at",
  "last_cycle_finished_at": $finished_json,
  "last_success_at": $success_json,
  "last_error": $error_json,
  "updated_at": "$updated_at",
  "details": {
    "branch": $branch_json,
    "repo_url": $repo_json,
    "local_sha": $local_sha_json,
    "remote_sha": $remote_sha_json,
    "targets": $targets_json,
    "pending_rebuild": $pending_rebuild_json
  }
}
EOF
  then
    if mv "$tmp_status_file" "$status_path"; then
      tmp_status_file=""
      return 0
    fi
  fi

  log "Warning: failed to write updater status to $status_path"
  rm -f "$tmp_status_file"
  tmp_status_file=""
  return 0
}

poll_remote_sha() {
  remote_sha=""
  if ! ls_remote_out="$(git ls-remote "$repo_url" "refs/heads/${branch}" 2>"$tmp_error_log")"; then
    [ -s "$tmp_error_log" ] && cat "$tmp_error_log" >&2 || true
    err_detail="$(read_error_summary)"
    cycle_error="git ls-remote failed for ${branch}: ${err_detail:-unknown error}"
    return 1
  fi

  remote_sha="$(printf '%s\n' "$ls_remote_out" | awk 'NR==1 { print $1 }')"
  if [ -z "$remote_sha" ]; then
    cycle_error="Could not resolve remote branch ${branch} from ${repo_url}"
    return 1
  fi

  return 0
}

pull_latest() {
  was_pending="$pending_rebuild"
  pre_pull_sha="$local_sha"

  if ! mark_pending_rebuild "${remote_sha:-pending}"; then
    return 1
  fi

  log "Pulling latest changes from ${repo_url} (${branch})..."
  if ! git -c safe.directory='*' pull --ff-only "$repo_url" "$branch" >"$tmp_error_log" 2>&1; then
    [ -s "$tmp_error_log" ] && cat "$tmp_error_log" >&2 || true
    err_detail="$(read_error_summary)"
    post_pull_sha="$(git -c safe.directory='*' rev-parse HEAD 2>/dev/null || true)"
    if [ "$was_pending" -eq 0 ] && [ -n "$pre_pull_sha" ] && [ "$post_pull_sha" = "$pre_pull_sha" ]; then
      clear_pending_rebuild || true
    fi
    cycle_error="git pull --ff-only failed for ${branch}: ${err_detail:-unknown error}"
    return 1
  fi
  [ -s "$tmp_error_log" ] && cat "$tmp_error_log" || true
  return 0
}

sync_runtime_defaults() {
  if [ ! -f "$repo_dir/scripts/sync-runtime-defaults.sh" ]; then
    log "Notice: $repo_dir/scripts/sync-runtime-defaults.sh not found; skipping default sync."
    return 0
  fi

  log "Syncing runtime defaults into ${data_dir}..."
  if ! DATA_DIR="$data_dir" \
    DEFAULTS_DIR="$repo_dir/defaults" \
    KOPIA_IGNORE_FILE="$repo_dir/kopia/appdata.kopiaignore" \
    sh "$repo_dir/scripts/sync-runtime-defaults.sh" >"$tmp_error_log" 2>&1; then
    [ -s "$tmp_error_log" ] && cat "$tmp_error_log" >&2 || true
    err_detail="$(read_error_summary)"
    cycle_error="sync-runtime-defaults.sh failed: ${err_detail:-unknown error}"
    return 1
  fi
  [ -s "$tmp_error_log" ] && cat "$tmp_error_log" || true
  return 0
}

resolve_cycle_targets() {
  cycle_targets=""

  if [ -n "$configured_targets" ]; then
    cycle_targets="$configured_targets"
    return 0
  fi

  # Include services behind profiles; otherwise local backend services never rebuild.
  # shellcheck disable=SC2086
  if ! services_out="$(docker compose $compose_profile_args config --services 2>"$tmp_error_log")"; then
    [ -s "$tmp_error_log" ] && cat "$tmp_error_log" >&2 || true
    err_detail="$(read_error_summary)"
    cycle_error="docker compose config --services failed: ${err_detail:-unknown error}"
    return 1
  fi

  cycle_targets="$(printf '%s\n' "$services_out" | grep -v '^memory-hub-updater$' | tr '\n' ' ' | sed 's/[[:space:]]*$//' || true)"
  return 0
}

rebuild_stack() {
  if ! pull_latest; then
    return 1
  fi

  if ! sync_runtime_defaults; then
    return 1
  fi

  if ! resolve_cycle_targets; then
    return 1
  fi

  if [ -z "$cycle_targets" ]; then
    log "No active compose services found to rebuild."
    clear_pending_rebuild || return 1
    return 0
  fi

  # shellcheck disable=SC2086
  set -- $cycle_targets
  if [ -n "$configured_targets" ]; then
    log "Rebuilding targeted services: $cycle_targets"
  else
    log "Rebuilding active compose services: $cycle_targets"
  fi

  # shellcheck disable=SC2086
  if ! docker compose $compose_profile_args up -d --build --remove-orphans "$@" >"$tmp_error_log" 2>&1; then
    [ -s "$tmp_error_log" ] && cat "$tmp_error_log" >&2 || true
    err_detail="$(read_error_summary)"
    cycle_error="docker compose up failed: ${err_detail:-unknown error}"
    return 1
  fi

  [ -s "$tmp_error_log" ] && cat "$tmp_error_log" || true
  clear_pending_rebuild || return 1
  return 0
}

run_update_cycle() {
  started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  cycle_error=""
  cycle_targets=""
  remote_sha=""
  local_sha="$(git -c safe.directory='*' rev-parse HEAD 2>/dev/null || true)"
  load_pending_rebuild
  tmp_error_log="/tmp/memory-hub-updater.$$.log"
  rm -f "$tmp_error_log"

  if ! poll_remote_sha; then
    finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    log "$cycle_error"
    write_status "error" "$started_at" "$(json_string "$finished_at")" "$last_success_at" "$(json_string "$cycle_error")" "$finished_at"
    rm -f "$tmp_error_log"
    tmp_error_log=""
    return 1
  fi

  needs_update=0
  if [ -z "$local_sha" ]; then
    log "Local checkout missing HEAD; rebuilding from ${branch}."
    needs_update=1
  elif [ "$remote_sha" != "$local_sha" ]; then
    log "Detected new commit: ${remote_sha} (local ${local_sha})."
    needs_update=1
  elif [ "$pending_rebuild" -eq 1 ]; then
    log "Retrying pending stack rebuild for ${branch} (${local_sha})."
    needs_update=1
  fi

  if [ "$needs_update" -eq 1 ]; then
    write_status "running" "$started_at" "null" "$last_success_at" "null" "$started_at"
    if ! rebuild_stack; then
      local_sha="$(git -c safe.directory='*' rev-parse HEAD 2>/dev/null || true)"
      finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
      log "$cycle_error"
      write_status "error" "$started_at" "$(json_string "$finished_at")" "$last_success_at" "$(json_string "$cycle_error")" "$finished_at"
      rm -f "$tmp_error_log"
      tmp_error_log=""
      return 1
    fi
    local_sha="$(git -c safe.directory='*' rev-parse HEAD 2>/dev/null || true)"
  else
    log "No update detected for ${branch} (${local_sha})."
  fi

  finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  finished_json="$(json_string "$finished_at")"
  last_success_at="$finished_json"
  write_status "idle" "$started_at" "$finished_json" "$last_success_at" "null" "$finished_at"
  rm -f "$tmp_error_log"
  tmp_error_log=""
  return 0
}

last_success_at="$(load_last_success_at)"
load_pending_rebuild
current_retry_delay="$retry_base"
cycles=0

while :; do
  if run_update_cycle; then
    current_retry_delay="$retry_base"
    sleep_seconds="$interval"
  else
    sleep_seconds="$current_retry_delay"
    next_retry=$((current_retry_delay * 2))
    if [ "$next_retry" -gt "$retry_max" ]; then
      current_retry_delay="$retry_max"
    else
      current_retry_delay="$next_retry"
    fi
    log "Update cycle failed; retrying in ${sleep_seconds}s."
  fi

  cycles=$((cycles + 1))
  if [ "$max_cycles" -gt 0 ] && [ "$cycles" -ge "$max_cycles" ]; then
    break
  fi

  sleep "$sleep_seconds"
done
