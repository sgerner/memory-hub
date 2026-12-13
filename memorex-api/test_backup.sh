#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BACKUP_SCRIPT="$SCRIPT_DIR/backup.sh"

umask 0022

RUN_DIR=$(mktemp -d)
backup_pid=""

cleanup() {
  if [ -n "$backup_pid" ]; then
    kill -KILL "$backup_pid" 2>/dev/null || true
    wait "$backup_pid" 2>/dev/null || true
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

printf 'PASS: backup permissions verified\n'
