#!/bin/sh
set -eu

cd /app

interval="${MEMORY_HUB_UPDATE_INTERVAL_SECONDS:-900}"
command_timeout="${MEMORY_HUB_UPDATE_COMMAND_TIMEOUT_SECONDS:-1800}"

log() {
  printf '%s\n' "$*"
}

if ! command -v git >/dev/null 2>&1; then
  # Do not exit on a transient package-repository failure: the old script's
  # restart policy turned that into a tight restart loop.
  while ! apk add --no-cache git >/dev/null 2>&1; do
    log "Unable to install git; retrying in ${interval}s."
    sleep "$interval"
  done
fi

branch="${MEMORY_HUB_UPDATE_BRANCH:-main}"
targets="${MEMORY_HUB_UPDATE_SERVICES:-}"
profiles="${MEMORY_HUB_UPDATE_PROFILES:-local-backend local-db local-ollama}"
repo_url="${MEMORY_HUB_UPDATE_REPO_URL:-https://github.com/sgerner/memory-hub.git}"
pending_file="$(git -c safe.directory=/app rev-parse --git-path memory-hub-update-pending)"

compose_profile_args=""
for profile in $profiles; do
  compose_profile_args="$compose_profile_args --profile $profile"
done

rebuild_stack() {
  log "Pulling latest changes from ${repo_url} (${branch})..."
  if ! timeout "$command_timeout" git -c safe.directory=/app pull --ff-only "$repo_url" "$branch"; then
    log "Git update failed; leaving the current checkout untouched."
    return 1
  fi

  if [ -n "$targets" ]; then
    # shellcheck disable=SC2086
    set -- $targets
    log "Rebuilding targeted services: $targets"
    # shellcheck disable=SC2086
    if ! timeout "$command_timeout" docker compose $compose_profile_args up -d --build "$@"; then
      log "Compose rebuild failed or timed out."
      return 1
    fi
  else
    # Include services behind profiles; otherwise local backend services never rebuild.
    service_list="$(mktemp)"
    # shellcheck disable=SC2086
    if ! timeout "$command_timeout" docker compose $compose_profile_args config --services >"$service_list"; then
      rm -f "$service_list"
      log "Could not enumerate Compose services."
      return 1
    fi
    active_services="$(grep -v '^memory-hub-updater$' "$service_list" | tr '\n' ' ' | sed 's/[[:space:]]*$//')"
    rm -f "$service_list"
    if [ -z "$active_services" ]; then
      log "No active compose services found to rebuild."
      return 0
    fi
    # shellcheck disable=SC2086
    set -- $active_services
    log "Rebuilding active compose services: $active_services"
    # shellcheck disable=SC2086
    if ! timeout "$command_timeout" docker compose $compose_profile_args up -d --build "$@"; then
      log "Compose rebuild failed or timed out."
      return 1
    fi
  fi
}

# Personal Hub is a separate Compose project. Setting HUB_HOME in .env opts in.
rebuild_personal() {
  [ -n "${HUB_HOME:-}" ] || return 0
  log "Rebuilding Personal Hub."
  set -- -f compose.personal.yml
  if [ -n "${HUB_VAULT:-}" ]; then
    set -- "$@" -f compose.vault.yml
  fi
  if ! timeout "$command_timeout" docker compose -p hub-personal "$@" up -d --build --wait; then
    log "Personal Hub rebuild failed or timed out."
    return 1
  fi
}

while :; do
  remote_output="$(timeout "$command_timeout" git ls-remote "$repo_url" "refs/heads/${branch}" 2>/dev/null || true)"
  remote_sha="$(printf '%s\n' "$remote_output" | awk 'NR==1 { print $1 }')"
  local_sha="$(git -c safe.directory=/app rev-parse HEAD 2>/dev/null || true)"

  if [ -z "$remote_sha" ]; then
    log "Could not resolve origin/${branch}; retrying in ${interval}s."
  elif [ -z "$local_sha" ]; then
    log "Local checkout missing HEAD; rebuilding from origin/${branch}."
    printf '%s\n' "$remote_sha" > "$pending_file"
    if rebuild_stack && rebuild_personal; then
      rm -f "$pending_file"
    else
      log "Update attempt failed; retrying in ${interval}s."
    fi
    local_sha="$(git -c safe.directory=/app rev-parse HEAD 2>/dev/null || true)"
  elif [ "$remote_sha" != "$local_sha" ] || [ -f "$pending_file" ]; then
    log "Detected new commit: ${remote_sha} (local ${local_sha})."
    printf '%s\n' "$remote_sha" > "$pending_file"
    if rebuild_stack && rebuild_personal; then
      rm -f "$pending_file"
    else
      log "Update attempt failed; retrying in ${interval}s."
    fi
  else
    log "No update detected for ${branch} (${local_sha})."
  fi

  sleep "$interval"
done
