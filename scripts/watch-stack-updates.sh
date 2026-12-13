#!/bin/sh
set -eu

if ! command -v git >/dev/null 2>&1; then
  apk add --no-cache git >/dev/null
fi

cd /app

branch="${MEMORY_HUB_UPDATE_BRANCH:-main}"
interval="${MEMORY_HUB_UPDATE_INTERVAL_SECONDS:-900}"
configured_targets="${MEMORY_HUB_UPDATE_SERVICES:-}"
profiles="${MEMORY_HUB_UPDATE_PROFILES:-local-backend local-db local-ollama}"
repo_url="${MEMORY_HUB_UPDATE_REPO_URL:-https://github.com/sgerner/memory-hub.git}"

compose_profile_args=""
for profile in $profiles; do
  compose_profile_args="$compose_profile_args --profile $profile"
done

log() {
  printf '%s\n' "$*"
}

run_bootstrap() {
  if [ -f /app/scripts/bootstrap-host.sh ]; then
    log "Running host bootstrap preflight..."
    sh /app/scripts/bootstrap-host.sh
  fi
}

rebuild_stack() {
  before_script_sum="$(cksum /app/scripts/watch-stack-updates.sh 2>/dev/null || true)"

  log "Pulling latest changes from ${repo_url} (${branch})..."
  git -c safe.directory='*' pull --ff-only "$repo_url" "$branch"

  run_bootstrap

  if [ -n "$configured_targets" ]; then
    # shellcheck disable=SC2086
    docker compose $compose_profile_args config --quiet
    # shellcheck disable=SC2086
    set -- $configured_targets
    log "Rebuilding targeted services: $configured_targets"
    # shellcheck disable=SC2086
    docker compose $compose_profile_args up -d --build "$@"
  else
    # Include services behind profiles; otherwise local backend services never rebuild.
    # shellcheck disable=SC2086
    resolved_targets="$(docker compose $compose_profile_args config --services | grep -v '^memory-hub-updater$' | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
    if [ -z "$resolved_targets" ]; then
      log "No active compose services found to rebuild."
      return 0
    fi
    # shellcheck disable=SC2086
    set -- $resolved_targets
    log "Rebuilding active compose services: $resolved_targets"
    # shellcheck disable=SC2086
    docker compose $compose_profile_args up -d --build "$@"
  fi

  after_script_sum="$(cksum /app/scripts/watch-stack-updates.sh 2>/dev/null || true)"
  if [ -n "$before_script_sum" ] && [ "$before_script_sum" != "$after_script_sum" ]; then
    log "Updater script changed; reloading /app/scripts/watch-stack-updates.sh..."
    exec /bin/sh /app/scripts/watch-stack-updates.sh
  fi
}

run_bootstrap

while :; do
  remote_sha="$(git ls-remote "$repo_url" "refs/heads/${branch}" | awk 'NR==1 { print $1 }')"
  local_sha="$(git -c safe.directory='*' rev-parse HEAD 2>/dev/null || true)"

  if [ -z "$remote_sha" ]; then
    log "Could not resolve origin/${branch}; retrying in ${interval}s."
  elif [ -z "$local_sha" ]; then
    log "Local checkout missing HEAD; rebuilding from origin/${branch}."
    rebuild_stack
    local_sha="$(git -c safe.directory='*' rev-parse HEAD 2>/dev/null || true)"
  elif [ "$remote_sha" != "$local_sha" ]; then
    log "Detected new commit: ${remote_sha} (local ${local_sha})."
    rebuild_stack
  else
    log "No update detected for ${branch} (${local_sha})."
  fi

  sleep "$interval"
done
