#!/usr/bin/env bash
set -euo pipefail

REPO_URL="${MEMORY_HUB_REPO_URL:-https://github.com/sgerner/memory-hub.git}"
REPO_REF="${MEMORY_HUB_REPO_REF:-main}"
INSTALL_BASE="${MEMORY_HUB_INSTALL_BASE:-$HOME}"
INSTALL_DIR="$INSTALL_BASE/plugins"
MEMORY_HUB_ENV_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/memory-hub"
MEMORY_HUB_ENV_FILE="$MEMORY_HUB_ENV_DIR/agent.env"
OPENCODE_CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
CODEX_MARKETPLACE_DIR="$HOME/.agents/plugins"
CODEX_MARKETPLACE_FILE="$CODEX_MARKETPLACE_DIR/marketplace.json"
CODEX_BUNDLE_DIR="$INSTALL_DIR/memory-hub"
ANTIGRAVITY_BUNDLE_DIR="$INSTALL_DIR/antigravity-memory-hub"
OPENCODE_BUNDLE_DIR="$HOME/.opencode/plugins"
CLAUDE_SETTINGS_FILE="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json"
CLI_DIR="$HOME/.local/share/memory-hub/cli"
CLI_WRAPPER="$HOME/.local/bin/memorex"

SOURCE_ROOT=""
CLONE_TMP_DIR=""

cleanup() {
  if [[ -n "${CLONE_TMP_DIR:-}" && -d "$CLONE_TMP_DIR" ]]; then
    rm -rf "$CLONE_TMP_DIR"
  fi
}

trap cleanup EXIT

log() {
  printf '%s\n' "$*"
}

have() {
  command -v "$1" >/dev/null 2>&1
}

has_tty() {
  [[ -r /dev/tty && -w /dev/tty ]] && ( : <> /dev/tty ) 2>/dev/null
}

prompt_value() {
  local label="$1"
  local current="${2:-}"
  local env_name="${3:-}"
  local value=""
  if ! has_tty; then
    if [[ -n "$env_name" ]]; then
      log "Non-interactive install requires $env_name to be set when no terminal (/dev/tty) is available." >&2
    else
      log "Interactive install requires a terminal (/dev/tty). Export MEMORY_GATEWAY_URL and MEMORY_GATEWAY_TOKEN for headless execution." >&2
    fi
    exit 1
  fi
  if [[ -n "$current" ]]; then
    printf '%s [%s]: ' "$label" "$current" > /dev/tty
  else
    printf '%s: ' "$label" > /dev/tty
  fi
  IFS= read -r value < /dev/tty
  if [[ -z "$value" ]]; then
    value="$current"
  fi
  printf '%s\n' "$value"
}

repo_root_from_script() {
  local script_path="${BASH_SOURCE[0]:-}"
  if [[ -n "$script_path" && -f "$script_path" ]]; then
    local script_dir
    script_dir="$(cd "$(dirname "$script_path")" && pwd)"
    if git -C "$script_dir/.." rev-parse --show-toplevel >/dev/null 2>&1; then
      git -C "$script_dir/.." rev-parse --show-toplevel
      return 0
    fi
  fi
  return 1
}

prepare_source_tree() {
  local source_root
  if source_root="$(repo_root_from_script)"; then
    SOURCE_ROOT="$source_root"
    return 0
  fi

  if ! have git; then
    log "git is required to bootstrap the plugin bundles." >&2
    exit 1
  fi

  CLONE_TMP_DIR="$(mktemp -d)"
  git clone --depth 1 --branch "$REPO_REF" "$REPO_URL" "$CLONE_TMP_DIR/repo" >/dev/null
  SOURCE_ROOT="$CLONE_TMP_DIR/repo"
}

prepare_runtime_env() {
  local caller_url="${MEMORY_GATEWAY_URL:-}"
  local caller_token="${MEMORY_GATEWAY_TOKEN:-}"
  local caller_admin="${MEMORY_ADMIN_TOKEN:-}"
  local existing_url=""
  local existing_token=""
  local existing_admin=""

  if [[ -f "$MEMORY_HUB_ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    source "$MEMORY_HUB_ENV_FILE" || true
    set +a
    existing_url="${MEMORY_GATEWAY_URL:-}"
    existing_token="${MEMORY_GATEWAY_TOKEN:-}"
    existing_admin="${MEMORY_ADMIN_TOKEN:-}"
  fi

  local gateway_url="${caller_url:-$existing_url}"
  local gateway_token="${caller_token:-$existing_token}"
  local effective_admin="${caller_admin:-$existing_admin}"

  if has_tty; then
    if [[ -z "$caller_url" ]]; then
      gateway_url="$(prompt_value "Memory Hub gateway URL" "${existing_url:-http://127.0.0.1:3112}" "MEMORY_GATEWAY_URL")"
    fi
    if [[ -z "$caller_token" ]]; then
      gateway_token="$(prompt_value "Memory Hub gateway token" "${existing_token:-}" "MEMORY_GATEWAY_TOKEN")"
    fi
  else
    local missing=()
    if [[ -z "$gateway_url" ]]; then
      missing+=("MEMORY_GATEWAY_URL")
    fi
    if [[ -z "$gateway_token" ]]; then
      missing+=("MEMORY_GATEWAY_TOKEN")
    fi
    if (( ${#missing[@]} > 0 )); then
      log "Non-interactive install without a terminal (/dev/tty) requires ${missing[*]} to be set (or present in $MEMORY_HUB_ENV_FILE)." >&2
      exit 1
    fi
  fi

  if [[ -z "$gateway_url" || -z "$gateway_token" ]]; then
    log "Gateway URL and token are required." >&2
    exit 1
  fi

  mkdir -p "$MEMORY_HUB_ENV_DIR"
  # Other clients, such as the memorex CLI, keep their settings here too.
  local other_settings=""
  if [[ -f "$MEMORY_HUB_ENV_FILE" ]]; then
    other_settings="$(grep -vE '^(export )?(MEMORY_GATEWAY_URL|MEMORY_GATEWAY_TOKEN|MEMORY_ADMIN_TOKEN)=' "$MEMORY_HUB_ENV_FILE" || true)"
  fi
  (
    umask 077
    {
      printf 'export MEMORY_GATEWAY_URL=%q\n' "$gateway_url"
      printf 'export MEMORY_GATEWAY_TOKEN=%q\n' "$gateway_token"
      if [[ -n "$effective_admin" ]]; then
        printf 'export MEMORY_ADMIN_TOKEN=%q\n' "$effective_admin"
      fi
      # Last, because these may refer to the settings above.
      if [[ -n "$other_settings" ]]; then
        printf '%s\n' "$other_settings"
      fi
    } >"$MEMORY_HUB_ENV_FILE"
  )
  chmod 600 "$MEMORY_HUB_ENV_FILE"

  # shellcheck disable=SC1090
  set -a
  source "$MEMORY_HUB_ENV_FILE"
  set +a
  log "Wrote environment file to $MEMORY_HUB_ENV_FILE"

  local source_line="source \"$MEMORY_HUB_ENV_FILE\""
  for rc_file in "$HOME/.bashrc" "$HOME/.zshrc" "$HOME/.zprofile" "$HOME/.profile"; do
    if [[ ! -e "$rc_file" ]]; then
      : > "$rc_file"
    fi
    if ! grep -Fqs "$source_line" "$rc_file"; then
      {
        printf '\n# Memory Hub agent environment\n'
        printf '%s\n' "$source_line"
      } >> "$rc_file"
      log "Added Memory Hub env source line to $rc_file"
    fi
  done
}

ensure_node_modules() {
  local bundle_dir="$1"
  if [[ -f "$bundle_dir/package.json" ]]; then
    (cd "$bundle_dir" && npm install >/dev/null)
  fi
}

copy_bundle() {
  local source_dir="${1%/}"
  local target_dir="${2%/}"

  if [[ ! -d "$source_dir" ]]; then
    log "Bundle source directory does not exist: $source_dir" >&2
    return 1
  fi

  local parent_dir
  parent_dir="$(dirname "$target_dir")"
  local base_name
  base_name="$(basename "$target_dir")"
  mkdir -p "$parent_dir"

  local stage_parent
  stage_parent="$(mktemp -d "$parent_dir/.${base_name}.stage.XXXXXX")"
  local staged_dir="$stage_parent/$base_name"

  if ! cp -R "$source_dir" "$staged_dir"; then
    rm -rf "$stage_parent"
    return 1
  fi

  if ! ensure_node_modules "$staged_dir"; then
    rm -rf "$stage_parent"
    return 1
  fi

  if [[ -f "$staged_dir/scripts/memory-hub-launch.sh" ]]; then
    if ! chmod +x "$staged_dir/scripts/memory-hub-launch.sh"; then
      rm -rf "$stage_parent"
      return 1
    fi
  fi

  # Keep an MCP registration the user added to an installed bundle.
  local manifest
  for manifest in .mcp.json mcp_config.json; do
    if [[ -f "$target_dir/$manifest" ]] && ! cp -p "$target_dir/$manifest" "$staged_dir/$manifest"; then
      rm -rf "$stage_parent"
      return 1
    fi
  done

  local backup_dir=""
  if [[ -e "$target_dir" || -L "$target_dir" ]]; then
    backup_dir="$(mktemp -d "$parent_dir/.${base_name}.backup.XXXXXX")"
    rmdir "$backup_dir"
    if ! mv "$target_dir" "$backup_dir"; then
      rm -rf "$stage_parent"
      return 1
    fi
  fi

  if ! mv "$staged_dir" "$target_dir"; then
    if [[ -n "$backup_dir" && ( -e "$backup_dir" || -L "$backup_dir" ) ]]; then
      mv "$backup_dir" "$target_dir" || true
    fi
    rm -rf "$stage_parent"
    return 1
  fi

  if [[ -n "$backup_dir" ]]; then
    rm -rf "$backup_dir"
  fi
  rm -rf "$stage_parent"
}

# Parse JSONC safely (stripping // comments, /* */ block comments, and trailing commas
# outside string literals), validate structure, fail closed on syntax errors, and write
# normalized standard JSON atomically with permission preservation.
update_jsonc_config() {
  local mode="$1"
  local config_path="$2"
  local bundle_dir="$3"

  python3 - "$mode" "$config_path" "$bundle_dir" "$MEMORY_HUB_ENV_FILE" <<'PY'
import json
import os
import shlex
import stat
import sys
import tempfile
from pathlib import Path


def strip_jsonc_comments(text: str) -> str:
    out = []
    i = 0
    n = len(text)
    in_string = False
    escape = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
        else:
            if ch == '"':
                in_string = True
                out.append(ch)
                i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "/":
                i += 2
                while i < n and text[i] != "\n":
                    i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
                if i + 1 >= n:
                    raise ValueError("unterminated block comment")
                i += 2
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def strip_trailing_commas(text: str) -> str:
    out = []
    i = 0
    n = len(text)
    in_string = False
    escape = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
        else:
            if ch == '"':
                in_string = True
                out.append(ch)
                i += 1
            elif ch == ",":
                j = i + 1
                while j < n and text[j] in " \t\r\n":
                    j += 1
                if j < n and text[j] in "}]":
                    i += 1
                    continue
                out.append(ch)
                i += 1
            else:
                out.append(ch)
                i += 1
    return "".join(out)


def load_jsonc_object(path: Path, default_data: dict) -> tuple[dict, int]:
    if not path.exists():
        return default_data, 0o600
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    mode = stat.S_IMODE(path.stat().st_mode)
    try:
        cleaned = strip_trailing_commas(strip_jsonc_comments(raw))
        parsed = json.loads(cleaned)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot parse {path} as JSON/JSONC: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"cannot update {path}: top-level JSON value must be an object")
    return parsed, mode


def atomic_write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass


def main() -> int:
    mode_name = sys.argv[1]
    path = Path(sys.argv[2]).resolve()
    bundle = sys.argv[3]
    env_file = sys.argv[4]

    if mode_name == "codex-marketplace":
        default_data = {
            "name": "personal",
            "interface": {"displayName": "Personal"},
            "plugins": [],
        }
        data, file_mode = load_jsonc_object(path, default_data)
        data.setdefault("name", "personal")
        iface = data.get("interface")
        if iface is None:
            iface = {}
            data["interface"] = iface
        if not isinstance(iface, dict):
            raise ValueError(f"cannot update {path}: 'interface' must be an object")
        iface.setdefault("displayName", "Personal")

        existing_plugins = data.get("plugins")
        if existing_plugins is None:
            existing_plugins = []
        if not isinstance(existing_plugins, list):
            raise ValueError(f"cannot update {path}: 'plugins' must be an array")

        # Codex only finds local plugins by a path relative to the home directory.
        plugin_dir = Path(os.path.abspath(bundle))
        if plugin_dir.is_relative_to(Path.home()):
            source_path = f"./{plugin_dir.relative_to(Path.home()).as_posix()}"
        else:
            source_path = str(plugin_dir)

        entry = {
            "name": "memory-hub",
            "source": {
                "source": "local",
                "path": source_path,
            },
            "policy": {
                "installation": "AVAILABLE",
                "authentication": "ON_INSTALL",
            },
            "category": "Productivity",
        }
        plugins = [
            p for p in existing_plugins
            if not (isinstance(p, dict) and p.get("name") == "memory-hub")
        ]
        plugins.append(entry)
        data["plugins"] = plugins
    elif mode_name == "opencode-config":
        default_data = {"$schema": "https://opencode.ai/config.json"}
        data, file_mode = load_jsonc_object(path, default_data)
        existing_plugins = data.get("plugin")
        if existing_plugins is None:
            existing_plugins = []
        if not isinstance(existing_plugins, list):
            raise ValueError(f"cannot update {path}: 'plugin' must be an array")

        plugin_path = os.path.join(bundle, "memory-hub.js")
        plugins = list(existing_plugins)
        if plugin_path not in plugins:
            plugins.append(plugin_path)
        data["plugin"] = plugins
    elif mode_name == "claude-settings":
        data, file_mode = load_jsonc_object(path, {})
        hooks = data.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError(f"cannot update {path}: 'hooks' must be an object")
        script = os.path.join(bundle, "hooks", "memory-hub-hook.mjs")
        for event, argument in (("UserPromptSubmit", "user-prompt-submit"), ("Stop", "stop")):
            groups = hooks.setdefault(event, [])
            if not isinstance(groups, list):
                raise ValueError(f"cannot update {path}: 'hooks.{event}' must be an array")
            # Replace only our own entry; other tools keep hooks here too.
            groups[:] = [g for g in groups if "memory-hub-hook.mjs" not in json.dumps(g)]
            env = shlex.quote(env_file)
            command = f"if [ -f {env} ]; then set -a; . {env}; set +a; fi; node {shlex.quote(script)} {argument} claude"
            # Claude blocks the prompt on exit code 2, which a broken env file could cause.
            command = f"({command}) || exit 1"
            groups.append({"hooks": [{"type": "command", "command": command, "timeout": 10}]})
    else:
        raise ValueError(f"unsupported config update mode: {mode_name}")

    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", file_mode)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
PY
}

# plugin.json points at .mcp.json. The launch path differs per machine, so the
# file is written here instead of being tracked.
write_codex_mcp_manifest() {
  local manifest="$CODEX_BUNDLE_DIR/.mcp.json"
  if [[ -f "$manifest" ]]; then
    return
  fi
  python3 - "$manifest" "$CODEX_BUNDLE_DIR/scripts/memory-hub-launch.sh" <<'PY'
import json
import os
import sys

manifest, launcher = sys.argv[1:]
with open(manifest, "w", encoding="utf-8") as handle:
    json.dump({"mcpServers": {"memory-hub": {"command": os.path.abspath(launcher), "args": []}}}, handle, indent=2)
    handle.write("\n")
PY
}

upsert_codex_marketplace() {
  mkdir -p "$CODEX_MARKETPLACE_DIR"
  update_jsonc_config "codex-marketplace" "$CODEX_MARKETPLACE_FILE" "$CODEX_BUNDLE_DIR"
}

install_codex() {
  if ! have codex; then
    log "Codex not detected; skipping Codex plugin install."
    return
  fi

  upsert_codex_marketplace
  codex plugin add memory-hub@personal >/dev/null
  log "Codex plugin installed."
  if codex features list 2>/dev/null | grep -Eq '^hooks .*false'; then
    log "Codex has hooks turned off, so it gets no automatic context. To turn them on: codex features enable hooks"
  fi
  log "Codex runs updated hooks only after you approve them. Start codex and approve the memory-hub hooks if it asks."
}

install_claude() {
  if ! have claude; then
    log "Claude Code not detected; skipping Claude hook install."
    return
  fi

  update_jsonc_config "claude-settings" "$CLAUDE_SETTINGS_FILE" "$CODEX_BUNDLE_DIR"
  log "Claude Code hooks installed."
}

install_cli() {
  copy_bundle "$SOURCE_ROOT/memorex-cli" "$CLI_DIR"
  if [[ ! -e "$CLI_WRAPPER" ]]; then
    mkdir -p "$(dirname "$CLI_WRAPPER")"
    {
      printf '#!/usr/bin/env bash\nset -eu\nset -a\nsource %q\nset +a\n' "$MEMORY_HUB_ENV_FILE"
      printf 'export MEMOREX_URL="${MEMOREX_URL:-$MEMORY_GATEWAY_URL}" MEMOREX_TOKEN="${MEMOREX_TOKEN:-$MEMORY_GATEWAY_TOKEN}"\n'
      printf 'exec node %q "$@"\n' "$CLI_DIR/bin/memorex.js"
    } > "$CLI_WRAPPER"
    chmod +x "$CLI_WRAPPER"
  fi
  log "memorex CLI installed at $CLI_WRAPPER."
}

install_antigravity() {
  if ! have agy; then
    log "Antigravity CLI not detected; skipping Antigravity plugin install."
    return
  fi

  agy plugin install "$ANTIGRAVITY_BUNDLE_DIR" >/dev/null
  log "Antigravity plugin installed."
}

install_opencode() {
  if ! have opencode; then
    log "OpenCode not detected; skipping OpenCode plugin install."
    return
  fi

  mkdir -p "$OPENCODE_CONFIG_DIR"
  local opencode_jsonc="$OPENCODE_CONFIG_DIR/opencode.jsonc"
  local opencode_json="$OPENCODE_CONFIG_DIR/opencode.json"
  local target_config="$opencode_jsonc"
  if [[ ! -f "$target_config" && -f "$opencode_json" ]]; then
    target_config="$opencode_json"
  fi

  update_jsonc_config "opencode-config" "$target_config" "$OPENCODE_BUNDLE_DIR"
  log "OpenCode plugin configuration updated."
}

main() {
  prepare_source_tree
  local source_root="$SOURCE_ROOT"
  prepare_runtime_env

  mkdir -p "$INSTALL_DIR"
  copy_bundle "$source_root/plugins/memory-hub" "$CODEX_BUNDLE_DIR"
  write_codex_mcp_manifest
  copy_bundle "$source_root/plugins/antigravity-memory-hub" "$ANTIGRAVITY_BUNDLE_DIR"
  copy_bundle "$source_root/.opencode/plugins" "$OPENCODE_BUNDLE_DIR"

  install_cli
  install_codex
  install_claude
  install_antigravity
  install_opencode

  log "Memory Hub agent plugins are installed under $INSTALL_BASE."
}

if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
