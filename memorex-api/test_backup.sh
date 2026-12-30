#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BACKUP_SCRIPT="$SCRIPT_DIR/backup.sh"

umask 0022

RUN_DIR=$(mktemp -d)
chmod 755 "$RUN_DIR"
backup_pid=""
stub_pid=""

cleanup() {
  if [ -n "$backup_pid" ]; then
    kill -KILL "$backup_pid" 2>/dev/null || true
    wait "$backup_pid" 2>/dev/null || true
  fi
  if [ -n "$stub_pid" ]; then
    kill -KILL "$stub_pid" 2>/dev/null || true
    wait "$stub_pid" 2>/dev/null || true
  fi
  rm -rf "$RUN_DIR"
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

file_mode() {
  if stat -c '%a' "$1" >/dev/null 2>&1; then
    stat -c '%a' "$1"
  else
    stat -f '%Lp' "$1"
  fi
}

file_owner() {
  if stat -c '%u:%g' "$1" >/dev/null 2>&1; then
    stat -c '%u:%g' "$1"
  else
    stat -f '%u:%g' "$1"
  fi
}

assert_mode() {
  path="$1"
  expected="$2"
  actual=$(file_mode "$path")
  if [ "$actual" != "$expected" ]; then
    printf 'FAIL: expected mode %s on %s, got %s\n' "$expected" "$path" "$actual" >&2
    exit 1
  fi
}

assert_owner() {
  path="$1"
  expected="$2"
  actual=$(file_owner "$path")
  if [ "$actual" != "$expected" ]; then
    printf 'FAIL: expected owner %s on %s, got %s\n' "$expected" "$path" "$actual" >&2
    exit 1
  fi
}

list_tar_entries_numeric() {
  archive="$1"
  if tar --numeric-owner -tvzf "$archive" 2>/dev/null; then
    return 0
  fi
  tar -tvzf "$archive"
}

assert_archive_owner() {
  archive="$1"
  expected_owner="$2"
  listing=$(list_tar_entries_numeric "$archive")
  if [ -z "$listing" ]; then
    printf 'FAIL: archive %s is empty\n' "$archive" >&2
    exit 1
  fi
  bad_entries=$(printf '%s\n' "$listing" | awk -v expected="$expected_owner" '$2 != expected { print }')
  if [ -n "$bad_entries" ]; then
    printf 'FAIL: expected all entries in %s to be owned by %s, got:\n%s\n' "$archive" "$expected_owner" "$bad_entries" >&2
    exit 1
  fi
}

run_as_uid_gid() {
  target_uid="$1"
  target_gid="$2"
  shift 2
  if command -v setpriv >/dev/null 2>&1; then
    setpriv --reuid="$target_uid" --regid="$target_gid" --clear-groups -- "$@"
  elif command -v su-exec >/dev/null 2>&1; then
    su-exec "$target_uid:$target_gid" "$@"
  elif command -v gosu >/dev/null 2>&1; then
    gosu "$target_uid:$target_gid" "$@"
  elif command -v chroot >/dev/null 2>&1; then
    chroot --userspec="$target_uid:$target_gid" / "$@"
  else
    printf 'FAIL: no helper available to switch to %s:%s\n' "$target_uid" "$target_gid" >&2
    exit 1
  fi
}

mkdir -p "$RUN_DIR/bin" "$RUN_DIR/backups" "$RUN_DIR/settings" "$RUN_DIR/email-worker"
chmod 755 "$RUN_DIR/backups" "$RUN_DIR/settings" "$RUN_DIR/email-worker"

printf '{"api_key":"canary-secret"}\n' > "$RUN_DIR/settings/secrets.json"
chmod 600 "$RUN_DIR/settings/secrets.json"
printf '{"sources":["docs"]}\n' > "$RUN_DIR/settings/documents.json"
chmod 644 "$RUN_DIR/settings/documents.json"
printf '[{"id":"acct-1"}]\n' > "$RUN_DIR/email-worker/accounts.json"
chmod 644 "$RUN_DIR/email-worker/accounts.json"

cat > "$RUN_DIR/bin/pg_isready" <<'EOF'
#!/bin/sh
exit 0
EOF

cat > "$RUN_DIR/bin/pg_dump" <<'EOF'
#!/bin/sh
set -eu
if [ -n "${PG_DUMP_ARGS_FILE:-}" ]; then
  printf '%s\n' "$@" > "$PG_DUMP_ARGS_FILE"
fi
out_dir=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --file)
      out_dir="$2"
      shift 2
      ;;
    --file=*)
      out_dir="${1#--file=}"
      shift
      ;;
    *)
      shift
      ;;
  esac
done

[ -n "$out_dir" ] || exit 1
mkdir -p "$out_dir"
gen="${PG_DUMP_GENERATION:-v1}"
printf 'PGDMP-stub-toc-%s\n' "$gen" > "$out_dir/toc.dat"
printf 'PGDMP-stub-table-%s\n' "$gen" > "$out_dir/1234.dat.gz"
# Deliberately set permissive modes to verify explicit chmod hardening in backup.sh
chmod 755 "$out_dir"
chmod 644 "$out_dir/toc.dat" "$out_dir/1234.dat.gz"
EOF

cat > "$RUN_DIR/bin/pg_restore" <<'EOF'
#!/bin/sh
set -eu
target=""
for arg in "$@"; do
  target="$arg"
done
[ -f "$target/toc.dat" ]
EOF

cat > "$RUN_DIR/bin/sleep" <<'EOF'
#!/bin/sh
exec /bin/sleep 1
EOF

chmod +x \
  "$RUN_DIR/bin/pg_isready" \
  "$RUN_DIR/bin/pg_dump" \
  "$RUN_DIR/bin/pg_restore" \
  "$RUN_DIR/bin/sleep"

IS_ROOT=0
if [ "$(id -u)" -eq 0 ]; then
  IS_ROOT=1
fi

if [ "$IS_ROOT" -eq 1 ]; then
  # Pre-populate legacy root-owned artifacts to verify upgrade handoff
  mkdir -p "$RUN_DIR/backups/agentmemory-db"
  printf 'legacy-root-dump\n' > "$RUN_DIR/backups/agentmemory-db/legacy.dat"
  chmod 700 "$RUN_DIR/backups/agentmemory-db"
  chmod 600 "$RUN_DIR/backups/agentmemory-db/legacy.dat"
  printf 'legacy-root-archive\n' > "$RUN_DIR/backups/memory-hub-settings.tar.gz"
  chmod 600 "$RUN_DIR/backups/memory-hub-settings.tar.gz"
  chown -R 0:0 "$RUN_DIR/backups/agentmemory-db" "$RUN_DIR/backups/memory-hub-settings.tar.gz"
  TEST_OWNER_UID=1000
  TEST_OWNER_GID=1000
else
  TEST_OWNER_UID=$(id -u)
  TEST_OWNER_GID=$(id -g)
fi

PATH="$RUN_DIR/bin:$PATH" \
  BACKUP_ROOT="$RUN_DIR/backups" \
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$RUN_DIR/status/backup.json" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  PGPASSWORD="inert-test-password" \
  /bin/sh "$BACKUP_SCRIPT" &
backup_pid=$!

attempts=0
while [ ! -f "$RUN_DIR/backups/manifest.json" ] || [ ! -f "$RUN_DIR/status/backup.json" ]; do
  attempts=$((attempts + 1))
  if [ "$attempts" -ge 100 ]; then
    printf 'FAIL: timed out waiting for backup cycle artifacts\n' >&2
    exit 1
  fi
  /bin/sleep 0.1
done

kill -KILL "$backup_pid" 2>/dev/null || true
wait "$backup_pid" 2>/dev/null || true
backup_pid=""

assert_mode "$RUN_DIR/backups" "711"
assert_owner "$RUN_DIR/backups" "$TEST_OWNER_UID:$TEST_OWNER_GID"
assert_mode "$RUN_DIR/backups/memory-hub-settings.tar.gz" "600"
assert_owner "$RUN_DIR/backups/memory-hub-settings.tar.gz" "$TEST_OWNER_UID:$TEST_OWNER_GID"
assert_mode "$RUN_DIR/backups/agentmemory-db" "700"
assert_owner "$RUN_DIR/backups/agentmemory-db" "$TEST_OWNER_UID:$TEST_OWNER_GID"
assert_mode "$RUN_DIR/backups/agentmemory-db/toc.dat" "600"
assert_owner "$RUN_DIR/backups/agentmemory-db/toc.dat" "$TEST_OWNER_UID:$TEST_OWNER_GID"
assert_mode "$RUN_DIR/backups/agentmemory-db/1234.dat.gz" "600"
assert_owner "$RUN_DIR/backups/agentmemory-db/1234.dat.gz" "$TEST_OWNER_UID:$TEST_OWNER_GID"
assert_mode "$RUN_DIR/backups/manifest.json" "644"
assert_owner "$RUN_DIR/backups/manifest.json" "$TEST_OWNER_UID:$TEST_OWNER_GID"
tar -tzf "$RUN_DIR/backups/memory-hub-settings.tar.gz" | grep -qx email-worker/accounts.json
assert_mode "$RUN_DIR/status" "755"
assert_mode "$RUN_DIR/status/backup.json" "644"
assert_owner "$RUN_DIR/status/backup.json" "$TEST_OWNER_UID:$TEST_OWNER_GID"

if [ -e "$RUN_DIR/backups/agentmemory-db/legacy.dat" ]; then
  printf 'FAIL: legacy root-owned dump file was not replaced\n' >&2
  exit 1
fi

if ! grep -q '"status": "idle"' "$RUN_DIR/status/backup.json"; then
  printf 'FAIL: expected idle status in %s\n' "$RUN_DIR/status/backup.json" >&2
  cat "$RUN_DIR/status/backup.json" >&2
  exit 1
fi

if ! tar -tzf "$RUN_DIR/backups/memory-hub-settings.tar.gz" | grep -q 'secrets.json'; then
  printf 'FAIL: expected secrets.json in settings archive\n' >&2
  exit 1
fi

if [ "$IS_ROOT" -eq 1 ]; then
  assert_archive_owner "$RUN_DIR/backups/memory-hub-settings.tar.gz" "1000/1000"

  # Verify invalid BACKUP_OWNER_UID/GID warn and fall back to 1000:1000
  invalid_err="$RUN_DIR/invalid-owner.err"
  PATH="$RUN_DIR/bin:$PATH" \
    BACKUP_ROOT="$RUN_DIR/backups-invalid" \
    SETTINGS_SOURCE="$RUN_DIR/settings" \
    EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
    STATUS_PATH="$RUN_DIR/status/backup-invalid.json" \
    BACKUP_OWNER_UID="not-a-uid" \
    BACKUP_OWNER_GID="-5" \
    BACKUP_RUN_ONCE=1 \
    PGPASSWORD="inert-test-password" \
    /bin/sh "$BACKUP_SCRIPT" 2>"$invalid_err"

  grep -q 'Warning: BACKUP_OWNER_UID=not-a-uid is invalid; defaulting to 1000' "$invalid_err"
  grep -q 'Warning: BACKUP_OWNER_GID=-5 is invalid; defaulting to 1000' "$invalid_err"
  assert_owner "$RUN_DIR/backups-invalid/agentmemory-db" "1000:1000"
  assert_owner "$RUN_DIR/backups-invalid/memory-hub-settings.tar.gz" "1000:1000"
  assert_archive_owner "$RUN_DIR/backups-invalid/memory-hub-settings.tar.gz" "1000/1000"

  # Non-root operator (UID 1000) can list backups/, traverse agentmemory-db/, and extract settings archive
  run_as_uid_gid 1000 1000 ls "$RUN_DIR/backups" >/dev/null
  run_as_uid_gid 1000 1000 find "$RUN_DIR/backups/agentmemory-db" -type f >/dev/null
  run_as_uid_gid 1000 1000 cat "$RUN_DIR/backups/agentmemory-db/toc.dat" >/dev/null

  RESTORE_NONROOT="$RUN_DIR/restore-nonroot"
  mkdir -p "$RESTORE_NONROOT"
  chown 1000:1000 "$RESTORE_NONROOT"
  chmod 755 "$RESTORE_NONROOT"

  run_as_uid_gid 1000 1000 tar -xzf "$RUN_DIR/backups/memory-hub-settings.tar.gz" -C "$RESTORE_NONROOT"
  run_as_uid_gid 1000 1000 cat "$RESTORE_NONROOT/settings/documents.json" >/dev/null
  run_as_uid_gid 1000 1000 cat "$RESTORE_NONROOT/email-worker/accounts.json" >/dev/null
  run_as_uid_gid 1000 1000 /bin/sh -c "printf '{}' > '$RESTORE_NONROOT/settings/documents.json.tmp'"
  run_as_uid_gid 1000 1000 /bin/sh -c "printf '[]' > '$RESTORE_NONROOT/email-worker/accounts.json.tmp'"

  # Root extraction preserves 1000:1000 ownership so memory-dashboard (UID 1000) can read and write
  RESTORE_ROOT="$RUN_DIR/restore-root"
  mkdir -p "$RESTORE_ROOT"
  chmod 755 "$RESTORE_ROOT"
  tar -xzf "$RUN_DIR/backups/memory-hub-settings.tar.gz" -C "$RESTORE_ROOT"
  assert_owner "$RESTORE_ROOT/settings" "1000:1000"
  assert_owner "$RESTORE_ROOT/settings/documents.json" "1000:1000"
  assert_owner "$RESTORE_ROOT/email-worker" "1000:1000"
  assert_owner "$RESTORE_ROOT/email-worker/accounts.json" "1000:1000"
  run_as_uid_gid 1000 1000 cat "$RESTORE_ROOT/settings/documents.json" >/dev/null
  run_as_uid_gid 1000 1000 cat "$RESTORE_ROOT/email-worker/accounts.json" >/dev/null
  run_as_uid_gid 1000 1000 /bin/sh -c "printf '{}' > '$RESTORE_ROOT/settings/documents.json.tmp'"
  run_as_uid_gid 1000 1000 /bin/sh -c "printf '[]' > '$RESTORE_ROOT/email-worker/accounts.json.tmp'"

  # Unrelated non-root UID (65534) is denied access to agentmemory-db/ and settings archive,
  # while still able to traverse backups/ (0711) to read manifest.json (0644)
  if run_as_uid_gid 65534 65534 ls "$RUN_DIR/backups/agentmemory-db" >/dev/null 2>&1; then
    printf 'FAIL: unrelated UID 65534 should not be able to list agentmemory-db/\n' >&2
    exit 1
  fi
  if run_as_uid_gid 65534 65534 cat "$RUN_DIR/backups/agentmemory-db/toc.dat" >/dev/null 2>&1; then
    printf 'FAIL: unrelated UID 65534 should not be able to read agentmemory-db/toc.dat\n' >&2
    exit 1
  fi
  if run_as_uid_gid 65534 65534 cat "$RUN_DIR/backups/memory-hub-settings.tar.gz" >/dev/null 2>&1; then
    printf 'FAIL: unrelated UID 65534 should not be able to read memory-hub-settings.tar.gz\n' >&2
    exit 1
  fi
  run_as_uid_gid 65534 65534 cat "$RUN_DIR/backups/manifest.json" >/dev/null

  # Custom BACKUP_OWNER_UID/GID (2000:2000) keeps manifest.json readable by dashboard UID 1000
  PATH="$RUN_DIR/bin:$PATH" \
    BACKUP_ROOT="$RUN_DIR/backups-custom" \
    SETTINGS_SOURCE="$RUN_DIR/settings" \
    EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
    STATUS_PATH="$RUN_DIR/status/backup-custom.json" \
    BACKUP_OWNER_UID=2000 \
    BACKUP_OWNER_GID=2000 \
    BACKUP_RUN_ONCE=1 \
    PGPASSWORD="inert-test-password" \
    /bin/sh "$BACKUP_SCRIPT"

  assert_mode "$RUN_DIR/backups-custom" "711"
  assert_owner "$RUN_DIR/backups-custom" "2000:2000"
  assert_owner "$RUN_DIR/backups-custom/agentmemory-db" "2000:2000"
  assert_owner "$RUN_DIR/backups-custom/memory-hub-settings.tar.gz" "2000:2000"
  assert_owner "$RUN_DIR/backups-custom/manifest.json" "2000:2000"
  assert_archive_owner "$RUN_DIR/backups-custom/memory-hub-settings.tar.gz" "2000/2000"
  run_as_uid_gid 1000 1000 cat "$RUN_DIR/backups-custom/manifest.json" >/dev/null
  if run_as_uid_gid 1000 1000 cat "$RUN_DIR/backups-custom/memory-hub-settings.tar.gz" >/dev/null 2>&1; then
    printf 'FAIL: UID 1000 should not read archive owned by UID 2000\n' >&2
    exit 1
  fi

fi

if [ -e "$RUN_DIR/backups/mail-journal" ]; then
  printf 'FAIL: unexpected mail-journal directory when MAIL_ACTIONS_URL is unset\n' >&2
  exit 1
fi

if grep -q '"mail_journal"' "$RUN_DIR/backups/manifest.json" || grep -q '"mail_journal_dump"' "$RUN_DIR/status/backup.json"; then
  printf 'FAIL: unexpected mail_journal metadata when MAIL_ACTIONS_URL is unset\n' >&2
  exit 1
fi

# Verify mail-journal snapshot integration when MAIL_ACTIONS_URL is set
MAIL_RUN_DIR="$RUN_DIR/with-mail"
mkdir -p "$MAIL_RUN_DIR/backups" "$MAIL_RUN_DIR/status"
MAIL_ADMIN_TOKEN="test-mail-admin-token-0123456789abcdef"
STUB_MODE_FILE="$MAIL_RUN_DIR/stub-mode"
STUB_PORT_FILE="$MAIL_RUN_DIR/stub-port"
STUB_DB_FILE="$MAIL_RUN_DIR/source.sqlite"

printf 'ok\n' > "$STUB_MODE_FILE"

python3 - "$STUB_DB_FILE" "$STUB_MODE_FILE" "$STUB_PORT_FILE" "$MAIL_ADMIN_TOKEN" <<'PY' &
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

db_path, mode_path, port_path, expected_token = sys.argv[1:5]

conn = sqlite3.connect(db_path)
conn.execute("CREATE TABLE actions (action_id TEXT PRIMARY KEY, status TEXT)")
conn.execute("INSERT INTO actions (action_id, status) VALUES ('act-1', 'completed')")
conn.commit()
conn.close()

with open(db_path, "rb") as fh:
    sqlite_bytes = fh.read()

v2_db_path = db_path + ".v2"
conn2 = sqlite3.connect(v2_db_path)
conn2.execute("CREATE TABLE actions (action_id TEXT PRIMARY KEY, status TEXT)")
conn2.execute("INSERT INTO actions (action_id, status) VALUES ('act-1', 'completed')")
conn2.execute("INSERT INTO actions (action_id, status) VALUES ('act-2', 'completed')")
conn2.commit()
conn2.close()

with open(v2_db_path, "rb") as fh:
    sqlite_v2_bytes = fh.read()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/backup":
            self.send_response(404)
            self.end_headers()
            return
        if self.headers.get("Authorization") != f"Bearer {expected_token}":
            self.send_response(403)
            self.end_headers()
            return
        mode = open(mode_path, "r", encoding="utf-8").read().strip()
        if mode == "fail":
            body = b'{"detail":"mail-actions unavailable"}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if mode == "corrupt":
            body = b"not-a-valid-sqlite-database"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        payload = sqlite_v2_bytes if mode == "v2" else sqlite_bytes
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


server = HTTPServer(("127.0.0.1", 0), Handler)
with open(port_path, "w", encoding="utf-8") as fh:
    fh.write(str(server.server_address[1]))
server.serve_forever()
PY
stub_pid=$!

attempts=0
while [ ! -s "$STUB_PORT_FILE" ]; do
  attempts=$((attempts + 1))
  if [ "$attempts" -ge 100 ]; then
    printf 'FAIL: timed out waiting for stub mail-actions server\n' >&2
    exit 1
  fi
  /bin/sleep 0.1
done
STUB_PORT=$(cat "$STUB_PORT_FILE")

PATH="$RUN_DIR/bin:$PATH" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$MAIL_RUN_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$MAIL_RUN_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT"

assert_mode "$MAIL_RUN_DIR/backups/mail-journal" "700"
assert_mode "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" "600"
assert_owner "$MAIL_RUN_DIR/backups/mail-journal" "$TEST_OWNER_UID:$TEST_OWNER_GID"
assert_owner "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" "$TEST_OWNER_UID:$TEST_OWNER_GID"
if ! cmp -s "$STUB_DB_FILE" "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite"; then
  printf 'FAIL: mail-journal snapshot does not match stub database (retained copy expected on failure runs)\n' >&2
  exit 1
fi

python3 - "$MAIL_RUN_DIR/backups/manifest.json" "$MAIL_RUN_DIR/status/backup.json" "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" <<'PY'
import hashlib
import json
import sys

manifest_path, status_path, sqlite_path = sys.argv[1:4]
manifest = json.load(open(manifest_path, "r", encoding="utf-8"))
status = json.load(open(status_path, "r", encoding="utf-8"))
expected_sha = hashlib.sha256(open(sqlite_path, "rb").read()).hexdigest()

mj = manifest.get("mail_journal")
assert isinstance(mj, dict), f"missing mail_journal in manifest: {manifest}"
assert mj.get("file") == "mail-journal/actions.sqlite", mj
assert isinstance(mj.get("captured_at"), str) and mj["captured_at"], mj
assert mj.get("sha256") == expected_sha, (mj.get("sha256"), expected_sha)

assert status.get("status") == "idle", status
assert status.get("details", {}).get("mail_journal_dump") == "mail-journal/actions.sqlite", status
PY

# Failure retention: HTTP 503 retains previous actions.sqlite and records actionable error
printf 'fail\n' > "$STUB_MODE_FILE"
if PATH="$RUN_DIR/bin:$PATH" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$MAIL_RUN_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$MAIL_RUN_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1; then
  printf 'FAIL: expected backup.sh to fail when mail-actions returns 503\n' >&2
  exit 1
fi

assert_mode "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" "600"
if ! cmp -s "$STUB_DB_FILE" "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite"; then
  printf 'FAIL: mail-journal snapshot does not match stub database (retained copy expected on failure runs)\n' >&2
  exit 1
fi

python3 - "$MAIL_RUN_DIR/status/backup.json" <<'PY'
import json
import sys

status = json.load(open(sys.argv[1], "r", encoding="utf-8"))
assert status.get("status") == "error", status
err = status.get("last_error") or ""
assert "mail-actions" in err and "retained" in err, err
assert status.get("details", {}).get("mail_journal_dump") == "mail-journal/actions.sqlite", status
PY

# Failure retention: corrupt non-SQLite response retains previous actions.sqlite
printf 'corrupt\n' > "$STUB_MODE_FILE"
if PATH="$RUN_DIR/bin:$PATH" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$MAIL_RUN_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$MAIL_RUN_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1; then
  printf 'FAIL: expected backup.sh to fail on non-SQLite payload\n' >&2
  exit 1
fi

assert_mode "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" "600"
if ! cmp -s "$STUB_DB_FILE" "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite"; then
  printf 'FAIL: mail-journal snapshot does not match stub database (retained copy expected on failure runs)\n' >&2
  exit 1
fi

# Sidecar cleanup: stale -wal and -shm files are removed when a fresh snapshot is published
printf 'stale-wal\n' > "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite-wal"
printf 'stale-shm\n' > "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite-shm"
printf 'ok\n' > "$STUB_MODE_FILE"
PATH="$RUN_DIR/bin:$PATH" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$MAIL_RUN_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$MAIL_RUN_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT"

assert_mode "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" "600"
if [ -e "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite-wal" ] || [ -e "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite-shm" ]; then
  printf 'FAIL: expected stale mail-journal -wal and -shm sidecars to be removed on publish\n' >&2
  exit 1
fi

# Verify no .previous.* sibling paths remain after successful cycles
assert_no_previous_siblings() {
  check_root="$1"
  leftover=$(find "$check_root" -name '*.previous.*' 2>/dev/null || true)
  if [ -n "$leftover" ]; then
    printf 'FAIL: unexpected .previous.* sibling paths under %s:\n%s\n' "$check_root" "$leftover" >&2
    exit 1
  fi
}

assert_no_previous_siblings "$RUN_DIR/backups"
assert_no_previous_siblings "$MAIL_RUN_DIR/backups"

# Publish-phase rollback fault-injection tests
ROLLBACK_DIR="$RUN_DIR/rollback"
FAULT_BIN="$ROLLBACK_DIR/fault-bin"
V1_REF="$ROLLBACK_DIR/v1-ref"
mkdir -p "$ROLLBACK_DIR/backups" "$ROLLBACK_DIR/status" "$ROLLBACK_DIR/settings" "$FAULT_BIN" "$V1_REF"
cp "$RUN_DIR/settings/secrets.json" "$ROLLBACK_DIR/settings/secrets.json"
printf '{"sources":["docs-v1"]}\n' > "$ROLLBACK_DIR/settings/documents.json"

REAL_MV=$(command -v mv)
cat > "$FAULT_BIN/mv" <<EOF
#!/bin/sh
set -eu
src=""
dst=""
for arg in "\$@"; do
  src="\$dst"
  dst="\$arg"
done
if [ -n "\${FAIL_MV_TARGET:-}" ] && [ "\$dst" = "\$FAIL_MV_TARGET" ]; then
  case "\$src" in
    *.previous.*)
      ;;
    *)
      printf 'simulated mv failure publishing %s\n' "\$dst" >&2
      exit 1
      ;;
  esac
fi
if [ -n "\${FAIL_MV_ROLLBACK_TARGET:-}" ] && [ "\$dst" = "\$FAIL_MV_ROLLBACK_TARGET" ]; then
  case "\$src" in
    *.previous.*)
      printf 'simulated mv failure rolling back %s\n' "\$dst" >&2
      exit 1
      ;;
  esac
fi
exec "$REAL_MV" "\$@"
EOF
chmod +x "$FAULT_BIN/mv"

# Seed V1 backup cycle
printf 'ok\n' > "$STUB_MODE_FILE"
PATH="$RUN_DIR/bin:$PATH" \
  PG_DUMP_GENERATION="v1" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$ROLLBACK_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$ROLLBACK_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$ROLLBACK_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT"

assert_no_previous_siblings "$ROLLBACK_DIR/backups"

cp "$ROLLBACK_DIR/backups/agentmemory-db/toc.dat" "$V1_REF/toc.dat"
cp "$ROLLBACK_DIR/backups/agentmemory-db/1234.dat.gz" "$V1_REF/1234.dat.gz"
cp "$ROLLBACK_DIR/backups/memory-hub-settings.tar.gz" "$V1_REF/memory-hub-settings.tar.gz"
cp "$ROLLBACK_DIR/backups/mail-journal/actions.sqlite" "$V1_REF/actions.sqlite"
cp "$ROLLBACK_DIR/backups/manifest.json" "$V1_REF/manifest.json"

assert_v1_intact() {
  label="$1"
  for pair in \
    "agentmemory-db/toc.dat:toc.dat" \
    "agentmemory-db/1234.dat.gz:1234.dat.gz" \
    "memory-hub-settings.tar.gz:memory-hub-settings.tar.gz" \
    "mail-journal/actions.sqlite:actions.sqlite" \
    "manifest.json:manifest.json"
  do
    rel="${pair%%:*}"
    ref="${pair#*:}"
    if ! cmp -s "$V1_REF/$ref" "$ROLLBACK_DIR/backups/$rel"; then
      printf 'FAIL (%s): %s was not restored to V1\n' "$label" "$rel" >&2
      exit 1
    fi
  done
  assert_no_previous_siblings "$ROLLBACK_DIR/backups"
}

# Switch inputs to V2 so any leaked V2 artifact is detected
printf '{"sources":["docs-v2"]}\n' > "$ROLLBACK_DIR/settings/documents.json"
printf 'v2\n' > "$STUB_MODE_FILE"

for target_spec in \
  "publish_settings_archive:$ROLLBACK_DIR/backups/memory-hub-settings.tar.gz" \
  "publish_mail_journal_snapshot:$ROLLBACK_DIR/backups/mail-journal/actions.sqlite" \
  "publish_manifest:$ROLLBACK_DIR/backups/manifest.json"
do
  case_name="${target_spec%%:*}"
  fail_target="${target_spec#*:}"
  if PATH="$FAULT_BIN:$RUN_DIR/bin:$PATH" \
    FAIL_MV_TARGET="$fail_target" \
    PG_DUMP_GENERATION="v2" \
    BACKUP_RUN_ONCE=1 \
    BACKUP_ROOT="$ROLLBACK_DIR/backups" \
    BACKUP_OWNER_UID="$TEST_OWNER_UID" \
    BACKUP_OWNER_GID="$TEST_OWNER_GID" \
    SETTINGS_SOURCE="$ROLLBACK_DIR/settings" \
    EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
    STATUS_PATH="$ROLLBACK_DIR/status/backup.json" \
    PGPASSWORD="inert-test-password" \
    MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
    MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
    /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1; then
    printf 'FAIL (%s): expected backup.sh to exit non-zero on injected mv failure\n' "$case_name" >&2
    exit 1
  fi

  assert_v1_intact "$case_name"
  python3 - "$ROLLBACK_DIR/status/backup.json" "$case_name" <<'PY'
import json
import sys

status = json.load(open(sys.argv[1], "r", encoding="utf-8"))
case_name = sys.argv[2]
assert status.get("status") == "error", (case_name, status)
err = status.get("last_error") or ""
assert "rollback succeeded" in err and "previous backup was retained" in err, (case_name, err)
assert "partial publish" not in err and "rollback failed" not in err, (case_name, err)
PY
done

# Sidecar cleanup failure after publishing the new SQLite file must trigger rollback.
SIDECAR_BLOCKER="$ROLLBACK_DIR/backups/mail-journal/actions.sqlite-wal"
mkdir -p "$SIDECAR_BLOCKER"
printf 'keep sidecar directory\n' > "$SIDECAR_BLOCKER/sentinel"
if PATH="$RUN_DIR/bin:$PATH" \
  PG_DUMP_GENERATION="v2" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$ROLLBACK_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$ROLLBACK_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$ROLLBACK_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1; then
  printf 'FAIL (mail_sidecar_cleanup): expected backup.sh to fail when a sidecar path is a directory\n' >&2
  exit 1
fi

assert_v1_intact "mail_sidecar_cleanup"
if [ ! -f "$SIDECAR_BLOCKER/sentinel" ]; then
  printf 'FAIL (mail_sidecar_cleanup): expected sidecar blocker directory to remain intact\n' >&2
  exit 1
fi
python3 - "$ROLLBACK_DIR/status/backup.json" <<'PY'
import json
import sys

status = json.load(open(sys.argv[1], "r", encoding="utf-8"))
assert status.get("status") == "error", status
err = status.get("last_error") or ""
assert "rollback succeeded" in err and "previous backup was retained" in err, err
assert "partial publish" not in err and "rollback failed" not in err, err
PY
rm -rf "$SIDECAR_BLOCKER"

# Failed rollback records explicit partial-publish error without claiming retention
if PATH="$FAULT_BIN:$RUN_DIR/bin:$PATH" \
  FAIL_MV_TARGET="$ROLLBACK_DIR/backups/manifest.json" \
  FAIL_MV_ROLLBACK_TARGET="$ROLLBACK_DIR/backups/agentmemory-db" \
  PG_DUMP_GENERATION="v2" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$ROLLBACK_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$ROLLBACK_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$ROLLBACK_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1; then
  printf 'FAIL (rollback_failure): expected backup.sh to exit non-zero\n' >&2
  exit 1
fi

python3 - "$ROLLBACK_DIR/status/backup.json" <<'PY'
import json
import sys

status = json.load(open(sys.argv[1], "r", encoding="utf-8"))
assert status.get("status") == "error", status
err = status.get("last_error") or ""
assert "partial publish" in err and "rollback failed" in err, err
assert "retained" not in err, err
PY

# Fresh install publish failure removes newly created targets that had no prior copy
FRESH_DIR="$RUN_DIR/fresh-rollback"
mkdir -p "$FRESH_DIR/backups" "$FRESH_DIR/status"
if PATH="$FAULT_BIN:$RUN_DIR/bin:$PATH" \
  FAIL_MV_TARGET="$FRESH_DIR/backups/manifest.json" \
  PG_DUMP_GENERATION="v2" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$FRESH_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$ROLLBACK_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$FRESH_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1; then
  printf 'FAIL (fresh_rollback): expected backup.sh to exit non-zero\n' >&2
  exit 1
fi

for absent_path in \
  "$FRESH_DIR/backups/agentmemory-db" \
  "$FRESH_DIR/backups/memory-hub-settings.tar.gz" \
  "$FRESH_DIR/backups/mail-journal/actions.sqlite" \
  "$FRESH_DIR/backups/mail-journal" \
  "$FRESH_DIR/backups/manifest.json"
do
  if [ -e "$absent_path" ]; then
    printf 'FAIL (fresh_rollback): newly created %s was not removed on rollback\n' "$absent_path" >&2
    exit 1
  fi
done
assert_no_previous_siblings "$FRESH_DIR/backups"

kill -KILL "$stub_pid" 2>/dev/null || true
wait "$stub_pid" 2>/dev/null || true
stub_pid=""

# Verify worker recovery ledgers and pending sidecars are staged, manifest-listed,
# restored with mode 0600 and configured ownership, and transient/stub files are excluded
RECOVERY_DIR="$RUN_DIR/worker-recovery"
mkdir -p \
  "$RECOVERY_DIR/backups" \
  "$RECOVERY_DIR/status" \
  "$RECOVERY_DIR/settings" \
  "$RECOVERY_DIR/email-worker" \
  "$RECOVERY_DIR/docs-worker" \
  "$RECOVERY_DIR/obsidian-worker" \
  "$RECOVERY_DIR/github-worker"

printf '{"api_key":"recovery-secret"}\n' > "$RECOVERY_DIR/settings/secrets.json"
printf '{"sources":["docs"]}\n' > "$RECOVERY_DIR/settings/documents.json"
printf '[{"id":"acct-1"}]\n' > "$RECOVERY_DIR/email-worker/accounts.json"
printf '{"uid_cursor":42}\n' > "$RECOVERY_DIR/email-worker/state.json"
printf '[{"uid":41,"reason":"422"}]\n' > "$RECOVERY_DIR/email-worker/dead-letter.json"
printf '{"cursor":"msg-10","pending":["msg-11"]}\n' > "$RECOVERY_DIR/email-worker/header-repair-state.json"
printf '{"files":{"a.md":"h1"}}\n' > "$RECOVERY_DIR/docs-worker/state.json"
printf 'docs/in-flight.md\n' > "$RECOVERY_DIR/docs-worker/state.pending"
printf '{"files":{"note.md":"h2"}}\n' > "$RECOVERY_DIR/obsidian-worker/state.json"
printf 'vault/in-flight.md\n' > "$RECOVERY_DIR/obsidian-worker/state.pending"
printf '{"repos":{"org/repo":"sha1"}}\n' > "$RECOVERY_DIR/github-worker/state.json"
printf 'org/repo/README.md\n' > "$RECOVERY_DIR/github-worker/state.pending"

# Deliberately permissive source modes to confirm archive hardening to 0600
chmod 644 \
  "$RECOVERY_DIR/email-worker/accounts.json" \
  "$RECOVERY_DIR/email-worker/state.json" \
  "$RECOVERY_DIR/email-worker/dead-letter.json" \
  "$RECOVERY_DIR/email-worker/header-repair-state.json" \
  "$RECOVERY_DIR/docs-worker/state.json" \
  "$RECOVERY_DIR/docs-worker/state.pending" \
  "$RECOVERY_DIR/obsidian-worker/state.json" \
  "$RECOVERY_DIR/obsidian-worker/state.pending" \
  "$RECOVERY_DIR/github-worker/state.json" \
  "$RECOVERY_DIR/github-worker/state.pending"

# Transient atomic-write .tmp files and Docker bind-mount settings.json stubs must be excluded
printf '{"tmp":true}\n' > "$RECOVERY_DIR/email-worker/state.json.tmp"
printf '{"tmp":true}\n' > "$RECOVERY_DIR/email-worker/dead-letter.json.tmp"
printf 'tmp\n' > "$RECOVERY_DIR/docs-worker/state.pending.tmp"
printf 'tmp\n' > "$RECOVERY_DIR/obsidian-worker/state.json.tmp"
printf 'tmp\n' > "$RECOVERY_DIR/github-worker/state.pending.tmp"
printf '{"stub":"email"}\n' > "$RECOVERY_DIR/email-worker/settings.json"
printf '{"stub":"docs"}\n' > "$RECOVERY_DIR/docs-worker/settings.json"
printf '{"stub":"obsidian"}\n' > "$RECOVERY_DIR/obsidian-worker/settings.json"
printf '{"stub":"github"}\n' > "$RECOVERY_DIR/github-worker/settings.json"

PATH="$RUN_DIR/bin:$PATH" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$RECOVERY_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$RECOVERY_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RECOVERY_DIR/email-worker" \
  DOCS_WORKER_SOURCE="$RECOVERY_DIR/docs-worker" \
  OBSIDIAN_WORKER_SOURCE="$RECOVERY_DIR/obsidian-worker" \
  GITHUB_WORKER_SOURCE="$RECOVERY_DIR/github-worker" \
  STATUS_PATH="$RECOVERY_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  /bin/sh "$BACKUP_SCRIPT"

RECOVERY_ARCHIVE="$RECOVERY_DIR/backups/memory-hub-settings.tar.gz"
assert_mode "$RECOVERY_ARCHIVE" "600"
assert_owner "$RECOVERY_ARCHIVE" "$TEST_OWNER_UID:$TEST_OWNER_GID"
assert_archive_owner "$RECOVERY_ARCHIVE" "$TEST_OWNER_UID/$TEST_OWNER_GID"

python3 - "$RECOVERY_ARCHIVE" "$RECOVERY_DIR/backups/manifest.json" <<'PY'
import json
import sys
import tarfile

archive_path, manifest_path = sys.argv[1:3]

expected_paths = sorted([
    "settings/documents.json",
    "settings/secrets.json",
    "email-worker/accounts.json",
    "email-worker/state.json",
    "email-worker/dead-letter.json",
    "email-worker/header-repair-state.json",
    "docs-worker/state.json",
    "docs-worker/state.pending",
    "obsidian-worker/state.json",
    "obsidian-worker/state.pending",
    "github-worker/state.json",
    "github-worker/state.pending",
])

with tarfile.open(archive_path, "r:gz") as tf:
    file_members = sorted(m.name for m in tf.getmembers() if m.isfile())

assert file_members == expected_paths, (file_members, expected_paths)
for p in file_members:
    assert not p.endswith(".tmp"), f"unexpected tmp file in archive: {p}"
    assert not p.endswith("-worker/settings.json"), f"unexpected stub settings.json in archive: {p}"

manifest = json.load(open(manifest_path, "r", encoding="utf-8"))
assert manifest.get("settings_archive_format_version") == 2, manifest
assert manifest.get("settings_archive_paths") == expected_paths, (
    manifest.get("settings_archive_paths"),
    expected_paths,
)
PY

RECOVERY_EXTRACT="$RECOVERY_DIR/extracted"
mkdir -p "$RECOVERY_EXTRACT"
chmod 755 "$RECOVERY_EXTRACT"
tar -xzf "$RECOVERY_ARCHIVE" -C "$RECOVERY_EXTRACT"

for rel_path in \
  email-worker/dead-letter.json \
  email-worker/header-repair-state.json \
  docs-worker/state.pending \
  obsidian-worker/state.pending \
  github-worker/state.pending
do
  assert_mode "$RECOVERY_EXTRACT/$rel_path" "600"
  assert_owner "$RECOVERY_EXTRACT/$rel_path" "$TEST_OWNER_UID:$TEST_OWNER_GID"
  if ! cmp -s "$RECOVERY_DIR/$rel_path" "$RECOVERY_EXTRACT/$rel_path"; then
    printf 'FAIL: extracted %s does not match source fixture\n' "$rel_path" >&2
    exit 1
  fi
done

for excluded_path in \
  email-worker/state.json.tmp \
  email-worker/dead-letter.json.tmp \
  docs-worker/state.pending.tmp \
  obsidian-worker/state.json.tmp \
  github-worker/state.pending.tmp \
  email-worker/settings.json \
  docs-worker/settings.json \
  obsidian-worker/settings.json \
  github-worker/settings.json
do
  if [ -e "$RECOVERY_EXTRACT/$excluded_path" ]; then
    printf 'FAIL: excluded file %s was extracted from settings archive\n' "$excluded_path" >&2
    exit 1
  fi
done

# Verify backup succeeds cleanly when none of the five optional recovery files exist
ABSENT_DIR="$RUN_DIR/worker-recovery-absent"
mkdir -p \
  "$ABSENT_DIR/backups" \
  "$ABSENT_DIR/status" \
  "$ABSENT_DIR/settings" \
  "$ABSENT_DIR/email-worker" \
  "$ABSENT_DIR/docs-worker" \
  "$ABSENT_DIR/obsidian-worker" \
  "$ABSENT_DIR/github-worker"

printf '{"api_key":"absent-secret"}\n' > "$ABSENT_DIR/settings/secrets.json"
printf '[{"id":"acct-1"}]\n' > "$ABSENT_DIR/email-worker/accounts.json"
printf '{"uid_cursor":1}\n' > "$ABSENT_DIR/email-worker/state.json"

PATH="$RUN_DIR/bin:$PATH" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$ABSENT_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$ABSENT_DIR/settings" \
  EMAIL_WORKER_SOURCE="$ABSENT_DIR/email-worker" \
  DOCS_WORKER_SOURCE="$ABSENT_DIR/docs-worker" \
  OBSIDIAN_WORKER_SOURCE="$ABSENT_DIR/obsidian-worker" \
  GITHUB_WORKER_SOURCE="$ABSENT_DIR/github-worker" \
  STATUS_PATH="$ABSENT_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  /bin/sh "$BACKUP_SCRIPT"

python3 - "$ABSENT_DIR/backups/memory-hub-settings.tar.gz" "$ABSENT_DIR/backups/manifest.json" <<'PY'
import json
import sys
import tarfile

archive_path, manifest_path = sys.argv[1:3]

expected_paths = sorted([
    "settings/secrets.json",
    "email-worker/accounts.json",
    "email-worker/state.json",
])
omitted_paths = [
    "email-worker/dead-letter.json",
    "email-worker/header-repair-state.json",
    "docs-worker/state.pending",
    "obsidian-worker/state.pending",
    "github-worker/state.pending",
]

with tarfile.open(archive_path, "r:gz") as tf:
    file_members = sorted(m.name for m in tf.getmembers() if m.isfile())

assert file_members == expected_paths, (file_members, expected_paths)
manifest = json.load(open(manifest_path, "r", encoding="utf-8"))
manifest_paths = manifest.get("settings_archive_paths")
assert manifest_paths == expected_paths, (manifest_paths, expected_paths)
for absent in omitted_paths:
    assert absent not in file_members, absent
    assert absent not in manifest_paths, absent
PY

# Verify default --compress=1 and custom BACKUP_DB_COMPRESS override
COMPRESS_DIR="$RUN_DIR/compress-check"
mkdir -p "$COMPRESS_DIR/backups" "$COMPRESS_DIR/status" "$COMPRESS_DIR/settings"
printf '{"api_key":"compress-secret"}\n' > "$COMPRESS_DIR/settings/secrets.json"

DEFAULT_ARGS_FILE="$COMPRESS_DIR/default-pg-dump.args"
PATH="$RUN_DIR/bin:$PATH" \
  PG_DUMP_ARGS_FILE="$DEFAULT_ARGS_FILE" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$COMPRESS_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$COMPRESS_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$COMPRESS_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  /bin/sh "$BACKUP_SCRIPT"

if ! grep -qx -- '--compress=1' "$DEFAULT_ARGS_FILE"; then
  printf 'FAIL: expected default pg_dump arg --compress=1, got:\n' >&2
  cat "$DEFAULT_ARGS_FILE" >&2
  exit 1
fi

CUSTOM_ARGS_FILE="$COMPRESS_DIR/custom-pg-dump.args"
PATH="$RUN_DIR/bin:$PATH" \
  PG_DUMP_ARGS_FILE="$CUSTOM_ARGS_FILE" \
  BACKUP_DB_COMPRESS="zstd:1" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$COMPRESS_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$COMPRESS_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$COMPRESS_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  /bin/sh "$BACKUP_SCRIPT"

if ! grep -qx -- '--compress=zstd:1' "$CUSTOM_ARGS_FILE"; then
  printf 'FAIL: expected custom pg_dump arg --compress=zstd:1, got:\n' >&2
  cat "$CUSTOM_ARGS_FILE" >&2
  exit 1
fi

# Verify startup freshness check skips redundant immediate backups when artifacts are fresh
FRESH_SKIP_DIR="$RUN_DIR/fresh-skip"
FRESH_BIN="$FRESH_SKIP_DIR/bin"
mkdir -p "$FRESH_BIN" "$FRESH_SKIP_DIR/settings"
printf '{"api_key":"fresh-secret"}\n' > "$FRESH_SKIP_DIR/settings/secrets.json"

cat > "$FRESH_BIN/pg_dump" <<EOF
#!/bin/sh
set -eu
count=0
if [ -f "\$PG_DUMP_COUNT_FILE" ]; then
  count=\$(cat "\$PG_DUMP_COUNT_FILE")
fi
count=\$((count + 1))
printf '%s\n' "\$count" > "\$PG_DUMP_COUNT_FILE"
exec "$RUN_DIR/bin/pg_dump" "\$@"
EOF

cat > "$FRESH_BIN/sleep" <<'EOF'
#!/bin/sh
set -eu
printf '%s\n' "${1:-}" >> "$SLEEP_CALLS_FILE"
exec /bin/sleep 0.2
EOF

chmod +x "$FRESH_BIN/pg_dump" "$FRESH_BIN/sleep"

iso_offset_seconds() {
  offset="$1"
  python3 -c '
import datetime, sys
dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=int(sys.argv[1]))
print(dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
' "$offset"
}

seed_fresh_case() {
  case_dir="$1"
  status_val="$2"
  last_error_json="$3"
  last_success_json="$4"

  rm -rf "$case_dir"
  mkdir -p "$case_dir/backups/agentmemory-db" "$case_dir/status"
  printf 'PGDMP-seed-toc\n' > "$case_dir/backups/agentmemory-db/toc.dat"
  printf 'seed-settings\n' > "$case_dir/backups/memory-hub-settings.tar.gz"
  printf '{"generated_at":"2026-01-01T00:00:00Z"}\n' > "$case_dir/backups/manifest.json"
  cat > "$case_dir/status/backup.json" <<EOF
{
  "service": "backup-stager",
  "status": "$status_val",
  "last_success_at": $last_success_json,
  "last_error": $last_error_json
}
EOF
}

run_fresh_case_daemon() {
  case_dir="$1"
  mail_url="${2:-}"
  count_file="$case_dir/pg_dump.count"
  sleep_file="$case_dir/sleep.calls"
  printf '0\n' > "$count_file"
  : > "$sleep_file"

  PATH="$FRESH_BIN:$RUN_DIR/bin:$PATH" \
    PG_DUMP_COUNT_FILE="$count_file" \
    SLEEP_CALLS_FILE="$sleep_file" \
    BACKUP_ROOT="$case_dir/backups" \
    BACKUP_OWNER_UID="$TEST_OWNER_UID" \
    BACKUP_OWNER_GID="$TEST_OWNER_GID" \
    SETTINGS_SOURCE="$FRESH_SKIP_DIR/settings" \
    EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
    STATUS_PATH="$case_dir/status/backup.json" \
    BACKUP_INTERVAL_SECONDS=86400 \
    MAIL_ACTIONS_URL="$mail_url" \
    MEMORY_MAIL_ADMIN_TOKEN="" \
    PGPASSWORD="inert-test-password" \
    /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1 &
  backup_pid=$!

  attempts=0
  while [ ! -s "$sleep_file" ]; do
    attempts=$((attempts + 1))
    if [ "$attempts" -ge 100 ]; then
      printf 'FAIL (fresh-skip): timed out waiting for sleep call in %s\n' "$case_dir" >&2
      exit 1
    fi
    /bin/sleep 0.05
  done

  first_sleep=$(head -n 1 "$sleep_file")
  pg_dump_count=$(cat "$count_file")

  kill -KILL "$backup_pid" 2>/dev/null || true
  wait "$backup_pid" 2>/dev/null || true
  backup_pid=""

  printf '%s %s\n' "$pg_dump_count" "$first_sleep"
}

assert_pg_dump_ran_once() {
  label="$1"
  result="$2"
  actual_count="${result%% *}"
  if [ "$actual_count" != "1" ]; then
    printf 'FAIL (%s): expected pg_dump count 1, got %s (result=%s)\n' "$label" "$actual_count" "$result" >&2
    exit 1
  fi
}

FRESH_TS=$(iso_offset_seconds -600)
STALE_TS=$(iso_offset_seconds -90000)
FUTURE_TS=$(iso_offset_seconds 3600)

# Case 1: Fresh backup skips immediate pg_dump and sleeps remaining interval
CASE1_DIR="$FRESH_SKIP_DIR/case1-fresh"
seed_fresh_case "$CASE1_DIR" "idle" "null" "\"$FRESH_TS\""
case1_res=$(run_fresh_case_daemon "$CASE1_DIR")
case1_count="${case1_res%% *}"
case1_sleep="${case1_res#* }"
if [ "$case1_count" != "0" ]; then
  printf 'FAIL (fresh_skip_case1): expected pg_dump count 0, got %s\n' "$case1_count" >&2
  exit 1
fi
if [ "$case1_sleep" -lt 85790 ] || [ "$case1_sleep" -gt 85805 ]; then
  printf 'FAIL (fresh_skip_case1): expected sleep in [85790, 85805], got %s\n' "$case1_sleep" >&2
  exit 1
fi

# Case 2: Fresh state with MAIL_ACTIONS_URL set but missing mail-journal/actions.sqlite runs immediately
CASE2_DIR="$FRESH_SKIP_DIR/case2-missing-mail-journal"
seed_fresh_case "$CASE2_DIR" "idle" "null" "\"$FRESH_TS\""
case2_res=$(run_fresh_case_daemon "$CASE2_DIR" "http://127.0.0.1:9")
assert_pg_dump_ran_once "fresh_skip_case2_missing_mail_journal" "$case2_res"

# Case 3: Fresh state with last_error or status=error runs immediately
CASE3A_DIR="$FRESH_SKIP_DIR/case3a-last-error"
seed_fresh_case "$CASE3A_DIR" "idle" "\"boom\"" "\"$FRESH_TS\""
case3a_res=$(run_fresh_case_daemon "$CASE3A_DIR")
assert_pg_dump_ran_once "fresh_skip_case3a_last_error" "$case3a_res"

CASE3B_DIR="$FRESH_SKIP_DIR/case3b-status-error"
seed_fresh_case "$CASE3B_DIR" "error" "null" "\"$FRESH_TS\""
case3b_res=$(run_fresh_case_daemon "$CASE3B_DIR")
assert_pg_dump_ran_once "fresh_skip_case3b_status_error" "$case3b_res"

# Case 4: Stale, future, and invalid last_success_at timestamps run immediately
CASE4A_DIR="$FRESH_SKIP_DIR/case4a-stale"
seed_fresh_case "$CASE4A_DIR" "idle" "null" "\"$STALE_TS\""
case4a_res=$(run_fresh_case_daemon "$CASE4A_DIR")
assert_pg_dump_ran_once "fresh_skip_case4a_stale" "$case4a_res"

CASE4B_DIR="$FRESH_SKIP_DIR/case4b-future"
seed_fresh_case "$CASE4B_DIR" "idle" "null" "\"$FUTURE_TS\""
case4b_res=$(run_fresh_case_daemon "$CASE4B_DIR")
assert_pg_dump_ran_once "fresh_skip_case4b_future" "$case4b_res"

CASE4C_DIR="$FRESH_SKIP_DIR/case4c-invalid"
seed_fresh_case "$CASE4C_DIR" "idle" "null" "\"not-a-timestamp\""
case4c_res=$(run_fresh_case_daemon "$CASE4C_DIR")
assert_pg_dump_ran_once "fresh_skip_case4c_invalid" "$case4c_res"

# Case 5: Missing required artifacts run immediately
for missing_rel in \
  "agentmemory-db/toc.dat" \
  "memory-hub-settings.tar.gz" \
  "manifest.json"
do
  safe_name=$(printf '%s' "$missing_rel" | tr '/.' '__')
  CASE5_DIR="$FRESH_SKIP_DIR/case5-missing-$safe_name"
  seed_fresh_case "$CASE5_DIR" "idle" "null" "\"$FRESH_TS\""
  rm -f "$CASE5_DIR/backups/$missing_rel"
  case5_res=$(run_fresh_case_daemon "$CASE5_DIR")
  assert_pg_dump_ran_once "fresh_skip_case5_missing_$safe_name" "$case5_res"
done

# Case 6: BACKUP_RUN_ONCE=1 runs immediately even when backup is fresh
CASE6_DIR="$FRESH_SKIP_DIR/case6-run-once"
seed_fresh_case "$CASE6_DIR" "idle" "null" "\"$FRESH_TS\""
CASE6_COUNT_FILE="$CASE6_DIR/pg_dump.count"
CASE6_SLEEP_FILE="$CASE6_DIR/sleep.calls"
printf '0\n' > "$CASE6_COUNT_FILE"
: > "$CASE6_SLEEP_FILE"
PATH="$FRESH_BIN:$RUN_DIR/bin:$PATH" \
  PG_DUMP_COUNT_FILE="$CASE6_COUNT_FILE" \
  SLEEP_CALLS_FILE="$CASE6_SLEEP_FILE" \
  BACKUP_RUN_ONCE=1 \
  BACKUP_ROOT="$CASE6_DIR/backups" \
  BACKUP_OWNER_UID="$TEST_OWNER_UID" \
  BACKUP_OWNER_GID="$TEST_OWNER_GID" \
  SETTINGS_SOURCE="$FRESH_SKIP_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/email-worker" \
  STATUS_PATH="$CASE6_DIR/status/backup.json" \
  BACKUP_INTERVAL_SECONDS=86400 \
  PGPASSWORD="inert-test-password" \
  /bin/sh "$BACKUP_SCRIPT"
case6_count=$(cat "$CASE6_COUNT_FILE")
if [ "$case6_count" != "1" ]; then
  printf 'FAIL (fresh_skip_case6_run_once): expected pg_dump count 1, got %s\n' "$case6_count" >&2
  exit 1
fi

printf 'PASS: backup permissions, ownership handoff, mail-journal integration, worker recovery allowlist, and transactional rollback verified\n'
