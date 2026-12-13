#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BACKUP_SCRIPT="$SCRIPT_DIR/backup.sh"

umask 0022

RUN_DIR=$(mktemp -d)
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

assert_mode() {
  path="$1"
  expected="$2"
  actual=$(file_mode "$path")
  if [ "$actual" != "$expected" ]; then
    printf 'FAIL: expected mode %s on %s, got %s\n' "$expected" "$path" "$actual" >&2
    exit 1
  fi
}

mkdir -p "$RUN_DIR/bin" "$RUN_DIR/backups" "$RUN_DIR/settings"
chmod 755 "$RUN_DIR/backups"

printf '{"api_key":"canary-secret"}\n' > "$RUN_DIR/settings/secrets.json"
chmod 600 "$RUN_DIR/settings/secrets.json"

cat > "$RUN_DIR/bin/pg_isready" <<'EOF'
#!/bin/sh
exit 0
EOF

cat > "$RUN_DIR/bin/pg_dump" <<'EOF'
#!/bin/sh
set -eu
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
printf 'PGDMP-stub-toc\n' > "$out_dir/toc.dat"
printf 'PGDMP-stub-table\n' > "$out_dir/1234.dat.gz"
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

echo "{}" > "$RUN_DIR/settings/accounts.json"
PATH="$RUN_DIR/bin:$PATH" \
  BACKUP_ROOT="$RUN_DIR/backups" \
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/settings" \
  STATUS_PATH="$RUN_DIR/status/backup.json" \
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
assert_mode "$RUN_DIR/backups/memory-hub-settings.tar.gz" "600"
assert_mode "$RUN_DIR/backups/agentmemory-db" "700"
assert_mode "$RUN_DIR/backups/agentmemory-db/toc.dat" "600"
assert_mode "$RUN_DIR/backups/agentmemory-db/1234.dat.gz" "600"
assert_mode "$RUN_DIR/backups/manifest.json" "644"
tar -tzf "$RUN_DIR/backups/memory-hub-settings.tar.gz" | grep -qx email-worker/accounts.json
assert_mode "$RUN_DIR/status" "755"
assert_mode "$RUN_DIR/status/backup.json" "644"

if ! grep -q '"status": "idle"' "$RUN_DIR/status/backup.json"; then
  printf 'FAIL: expected idle status in %s\n' "$RUN_DIR/status/backup.json" >&2
  cat "$RUN_DIR/status/backup.json" >&2
  exit 1
fi

if ! tar -tzf "$RUN_DIR/backups/memory-hub-settings.tar.gz" | grep -q 'secrets.json'; then
  printf 'FAIL: expected secrets.json in settings archive\n' >&2
  exit 1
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
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(sqlite_bytes)))
        self.end_headers()
        self.wfile.write(sqlite_bytes)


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
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/settings" \
  STATUS_PATH="$MAIL_RUN_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT"

assert_mode "$MAIL_RUN_DIR/backups/mail-journal" "700"
assert_mode "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" "600"
cmp -s "$STUB_DB_FILE" "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite"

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
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/settings" \
  STATUS_PATH="$MAIL_RUN_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1; then
  printf 'FAIL: expected backup.sh to fail when mail-actions returns 503\n' >&2
  exit 1
fi

assert_mode "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" "600"
cmp -s "$STUB_DB_FILE" "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite"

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
  SETTINGS_SOURCE="$RUN_DIR/settings" \
  EMAIL_WORKER_SOURCE="$RUN_DIR/settings" \
  STATUS_PATH="$MAIL_RUN_DIR/status/backup.json" \
  PGPASSWORD="inert-test-password" \
  MAIL_ACTIONS_URL="http://127.0.0.1:$STUB_PORT" \
  MEMORY_MAIL_ADMIN_TOKEN="$MAIL_ADMIN_TOKEN" \
  /bin/sh "$BACKUP_SCRIPT" >/dev/null 2>&1; then
  printf 'FAIL: expected backup.sh to fail on non-SQLite payload\n' >&2
  exit 1
fi

assert_mode "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite" "600"
cmp -s "$STUB_DB_FILE" "$MAIL_RUN_DIR/backups/mail-journal/actions.sqlite"

kill -KILL "$stub_pid" 2>/dev/null || true
wait "$stub_pid" 2>/dev/null || true
stub_pid=""

printf 'PASS: backup permissions and mail-journal integration verified\n'
