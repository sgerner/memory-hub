#!/bin/sh
set -eu
umask 077

BACKUP_ROOT="${BACKUP_ROOT:-/backups}"
DB_BACKUP_DIR="${DB_BACKUP_DIR:-$BACKUP_ROOT/agentmemory-db}"
SETTINGS_SOURCE="${SETTINGS_SOURCE:-/settings}"
EMAIL_WORKER_SOURCE="${EMAIL_WORKER_SOURCE:-/email-worker}"
DOCS_WORKER_SOURCE="${DOCS_WORKER_SOURCE:-/docs-worker}"
OBSIDIAN_WORKER_SOURCE="${OBSIDIAN_WORKER_SOURCE:-/obsidian-worker}"
GITHUB_WORKER_SOURCE="${GITHUB_WORKER_SOURCE:-/github-worker}"
SETTINGS_ARCHIVE="${SETTINGS_ARCHIVE:-$BACKUP_ROOT/memory-hub-settings.tar.gz}"
SETTINGS_ARCHIVE_FORMAT_VERSION=2
STATUS_PATH="${STATUS_PATH:-/app/status/backup.json}"
MANIFEST_PATH="${MANIFEST_PATH:-$BACKUP_ROOT/manifest.json}"
INTERVAL_SECONDS="${BACKUP_INTERVAL_SECONDS:-86400}"
BACKUP_RUN_ONCE="${BACKUP_RUN_ONCE:-0}"
DB_READY_TIMEOUT_SECONDS="${BACKUP_DB_READY_TIMEOUT_SECONDS:-300}"
DB_DUMP_JOBS="${BACKUP_DB_DUMP_JOBS:-1}"
DB_DUMP_COMPRESS="${BACKUP_DB_COMPRESS:-1}"
BACKUP_DIR_MODE="${BACKUP_DIR_MODE:-0700}"
BACKUP_FILE_MODE="${BACKUP_FILE_MODE:-0600}"
BACKUP_OWNER_UID="${BACKUP_OWNER_UID:-1000}"
BACKUP_OWNER_GID="${BACKUP_OWNER_GID:-1000}"
PGHOST="${PGHOST:-memory-db}"
PGPORT="${PGPORT:-5432}"
PGDATABASE="${PGDATABASE:-agentmemory}"
PGUSER="${PGUSER:-admin}"
MAIL_ACTIONS_URL="${MAIL_ACTIONS_URL:-}"
MEMORY_MAIL_ADMIN_TOKEN="${MEMORY_MAIL_ADMIN_TOKEN:-}"
MAIL_JOURNAL_DIR="${MAIL_JOURNAL_DIR:-$BACKUP_ROOT/mail-journal}"
MAIL_JOURNAL_FILE="${MAIL_JOURNAL_FILE:-$MAIL_JOURNAL_DIR/actions.sqlite}"
MAIL_BACKUP_TIMEOUT_SECONDS="${MAIL_BACKUP_TIMEOUT_SECONDS:-60}"

export PGPASSWORD="${PGPASSWORD:?PGPASSWORD is required}"

case "$INTERVAL_SECONDS" in
  ''|*[!0-9]*)
    printf 'Warning: BACKUP_INTERVAL_SECONDS=%s is invalid; defaulting to 86400 seconds\n' "$INTERVAL_SECONDS" >&2
    INTERVAL_SECONDS=86400
    ;;
esac

if [ "$INTERVAL_SECONDS" -lt 86400 ]; then
  printf 'Warning: BACKUP_INTERVAL_SECONDS=%s is below minimum 86400; clamping to 86400 seconds\n' "$INTERVAL_SECONDS" >&2
  INTERVAL_SECONDS=86400
fi

case "$DB_READY_TIMEOUT_SECONDS" in
  ''|*[!0-9]*)
    DB_READY_TIMEOUT_SECONDS=300
    ;;
esac

case "$DB_DUMP_JOBS" in
  ''|*[!0-9]*|0)
    DB_DUMP_JOBS=1
    ;;
esac

case "$MAIL_BACKUP_TIMEOUT_SECONDS" in
  ''|*[!0-9]*|0)
    MAIL_BACKUP_TIMEOUT_SECONDS=60
    ;;
esac

case "$BACKUP_DIR_MODE" in
  [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7])
    ;;
  *)
    printf 'Warning: BACKUP_DIR_MODE=%s is invalid; defaulting to 0700\n' "$BACKUP_DIR_MODE" >&2
    BACKUP_DIR_MODE=0700
    ;;
esac

case "$BACKUP_FILE_MODE" in
  [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7])
    ;;
  *)
    printf 'Warning: BACKUP_FILE_MODE=%s is invalid; defaulting to 0600\n' "$BACKUP_FILE_MODE" >&2
    BACKUP_FILE_MODE=0600
    ;;
esac

case "$BACKUP_OWNER_UID" in
  ''|*[!0-9]*)
    printf 'Warning: BACKUP_OWNER_UID=%s is invalid; defaulting to 1000\n' "$BACKUP_OWNER_UID" >&2
    BACKUP_OWNER_UID=1000
    ;;
esac

case "$BACKUP_OWNER_GID" in
  ''|*[!0-9]*)
    printf 'Warning: BACKUP_OWNER_GID=%s is invalid; defaulting to 1000\n' "$BACKUP_OWNER_GID" >&2
    BACKUP_OWNER_GID=1000
    ;;
esac

# Hand staged artifacts to the operator owner. Only root can chown to a
# different owner, so a non-root run whose identity already matches the
# configured owner skips chown. Any other mismatch warns and leaves
# ownership unchanged instead of aborting the whole backup: a retained
# previous backup plus a warning beats no backup at all, and the warning
# tells the operator the handoff did not happen.
set_owner() {
  target_path="$1"
  current_uid=$(id -u)
  current_gid=$(id -g)
  if [ "$current_uid" -eq 0 ]; then
    if ! chown "$BACKUP_OWNER_UID:$BACKUP_OWNER_GID" "$target_path"; then
      printf 'Warning: failed to set owner %s:%s on %s; leaving ownership unchanged\n' "$BACKUP_OWNER_UID" "$BACKUP_OWNER_GID" "$target_path" >&2
    fi
  elif [ "$current_uid" != "$BACKUP_OWNER_UID" ] || [ "$current_gid" != "$BACKUP_OWNER_GID" ]; then
    printf 'Warning: running as %s:%s, cannot set owner %s:%s on %s; leaving ownership unchanged\n' "$current_uid" "$current_gid" "$BACKUP_OWNER_UID" "$BACKUP_OWNER_GID" "$target_path" >&2
  fi
}

set_owner_recursive() {
  target_path="$1"
  current_uid=$(id -u)
  current_gid=$(id -g)
  if [ "$current_uid" -eq 0 ]; then
    if ! chown -R "$BACKUP_OWNER_UID:$BACKUP_OWNER_GID" "$target_path"; then
      printf 'Warning: failed to set owner %s:%s on %s; leaving ownership unchanged\n' "$BACKUP_OWNER_UID" "$BACKUP_OWNER_GID" "$target_path" >&2
    fi
  elif [ "$current_uid" != "$BACKUP_OWNER_UID" ] || [ "$current_gid" != "$BACKUP_OWNER_GID" ]; then
    printf 'Warning: running as %s:%s, cannot set owner %s:%s on %s; leaving ownership unchanged\n' "$current_uid" "$current_gid" "$BACKUP_OWNER_UID" "$BACKUP_OWNER_GID" "$target_path" >&2
  fi
}

mkdir -p "$BACKUP_ROOT"
chmod 711 "$BACKUP_ROOT"
set_owner "$BACKUP_ROOT"
(umask 022 && mkdir -p "$(dirname "$STATUS_PATH")")

tmp_db_dir=""
tmp_settings_file=""
tmp_settings_stage=""
tmp_manifest_paths=""
tmp_manifest_file=""
tmp_mail_journal_file=""
tmp_error_log=""
prev_db_dir=""
prev_settings_file=""
prev_mail_journal_file=""
prev_manifest_file=""
db_had_prev=0
db_swapped=0
settings_had_prev=0
settings_swapped=0
mail_had_prev=0
mail_swapped=0
mail_dir_created=0
manifest_had_prev=0
manifest_swapped=0
mail_journal_sha256=""
mail_journal_captured_at=""

remove_dir_safe() {
  target_dir="$1"
  [ -n "$target_dir" ] || return 0
  if [ -d "$target_dir" ]; then
    chmod -R u+w "$target_dir" 2>/dev/null || true
  fi
  rm -rf "$target_dir"
}

cleanup() {
  [ -z "$tmp_db_dir" ] || rm -rf "$tmp_db_dir"
  [ -z "$tmp_settings_file" ] || rm -f "$tmp_settings_file"
  remove_dir_safe "$tmp_settings_stage"
  [ -z "$tmp_manifest_paths" ] || rm -f "$tmp_manifest_paths"
  [ -z "$tmp_manifest_file" ] || rm -f "$tmp_manifest_file"
  [ -z "$tmp_mail_journal_file" ] || rm -f "$tmp_mail_journal_file"
  [ -z "$tmp_error_log" ] || rm -f "$tmp_error_log"
}

trap cleanup EXIT INT TERM

json_string() {
  escaped=$(printf '%s' "$1" | LC_ALL=C tr '\000-\037' ' ' | sed 's/\\/\\\\/g; s/"/\\"/g')
  printf '"%s"' "$escaped"
}

load_last_success_at() {
  if [ ! -f "$STATUS_PATH" ]; then
    printf 'null'
    return 0
  fi

  existing=$(sed -n 's/.*"last_success_at"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$STATUS_PATH" | head -n 1)
  if [ -n "$existing" ]; then
    json_string "$existing"
  else
    printf 'null'
  fi
}

capture_error_summary() {
  if [ -s "$tmp_error_log" ]; then
    cat "$tmp_error_log" >&2 || true
    LC_ALL=C tr '\000-\037' ' ' < "$tmp_error_log" | sed 's/[[:space:]][[:space:]]*/ /g; s/^ //; s/ $//'
  else
    printf 'unknown error'
  fi
}

LAST_SUCCESS_AT_JSON=$(load_last_success_at)

write_status() {
  status="$1"
  started_at="$2"
  finished_at="$3"
  last_success_at="$4"
  last_error="$5"
  db_dump="$6"
  settings_dump="$7"
  mail_journal_dump="${8:-}"
  tmp_status="$STATUS_PATH.tmp"

  mail_journal_line=""
  if [ -n "$mail_journal_dump" ]; then
    mail_journal_line="    \"mail_journal_dump\": $mail_journal_dump,"
  fi

  {
    cat <<EOF
{
  "service": "backup-stager",
  "status": "$status",
  "last_cycle_started_at": "$started_at",
  "last_cycle_finished_at": "$finished_at",
  "last_success_at": $last_success_at,
  "last_error": $last_error,
  "updated_at": "$finished_at",
  "details": {
    "database_dump": $db_dump,
    "database_dump_format": "directory",
    "settings_dump": $settings_dump,
EOF
    if [ -n "$mail_journal_line" ]; then
      printf '%s\n' "$mail_journal_line"
    fi
    cat <<EOF
    "backup_root": "$BACKUP_ROOT"
  }
}
EOF
  } > "$tmp_status"
  chmod 644 "$tmp_status"
  set_owner "$tmp_status"
  mv "$tmp_status" "$STATUS_PATH"
}

json_string_array_from_file() {
  list_file="$1"
  first=1
  printf '['
  while IFS= read -r entry; do
    [ -n "$entry" ] || continue
    if [ "$first" -eq 1 ]; then
      first=0
    else
      printf ', '
    fi
    json_string "$entry"
  done < "$list_file"
  printf ']'
}

copy_optional_file() {
  src_file="$1"
  stage_dir="$2"
  rel_path="$3"

  [ -f "$src_file" ] || return 0
  mkdir -p "$stage_dir/$(dirname "$rel_path")" || return 1
  cp "$src_file" "$stage_dir/$rel_path" || return 1
}

stage_settings_archive() {
  stage_dir="$1"
  archive_file="$2"
  paths_file="$3"

  [ -d "$SETTINGS_SOURCE" ] || return 1

  remove_dir_safe "$stage_dir"
  mkdir -p "$stage_dir/settings" || return 1
  cp -R "$SETTINGS_SOURCE/." "$stage_dir/settings/" || return 1

  copy_optional_file "$EMAIL_WORKER_SOURCE/accounts.json" "$stage_dir" "email-worker/accounts.json" || return 1
  copy_optional_file "$EMAIL_WORKER_SOURCE/state.json" "$stage_dir" "email-worker/state.json" || return 1
  copy_optional_file "$EMAIL_WORKER_SOURCE/dead-letter.json" "$stage_dir" "email-worker/dead-letter.json" || return 1
  copy_optional_file "$EMAIL_WORKER_SOURCE/header-repair-state.json" "$stage_dir" "email-worker/header-repair-state.json" || return 1
  copy_optional_file "$DOCS_WORKER_SOURCE/state.json" "$stage_dir" "docs-worker/state.json" || return 1
  copy_optional_file "$DOCS_WORKER_SOURCE/state.pending" "$stage_dir" "docs-worker/state.pending" || return 1
  copy_optional_file "$OBSIDIAN_WORKER_SOURCE/state.json" "$stage_dir" "obsidian-worker/state.json" || return 1
  copy_optional_file "$OBSIDIAN_WORKER_SOURCE/state.pending" "$stage_dir" "obsidian-worker/state.pending" || return 1
  copy_optional_file "$GITHUB_WORKER_SOURCE/state.json" "$stage_dir" "github-worker/state.json" || return 1
  copy_optional_file "$GITHUB_WORKER_SOURCE/state.pending" "$stage_dir" "github-worker/state.pending" || return 1

  (cd "$stage_dir" && find . -type f | sed 's|^\./||' | LC_ALL=C sort) > "$paths_file" || return 1

  set --
  for top_dir in settings docs-worker email-worker github-worker obsidian-worker; do
    if [ -d "$stage_dir/$top_dir" ]; then
      set -- "$@" "$top_dir"
    fi
  done

  [ "$#" -gt 0 ] || return 1
  find "$stage_dir" -type d -exec chmod "$BACKUP_DIR_MODE" {} + || return 1
  find "$stage_dir" -type f -exec chmod "$BACKUP_FILE_MODE" {} + || return 1
  set_owner_recursive "$stage_dir" || return 1
  tar -czf "$archive_file" -C "$stage_dir" "$@" || return 1
  chmod "$BACKUP_FILE_MODE" "$archive_file" || return 1
  set_owner "$archive_file"
}

wait_for_database() {
  elapsed=0

  while ! pg_isready --host "$PGHOST" --port "$PGPORT" --dbname "$PGDATABASE" --username "$PGUSER" >/dev/null 2>&1; do
    if [ "$elapsed" -ge "$DB_READY_TIMEOUT_SECONDS" ]; then
      printf 'Timed out waiting for PostgreSQL at %s:%s/%s\n' "$PGHOST" "$PGPORT" "$PGDATABASE" >&2
      return 1
    fi
    sleep 5
    elapsed=$((elapsed + 5))
  done
}

set_staged_db_permissions() {
  target_dir="$1"
  find "$target_dir" -type d -exec chmod "$BACKUP_DIR_MODE" {} + || return 1
  find "$target_dir" -type f -exec chmod "$BACKUP_FILE_MODE" {} + || return 1
  set_owner_recursive "$target_dir" || return 1
}

publish_database_dump() {
  new_dir="$1"
  prev_db_dir="$(dirname "$DB_BACKUP_DIR")/.$(basename "$DB_BACKUP_DIR").previous.$$"
  remove_dir_safe "$prev_db_dir"

  if [ -e "$DB_BACKUP_DIR" ]; then
    if ! mv "$DB_BACKUP_DIR" "$prev_db_dir"; then
      prev_db_dir=""
      return 1
    fi
    db_had_prev=1
  fi

  if ! mv "$new_dir" "$DB_BACKUP_DIR"; then
    return 1
  fi

  db_swapped=1
  tmp_db_dir=""
}

publish_settings_archive() {
  new_file="$1"
  prev_settings_file="$(dirname "$SETTINGS_ARCHIVE")/.$(basename "$SETTINGS_ARCHIVE").previous.$$"
  rm -f "$prev_settings_file"

  if [ -e "$SETTINGS_ARCHIVE" ]; then
    if ! mv "$SETTINGS_ARCHIVE" "$prev_settings_file"; then
      prev_settings_file=""
      return 1
    fi
    settings_had_prev=1
  fi

  if ! mv "$new_file" "$SETTINGS_ARCHIVE"; then
    return 1
  fi

  settings_swapped=1
  tmp_settings_file=""
}

file_sha256() {
  target_file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$target_file" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$target_file" | awk '{print $1}'
  else
    printf 'Neither sha256sum nor shasum is available\n' >&2
    return 1
  fi
}

stage_mail_journal_snapshot() {
  out_file="$1"

  if [ -z "$MEMORY_MAIL_ADMIN_TOKEN" ]; then
    printf 'MEMORY_MAIL_ADMIN_TOKEN is required when MAIL_ACTIONS_URL is set\n' >&2
    return 1
  fi

  clean_token=$(printf '%s' "$MEMORY_MAIL_ADMIN_TOKEN" | tr -d '\001-\037\177')
  if [ "$clean_token" != "$MEMORY_MAIL_ADMIN_TOKEN" ]; then
    printf 'MEMORY_MAIL_ADMIN_TOKEN contains control characters\n' >&2
    return 1
  fi

  if ! command -v curl >/dev/null 2>&1; then
    printf 'curl is required to snapshot mail-actions at %s\n' "$MAIL_ACTIONS_URL" >&2
    return 1
  fi

  escaped_token=$(printf '%s' "$MEMORY_MAIL_ADMIN_TOKEN" | sed 's/\\/\\\\/g; s/"/\\"/g')
  if ! printf 'header = "Authorization: Bearer %s"\n' "$escaped_token" | \
    curl -fsS --noproxy '*' --max-time "$MAIL_BACKUP_TIMEOUT_SECONDS" -X POST -K - -o "$out_file" "${MAIL_ACTIONS_URL%/}/backup"; then
    return 1
  fi

  if [ ! -s "$out_file" ]; then
    printf 'mail-actions returned an empty snapshot\n' >&2
    return 1
  fi

  file_size=$(wc -c < "$out_file" | tr -d '[:space:]')
  header_hex=$(dd if="$out_file" bs=16 count=1 2>/dev/null | od -An -tx1 | tr -d ' \n')
  if [ "$file_size" -lt 100 ] || [ "$header_hex" != "53514c69746520666f726d6174203300" ]; then
    printf 'mail-actions returned an invalid SQLite snapshot\n' >&2
    return 1
  fi

  mail_journal_sha256=$(file_sha256 "$out_file") || return 1
  mail_journal_captured_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  chmod "$BACKUP_FILE_MODE" "$out_file" || return 1
  set_owner "$out_file"
}

publish_mail_journal_snapshot() {
  new_file="$1"

  if [ ! -d "$MAIL_JOURNAL_DIR" ]; then
    mkdir -p "$MAIL_JOURNAL_DIR" || return 1
    mail_dir_created=1
  fi
  chmod "$BACKUP_DIR_MODE" "$MAIL_JOURNAL_DIR" || return 1
  set_owner "$MAIL_JOURNAL_DIR"

  prev_mail_journal_file="$(dirname "$MAIL_JOURNAL_FILE")/.$(basename "$MAIL_JOURNAL_FILE").previous.$$"
  rm -f "$prev_mail_journal_file"

  if [ -e "$MAIL_JOURNAL_FILE" ]; then
    if ! mv "$MAIL_JOURNAL_FILE" "$prev_mail_journal_file"; then
      prev_mail_journal_file=""
      return 1
    fi
    mail_had_prev=1
  fi

  if ! mv "$new_file" "$MAIL_JOURNAL_FILE"; then
    return 1
  fi

  mail_swapped=1
  tmp_mail_journal_file=""

  if ! rm -f "${MAIL_JOURNAL_FILE}-wal" "${MAIL_JOURNAL_FILE}-shm"; then
    return 1
  fi
}

stage_manifest() {
  finished_at="$1"
  mail_journal_rel="${2:-}"
  out_file="$3"

  if ! {
    cat <<EOF
{
  "generated_at": "$finished_at",
  "database": {
    "host": "$PGHOST",
    "port": "$PGPORT",
    "name": "$PGDATABASE",
    "dump": "$(basename "$DB_BACKUP_DIR")",
    "format": "directory"
  },
  "settings_snapshot": "$(basename "$SETTINGS_ARCHIVE")",
  "settings_archive_format_version": $SETTINGS_ARCHIVE_FORMAT_VERSION,
  "settings_archive_paths": $(json_string_array_from_file "$tmp_manifest_paths"),
EOF
    if [ -n "$mail_journal_rel" ]; then
      cat <<EOF
  "mail_journal": {
    "file": $(json_string "$mail_journal_rel"),
    "captured_at": $(json_string "$mail_journal_captured_at"),
    "sha256": $(json_string "$mail_journal_sha256")
  },
EOF
    fi
    cat <<EOF
  "backup_root": "$BACKUP_ROOT"
}
EOF
  } > "$out_file"
  then
    rm -f "$out_file" || true
    return 1
  fi

  if ! chmod 644 "$out_file" || ! set_owner "$out_file"; then
    rm -f "$out_file" || true
    return 1
  fi
}

publish_manifest() {
  new_file="$1"
  prev_manifest_file="$(dirname "$MANIFEST_PATH")/.$(basename "$MANIFEST_PATH").previous.$$"
  rm -f "$prev_manifest_file"

  if [ -e "$MANIFEST_PATH" ]; then
    if ! mv "$MANIFEST_PATH" "$prev_manifest_file"; then
      prev_manifest_file=""
      return 1
    fi
    manifest_had_prev=1
  fi

  if ! mv "$new_file" "$MANIFEST_PATH"; then
    return 1
  fi

  manifest_swapped=1
  tmp_manifest_file=""
}

rollback_target() {
  target_path="$1"
  prev_path="$2"
  had_prev="$3"
  swapped="$4"
  is_dir="$5"

  if [ "$had_prev" -eq 0 ] && [ "$swapped" -eq 0 ]; then
    return 0
  fi

  if [ "$had_prev" -eq 1 ]; then
    if [ ! -e "$prev_path" ]; then
      printf 'Rollback error: previous backup missing at %s\n' "$prev_path" >&2
      return 1
    fi
    if [ "$is_dir" -eq 1 ]; then
      if [ -e "$target_path" ]; then
        if ! remove_dir_safe "$target_path" || [ -e "$target_path" ]; then
          printf 'Rollback error: could not remove partial directory %s\n' "$target_path" >&2
          return 1
        fi
      fi
    fi
    if ! mv "$prev_path" "$target_path"; then
      printf 'Rollback error: failed to restore %s from %s\n' "$target_path" "$prev_path" >&2
      return 1
    fi
    return 0
  fi

  # No prior copy existed, so remove the newly created target.
  if [ "$is_dir" -eq 1 ]; then
    remove_dir_safe "$target_path" || true
  else
    rm -f "$target_path" || true
  fi
  if [ -e "$target_path" ]; then
    printf 'Rollback error: could not remove newly created %s\n' "$target_path" >&2
    return 1
  fi
  return 0
}

rollback_publish() {
  rollback_status=0

  if ! rollback_target "$MANIFEST_PATH" "$prev_manifest_file" "$manifest_had_prev" "$manifest_swapped" 0; then
    rollback_status=1
  else
    prev_manifest_file=""
  fi

  if ! rollback_target "$MAIL_JOURNAL_FILE" "$prev_mail_journal_file" "$mail_had_prev" "$mail_swapped" 0; then
    rollback_status=1
  else
    prev_mail_journal_file=""
    if [ "$mail_dir_created" -eq 1 ] && [ "$mail_had_prev" -eq 0 ] && [ -d "$MAIL_JOURNAL_DIR" ]; then
      rmdir "$MAIL_JOURNAL_DIR" 2>/dev/null || true
    fi
  fi

  if ! rollback_target "$SETTINGS_ARCHIVE" "$prev_settings_file" "$settings_had_prev" "$settings_swapped" 0; then
    rollback_status=1
  else
    prev_settings_file=""
  fi

  if ! rollback_target "$DB_BACKUP_DIR" "$prev_db_dir" "$db_had_prev" "$db_swapped" 1; then
    rollback_status=1
  else
    prev_db_dir=""
  fi

  return "$rollback_status"
}

cleanup_previous_backups() {
  if [ -n "$prev_db_dir" ]; then
    remove_dir_safe "$prev_db_dir" || true
    prev_db_dir=""
  fi
  if [ -n "$prev_settings_file" ]; then
    rm -f "$prev_settings_file" || true
    prev_settings_file=""
  fi
  if [ -n "$prev_mail_journal_file" ]; then
    rm -f "$prev_mail_journal_file" || true
    prev_mail_journal_file=""
  fi
  if [ -n "$prev_manifest_file" ]; then
    rm -f "$prev_manifest_file" || true
    prev_manifest_file=""
  fi
}

handle_publish_failure() {
  err_prefix="$1"
  err_detail="$2"
  if rollback_publish; then
    last_error=$(json_string "${err_prefix}: ${err_detail}; rollback succeeded and the previous backup was retained")
  else
    last_error=$(json_string "${err_prefix}: ${err_detail}; partial publish: rollback failed and backup files may be mismatched")
  fi
}

run_backup_cycle() {
  started_at="$1"
  db_name_json=$(json_string "$(basename "$DB_BACKUP_DIR")")
  settings_name_json=$(json_string "$(basename "$SETTINGS_ARCHIVE")")
  mail_journal_rel=""
  mail_journal_name_json=""
  mail_journal_sha256=""
  mail_journal_captured_at=""
  if [ -n "$MAIL_ACTIONS_URL" ]; then
    mail_journal_rel="${MAIL_JOURNAL_FILE#"$BACKUP_ROOT"/}"
    mail_journal_name_json=$(json_string "$mail_journal_rel")
  fi
  last_error=null
  prev_db_dir=""
  prev_settings_file=""
  prev_mail_journal_file=""
  prev_manifest_file=""
  db_had_prev=0
  db_swapped=0
  settings_had_prev=0
  settings_swapped=0
  mail_had_prev=0
  mail_swapped=0
  mail_dir_created=0
  manifest_had_prev=0
  manifest_swapped=0
  tmp_db_dir="$BACKUP_ROOT/.agentmemory-db.$$.tmp"
  tmp_settings_file="$BACKUP_ROOT/.memory-hub-settings.$$.tar.gz.tmp"
  tmp_settings_stage="$BACKUP_ROOT/.memory-hub-settings-stage.$$.tmp"
  tmp_manifest_paths="$BACKUP_ROOT/.memory-hub-settings-paths.$$.tmp"
  tmp_manifest_file="$BACKUP_ROOT/.manifest.$$.json.tmp"
  tmp_mail_journal_file="$BACKUP_ROOT/.mail-journal-actions.$$.sqlite.tmp"
  tmp_error_log="$BACKUP_ROOT/.agentmemory-db.$$.log"

  rm -rf "$tmp_db_dir" "$tmp_settings_file" "$tmp_manifest_paths" "$tmp_manifest_file" "$tmp_mail_journal_file" "$tmp_error_log"
  remove_dir_safe "$tmp_settings_stage"

  if ! wait_for_database; then
    last_error=$(json_string "PostgreSQL did not become ready within ${DB_READY_TIMEOUT_SECONDS}s")
  elif ! pg_dump \
    --host "$PGHOST" \
    --port "$PGPORT" \
    --username "$PGUSER" \
    --dbname "$PGDATABASE" \
    --format=directory \
    --file "$tmp_db_dir" \
    --jobs "$DB_DUMP_JOBS" \
    --compress="$DB_DUMP_COMPRESS" \
    --clean \
    --if-exists \
    --no-owner \
    --no-privileges >"$tmp_error_log" 2>&1; then
    dump_error=$(capture_error_summary)
    last_error=$(json_string "pg_dump failed: ${dump_error}; the previous backup was retained")
  elif ! pg_restore --list "$tmp_db_dir" >/dev/null 2>"$tmp_error_log"; then
    restore_error=$(capture_error_summary)
    last_error=$(json_string "pg_restore validation failed: ${restore_error}; the previous backup was retained")
  elif ! set_staged_db_permissions "$tmp_db_dir" >"$tmp_error_log" 2>&1; then
    perm_error=$(capture_error_summary)
    last_error=$(json_string "Failed to set permissions on staged database backup: ${perm_error}; the previous backup was retained")
  elif ! stage_settings_archive "$tmp_settings_stage" "$tmp_settings_file" "$tmp_manifest_paths" >"$tmp_error_log" 2>&1; then
    tar_error=$(capture_error_summary)
    last_error=$(json_string "Failed to archive settings source $SETTINGS_SOURCE: ${tar_error}; the previous backup was retained")
  elif [ -n "$MAIL_ACTIONS_URL" ] && ! stage_mail_journal_snapshot "$tmp_mail_journal_file" >"$tmp_error_log" 2>&1; then
    mail_error=$(capture_error_summary)
    last_error=$(json_string "Failed to snapshot mail journal from mail-actions: ${mail_error}; the previous backup was retained")
  else
    finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    finished_json=$(json_string "$finished_at")
    if ! stage_manifest "$finished_at" "$mail_journal_rel" "$tmp_manifest_file" >"$tmp_error_log" 2>&1; then
      manifest_stage_error=$(capture_error_summary)
      last_error=$(json_string "Failed to stage backup manifest: ${manifest_stage_error}; the previous backup was retained")
    elif ! publish_database_dump "$tmp_db_dir" >"$tmp_error_log" 2>&1; then
      publish_db_error=$(capture_error_summary)
      handle_publish_failure "Failed to publish the database backup" "$publish_db_error"
    elif ! publish_settings_archive "$tmp_settings_file" >"$tmp_error_log" 2>&1; then
      publish_settings_error=$(capture_error_summary)
      handle_publish_failure "Failed to publish the settings backup" "$publish_settings_error"
    elif [ -n "$MAIL_ACTIONS_URL" ] && ! publish_mail_journal_snapshot "$tmp_mail_journal_file" >"$tmp_error_log" 2>&1; then
      publish_mail_error=$(capture_error_summary)
      handle_publish_failure "Failed to publish mail journal snapshot" "$publish_mail_error"
    elif ! publish_manifest "$tmp_manifest_file" >"$tmp_error_log" 2>&1; then
      manifest_error=$(capture_error_summary)
      handle_publish_failure "Failed to publish backup manifest" "$manifest_error"
    else
      cleanup_previous_backups
      LAST_SUCCESS_AT_JSON="$finished_json"
      write_status "idle" "$started_at" "$finished_at" "$LAST_SUCCESS_AT_JSON" null "$db_name_json" "$settings_name_json" "$mail_journal_name_json"
      remove_dir_safe "$tmp_settings_stage"
      rm -f "$tmp_manifest_paths" "$tmp_manifest_file" "$tmp_mail_journal_file" "$tmp_error_log"
      tmp_manifest_file=""
      tmp_mail_journal_file=""
      tmp_error_log=""
      return 0
    fi
  fi

  finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  write_status "error" "$started_at" "$finished_at" "$LAST_SUCCESS_AT_JSON" "$last_error" "$db_name_json" "$settings_name_json" "$mail_journal_name_json"
  rm -rf "$tmp_db_dir" "$tmp_settings_file" "$tmp_manifest_file" "$tmp_mail_journal_file" "$tmp_error_log"
  tmp_db_dir=""
  tmp_settings_file=""
  tmp_manifest_file=""
  tmp_mail_journal_file=""
  remove_dir_safe "$tmp_settings_stage"
  rm -f "$tmp_manifest_paths"
  tmp_error_log=""
  return 1
}

fresh_backup_remaining_seconds() {
  [ -f "$STATUS_PATH" ] || return 1
  grep -Eq '"status"[[:space:]]*:[[:space:]]*"idle"' "$STATUS_PATH" || return 1
  grep -Eq '"last_error"[[:space:]]*:[[:space:]]*null([[:space:],}]|$)' "$STATUS_PATH" || return 1

  [ -d "$DB_BACKUP_DIR" ] && [ -s "$DB_BACKUP_DIR/toc.dat" ] || return 1
  [ -s "$SETTINGS_ARCHIVE" ] || return 1
  [ -s "$MANIFEST_PATH" ] || return 1
  if [ -n "$MAIL_ACTIONS_URL" ]; then
    [ -s "$MAIL_JOURNAL_FILE" ] || return 1
  fi

  last_success_ts=$(sed -n 's/.*"last_success_at"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$STATUS_PATH" | head -n 1)
  case "$last_success_ts" in
    [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z)
      ;;
    *)
      return 1
      ;;
  esac

  if ! last_success_epoch=$(date -u -d "$last_success_ts" +%s 2>/dev/null); then
    if command -v python3 >/dev/null 2>&1; then
      if ! last_success_epoch=$(python3 -c '
import calendar, sys, time
print(int(calendar.timegm(time.strptime(sys.argv[1], "%Y-%m-%dT%H:%M:%SZ"))))
' "$last_success_ts" 2>/dev/null); then
        return 1
      fi
    else
      return 1
    fi
  fi

  case "$last_success_epoch" in
    ''|*[!0-9]*)
      return 1
      ;;
  esac

  now_epoch=$(date -u +%s)
  elapsed=$((now_epoch - last_success_epoch))
  [ "$elapsed" -ge 0 ] && [ "$elapsed" -lt "$INTERVAL_SECONDS" ] || return 1

  remaining=$((INTERVAL_SECONDS - elapsed))
  if [ "$remaining" -lt 1 ]; then
    remaining=1
  fi
  printf '%s\n' "$remaining"
  return 0
}

if [ "$BACKUP_RUN_ONCE" = "1" ]; then
  started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  run_backup_cycle "$started_at"
  exit $?
fi

if startup_sleep=$(fresh_backup_remaining_seconds); then
  printf 'backup-stager: recent backup is fresh; sleeping %ss before next cycle\n' "$startup_sleep" >&2
  sleep "$startup_sleep"
fi

while true; do
  started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  if run_backup_cycle "$started_at"; then
    sleep "$INTERVAL_SECONDS"
  else
    sleep 300
  fi
done
