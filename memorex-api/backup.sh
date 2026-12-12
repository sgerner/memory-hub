#!/bin/sh
set -eu

BACKUP_ROOT="${BACKUP_ROOT:-/backups}"
DB_BACKUP_DIR="${DB_BACKUP_DIR:-$BACKUP_ROOT/agentmemory-db}"
SETTINGS_SOURCE="${SETTINGS_SOURCE:-/settings}"
SETTINGS_ARCHIVE="${SETTINGS_ARCHIVE:-$BACKUP_ROOT/memory-hub-settings.tar.gz}"
STATUS_PATH="${STATUS_PATH:-/app/status/backup.json}"
MANIFEST_PATH="${MANIFEST_PATH:-$BACKUP_ROOT/manifest.json}"
INTERVAL_SECONDS="${BACKUP_INTERVAL_SECONDS:-86400}"
DB_READY_TIMEOUT_SECONDS="${BACKUP_DB_READY_TIMEOUT_SECONDS:-300}"
DB_DUMP_JOBS="${BACKUP_DB_DUMP_JOBS:-1}"
BACKUP_DIR_MODE="${BACKUP_DIR_MODE:-0755}"
BACKUP_FILE_MODE="${BACKUP_FILE_MODE:-0644}"
PGHOST="${PGHOST:-memory-db}"
PGPORT="${PGPORT:-5432}"
PGDATABASE="${PGDATABASE:-agentmemory}"
PGUSER="${PGUSER:-admin}"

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

case "$BACKUP_DIR_MODE" in
  [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7])
    ;;
  *)
    printf 'Warning: BACKUP_DIR_MODE=%s is invalid; defaulting to 0755\n' "$BACKUP_DIR_MODE" >&2
    BACKUP_DIR_MODE=0755
    ;;
esac

case "$BACKUP_FILE_MODE" in
  [0-7][0-7][0-7]|[0-7][0-7][0-7][0-7])
    ;;
  *)
    printf 'Warning: BACKUP_FILE_MODE=%s is invalid; defaulting to 0644\n' "$BACKUP_FILE_MODE" >&2
    BACKUP_FILE_MODE=0644
    ;;
esac

mkdir -p "$BACKUP_ROOT" "$(dirname "$STATUS_PATH")"

tmp_db_dir=""
tmp_settings_file=""
tmp_manifest_file=""
tmp_error_log=""
old_db_dir=""

cleanup() {
  [ -z "$tmp_db_dir" ] || rm -rf "$tmp_db_dir"
  [ -z "$tmp_settings_file" ] || rm -f "$tmp_settings_file"
  [ -z "$tmp_manifest_file" ] || rm -f "$tmp_manifest_file"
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
  tmp_status="$STATUS_PATH.tmp"

  cat > "$tmp_status" <<EOF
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
    "backup_root": "$BACKUP_ROOT"
  }
}
EOF
  chmod "$BACKUP_FILE_MODE" "$tmp_status"
  mv "$tmp_status" "$STATUS_PATH"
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
}

publish_database_dump() {
  new_dir="$1"
  set_staged_db_permissions "$new_dir" || return 1
  old_db_dir="$BACKUP_ROOT/.agentmemory-db.previous.$$.$(date +%s)"

  if [ -e "$DB_BACKUP_DIR" ]; then
    if ! mv "$DB_BACKUP_DIR" "$old_db_dir"; then
      old_db_dir=""
      return 1
    fi
  fi

  if ! mv "$new_dir" "$DB_BACKUP_DIR"; then
    if [ -e "$old_db_dir" ] && [ ! -e "$DB_BACKUP_DIR" ]; then
      if mv "$old_db_dir" "$DB_BACKUP_DIR"; then
        old_db_dir=""
      fi
    fi
    return 1
  fi

  tmp_db_dir=""
  rm -rf "$old_db_dir" || true
  old_db_dir=""
}

publish_settings_archive() {
  new_file="$1"

  chmod "$BACKUP_FILE_MODE" "$new_file" || return 1
  if ! mv "$new_file" "$SETTINGS_ARCHIVE"; then
    return 1
  fi

  tmp_settings_file=""
}

publish_manifest() {
  finished_at="$1"
  tmp_manifest_file="$MANIFEST_PATH.tmp"

  if ! cat > "$tmp_manifest_file" <<EOF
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
  "backup_root": "$BACKUP_ROOT"
}
EOF
  then
    rm -f "$tmp_manifest_file" || true
    tmp_manifest_file=""
    return 1
  fi

  if ! chmod "$BACKUP_FILE_MODE" "$tmp_manifest_file" || ! mv "$tmp_manifest_file" "$MANIFEST_PATH"; then
    rm -f "$tmp_manifest_file" || true
    tmp_manifest_file=""
    return 1
  fi

  tmp_manifest_file=""
}

run_backup_cycle() {
  started_at="$1"
  db_name_json=$(json_string "$(basename "$DB_BACKUP_DIR")")
  settings_name_json=$(json_string "$(basename "$SETTINGS_ARCHIVE")")
  last_error=null
  tmp_db_dir="$BACKUP_ROOT/.agentmemory-db.$$.tmp"
  tmp_settings_file="$BACKUP_ROOT/.memory-hub-settings.$$.tar.gz.tmp"
  tmp_error_log="$BACKUP_ROOT/.agentmemory-db.$$.log"

  rm -rf "$tmp_db_dir" "$tmp_settings_file" "$tmp_error_log"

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
    --compress=9 \
    --clean \
    --if-exists \
    --no-owner \
    --no-privileges >"$tmp_error_log" 2>&1; then
    dump_error=$(capture_error_summary)
    last_error=$(json_string "pg_dump failed: ${dump_error}; the previous backup was retained")
  elif ! pg_restore --list "$tmp_db_dir" >/dev/null 2>"$tmp_error_log"; then
    restore_error=$(capture_error_summary)
    last_error=$(json_string "pg_restore validation failed: ${restore_error}; the previous backup was retained")
  elif ! tar -czf "$tmp_settings_file" -C "$SETTINGS_SOURCE" . >"$tmp_error_log" 2>&1; then
    tar_error=$(capture_error_summary)
    last_error=$(json_string "Failed to archive settings source $SETTINGS_SOURCE: ${tar_error}; the previous backup was retained")
  elif ! publish_database_dump "$tmp_db_dir" >"$tmp_error_log" 2>&1; then
    publish_db_error=$(capture_error_summary)
    last_error=$(json_string "Failed to publish the database backup: ${publish_db_error}; the previous backup was retained")
  elif ! publish_settings_archive "$tmp_settings_file" >"$tmp_error_log" 2>&1; then
    publish_settings_error=$(capture_error_summary)
    last_error=$(json_string "Failed to publish the settings backup: ${publish_settings_error}")
  else
    finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    finished_json=$(json_string "$finished_at")
    if ! publish_manifest "$finished_at" >"$tmp_error_log" 2>&1; then
      manifest_error=$(capture_error_summary)
      last_error=$(json_string "Failed to publish backup manifest: ${manifest_error}")
    else
      LAST_SUCCESS_AT_JSON="$finished_json"
      write_status "idle" "$started_at" "$finished_at" "$LAST_SUCCESS_AT_JSON" null "$db_name_json" "$settings_name_json"
      rm -f "$tmp_error_log"
      tmp_error_log=""
      return 0
    fi
  fi

  finished_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  write_status "error" "$started_at" "$finished_at" "$LAST_SUCCESS_AT_JSON" "$last_error" "$db_name_json" "$settings_name_json"
  rm -rf "$tmp_db_dir" "$tmp_settings_file" "$tmp_error_log"
  tmp_db_dir=""
  tmp_settings_file=""
  tmp_error_log=""
  return 1
}

while true; do
  started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

  if run_backup_cycle "$started_at"; then
    sleep "$INTERVAL_SECONDS"
  else
    sleep 300
  fi
done
