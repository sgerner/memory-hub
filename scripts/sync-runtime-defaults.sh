#!/bin/sh
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"

DATA_DIR="${DATA_DIR:-${MEMORY_DATA_DIR:-}}"
INGEST_DIR="${INGEST_DIR:-}"
OBSIDIAN_DIR="${OBSIDIAN_DIR:-}"
DEFAULTS_DIR="${DEFAULTS_DIR:-$REPO_ROOT/defaults}"
KOPIA_IGNORE_FILE="${KOPIA_IGNORE_FILE:-$REPO_ROOT/kopia/appdata.kopiaignore}"
SYNC_KOPIA_IGNORE="${SYNC_KOPIA_IGNORE:-1}"

if [ -z "$DATA_DIR" ]; then
  printf 'DATA_DIR is required\n' >&2
  exit 1
fi

mkdir -p \
  "$DATA_DIR/settings" \
  "$DATA_DIR/status" \
  "$DATA_DIR/backups" \
  "$DATA_DIR/docs-worker" \
  "$DATA_DIR/email-worker" \
  "$DATA_DIR/obsidian-worker" \
  "$DATA_DIR/github-worker" \
  "$DATA_DIR/enricher-worker" \
  "$DATA_DIR/postgres" \
  "$DATA_DIR/ollama"

if [ -n "$INGEST_DIR" ]; then
  mkdir -p \
    "$INGEST_DIR/gdrive" \
    "$INGEST_DIR/docs"
fi

if [ -n "$OBSIDIAN_DIR" ]; then
  mkdir -p "$OBSIDIAN_DIR"
fi

sync_kopiaignore() {
  if [ "$SYNC_KOPIA_IGNORE" = "0" ] || [ "$SYNC_KOPIA_IGNORE" = "false" ]; then
    printf 'Notice: Skipping .kopiaignore sync because SYNC_KOPIA_IGNORE is disabled.\n'
    return 0
  fi

  if [ ! -f "$KOPIA_IGNORE_FILE" ]; then
    printf 'Notice: Skipping .kopiaignore sync because source file %s does not exist.\n' "$KOPIA_IGNORE_FILE"
    return 0
  fi

  kopia_target="${KOPIA_IGNORE_TARGET:-$DATA_DIR/.kopiaignore}"
  kopia_dir="$(dirname "$kopia_target")"

  if [ ! -d "$kopia_dir" ] || [ ! -w "$kopia_dir" ]; then
    printf 'Notice: Skipping .kopiaignore sync because %s is not mounted or writable.\n' "$kopia_dir"
    return 0
  fi

  if [ -e "$kopia_target" ] && [ ! -w "$kopia_target" ]; then
    printf 'Notice: Skipping .kopiaignore sync because %s is not writable.\n' "$kopia_target"
    return 0
  fi

  if [ ! -e "$kopia_target" ] || ! cmp -s "$KOPIA_IGNORE_FILE" "$kopia_target"; then
    cp "$KOPIA_IGNORE_FILE" "$kopia_target"
  fi

  data_dir_abs="$(CDPATH= cd -- "$DATA_DIR" && pwd)"
  legacy_parent="$(dirname "$data_dir_abs")/.kopiaignore"
  current_target="$data_dir_abs/.kopiaignore"
  if [ -f "$legacy_parent" ] && [ -r "$legacy_parent" ] && [ "$legacy_parent" != "$current_target" ] && grep -Fq "memory-hub/postgres/**" "$legacy_parent"; then
    printf 'Notice: legacy parent Kopia ignore file detected at %s (left untouched).\n' "$legacy_parent"
    printf 'Memory Hub now manages its Kopia ignore rules in %s; you may remove obsolete memory-hub/* rules from %s manually.\n' "$kopia_target" "$legacy_parent"
  fi
}

sync_kopiaignore

if [ -d "$DEFAULTS_DIR/settings" ]; then
  for src in "$DEFAULTS_DIR/settings"/*; do
    [ -f "$src" ] || continue
    dst="$DATA_DIR/settings/$(basename "$src")"
    if [ ! -e "$dst" ]; then
      cp "$src" "$dst"
    fi
  done
fi

if [ -f "$DEFAULTS_DIR/email-worker/accounts.json" ] && [ ! -e "$DATA_DIR/email-worker/accounts.json" ]; then
  cp "$DEFAULTS_DIR/email-worker/accounts.json" "$DATA_DIR/email-worker/accounts.json"
fi
