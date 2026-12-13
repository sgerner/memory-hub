#!/bin/sh
set -eu

OUTPUT_FILE="${BOOTSTRAP_OUTPUT_FILE:-compose.override.yml}"
MANAGED_HEADER="# Managed by scripts/bootstrap-host.sh (edit this file to customize, or set BOOTSTRAP_FORCE=1 to regenerate)"
CHECKSUM_PREFIX="# bootstrap-checksum: "

BOOTSTRAP_GPU="${BOOTSTRAP_GPU:-auto}"
BOOTSTRAP_PROXY="${BOOTSTRAP_PROXY:-auto}"
BOOTSTRAP_FORCE="${BOOTSTRAP_FORCE:-0}"

case "$BOOTSTRAP_GPU" in
  auto|on|off) ;;
  *)
    printf 'Error: invalid BOOTSTRAP_GPU=%s (expected auto, on, or off)\n' "$BOOTSTRAP_GPU" >&2
    exit 1
    ;;
esac

case "$BOOTSTRAP_PROXY" in
  auto|on|off) ;;
  *)
    printf 'Error: invalid BOOTSTRAP_PROXY=%s (expected auto, on, or off)\n' "$BOOTSTRAP_PROXY" >&2
    exit 1
    ;;
esac

# Check existing override file before modifying it.
if [ -e "$OUTPUT_FILE" ] && [ "$BOOTSTRAP_FORCE" != "1" ]; then
  first_line="$(sed -n '1p' "$OUTPUT_FILE" 2>/dev/null || true)"
  second_line="$(sed -n '2p' "$OUTPUT_FILE" 2>/dev/null || true)"

  if [ "$first_line" != "$MANAGED_HEADER" ]; then
    printf 'Preserving existing %s (user-managed; set BOOTSTRAP_FORCE=1 to overwrite).\n' "$OUTPUT_FILE"
    exit 0
  fi

  recorded_checksum=""
  case "$second_line" in
    "${CHECKSUM_PREFIX}"*)
      recorded_checksum="${second_line#"$CHECKSUM_PREFIX"}"
      ;;
  esac

  actual_checksum="$(sed '1,2d' "$OUTPUT_FILE" | cksum | awk '{print $1 "-" $2}')"
  if [ -z "$recorded_checksum" ] || [ "$recorded_checksum" != "$actual_checksum" ]; then
    printf 'Preserving existing %s (custom edits detected; set BOOTSTRAP_FORCE=1 to overwrite).\n' "$OUTPUT_FILE"
    exit 0
  fi
fi

# 1. Detect host memory in MiB.
detect_mem_mb() {
  if [ -n "${BOOTSTRAP_MEM_MB:-}" ]; then
    case "$BOOTSTRAP_MEM_MB" in
      ''|*[!0-9]*)
        printf 'Error: invalid BOOTSTRAP_MEM_MB=%s (expected positive integer MiB)\n' "$BOOTSTRAP_MEM_MB" >&2
        exit 1
        ;;
    esac
    printf '%s\n' "$BOOTSTRAP_MEM_MB"
    return 0
  fi

  if command -v docker >/dev/null 2>&1; then
    docker_mem_bytes="$(docker info --format '{{.MemTotal}}' 2>/dev/null || true)"
    case "$docker_mem_bytes" in
      ''|*[!0-9]*) ;;
      *)
        if [ "$docker_mem_bytes" -gt 0 ] 2>/dev/null; then
          printf '%s\n' "$((docker_mem_bytes / 1024 / 1024))"
          return 0
        fi
        ;;
    esac
  fi

  if [ -r /proc/meminfo ]; then
    mem_kb="$(awk '/^MemTotal:/ { print $2; exit }' /proc/meminfo)"
    if [ -n "$mem_kb" ] && [ "$mem_kb" -gt 0 ] 2>/dev/null; then
      printf '%s\n' "$((mem_kb / 1024))"
      return 0
    fi
  fi

  if command -v sysctl >/dev/null 2>&1; then
    mem_bytes="$(sysctl -n hw.memsize 2>/dev/null || true)"
    if [ -n "$mem_bytes" ] && [ "$mem_bytes" -gt 0 ] 2>/dev/null; then
      printf '%s\n' "$((mem_bytes / 1024 / 1024))"
      return 0
    fi
  fi

  # Safe fallback if host memory cannot be determined.
  printf '4096\n'
}

format_pg_mem() {
  mb="$1"
  if [ "$mb" -ge 1024 ] && [ $((mb % 1024)) -eq 0 ]; then
    printf '%sGB' "$((mb / 1024))"
  else
    printf '%sMB' "$mb"
  fi
}

# 2. Detect NVIDIA Docker runtime.
detect_nvidia_gpu() {
  if [ "$BOOTSTRAP_GPU" = "on" ]; then
    printf '1\n'
    return 0
  fi
  if [ "$BOOTSTRAP_GPU" = "off" ]; then
    printf '0\n'
    return 0
  fi

  if ! command -v docker >/dev/null 2>&1; then
    printf '0\n'
    return 0
  fi

  runtimes="$(docker info --format '{{range $k, $v := .Runtimes}}{{$k}} {{end}}' 2>/dev/null || true)"
  if [ -z "$runtimes" ]; then
    runtimes="$(docker info 2>/dev/null | awk -F: '/Runtimes:/ { print $2; exit }' || true)"
  fi

  if printf '%s\n' "$runtimes" | grep -qw 'nvidia'; then
    printf '1\n'
  else
    printf '0\n'
  fi
}

# 3. Detect external proxy network.
detect_proxy_network() {
  if [ "$BOOTSTRAP_PROXY" = "on" ]; then
    printf '1\n'
    return 0
  fi
  if [ "$BOOTSTRAP_PROXY" = "off" ]; then
    printf '0\n'
    return 0
  fi

  if command -v docker >/dev/null 2>&1 && docker network inspect proxy >/dev/null 2>&1; then
    printf '1\n'
  else
    printf '0\n'
  fi
}

# 4. Detect host UID/GID (preserving non-root owner when run as root inside memory-hub-updater or via sudo).
CURRENT_UID="$(id -u)"
CURRENT_GID="$(id -g)"

stat_uid_gid() {
  target="$1"
  out="$(stat -c '%u:%g' "$target" 2>/dev/null || stat -f '%u:%g' "$target" 2>/dev/null || true)"
  case "$out" in
    [0-9]*:[0-9]*)
      printf '%s\n' "$out"
      ;;
  esac
}

detect_host_uid_gid() {
  if [ "$CURRENT_UID" != "0" ]; then
    printf '%s:%s\n' "$CURRENT_UID" "$CURRENT_GID"
    return 0
  fi

  if [ -n "${SUDO_UID:-}" ] && [ -n "${SUDO_GID:-}" ] && [ "$SUDO_UID" != "0" ]; then
    printf '%s:%s\n' "$SUDO_UID" "$SUDO_GID"
    return 0
  fi

  dir_owner="$(stat_uid_gid .)"
  if [ -n "$dir_owner" ]; then
    dir_uid="${dir_owner%%:*}"
    if [ "$dir_uid" != "0" ]; then
      printf '%s\n' "$dir_owner"
      return 0
    fi
  fi

  if command -v docker >/dev/null 2>&1; then
    dash_user="$(docker inspect --format '{{.Config.User}}' memory-dashboard 2>/dev/null || true)"
    case "$dash_user" in
      [0-9]*:[0-9]*)
        printf '%s\n' "$dash_user"
        return 0
        ;;
    esac
  fi

  printf '%s:%s\n' "$CURRENT_UID" "$CURRENT_GID"
}

MEM_MB="$(detect_mem_mb)"
ENABLE_GPU="$(detect_nvidia_gpu)"
ENABLE_PROXY="$(detect_proxy_network)"
DETECTED_UID_GID="$(detect_host_uid_gid)"
HOST_UID="${BOOTSTRAP_UID:-${DETECTED_UID_GID%%:*}}"
HOST_GID="${BOOTSTRAP_GID:-${DETECTED_UID_GID#*:}}"

# Compute PostgreSQL memory settings scaled to host RAM.
# shared_buffers: 25% of host RAM, min 128MB, max 8GB (8192MB).
SHARED_BUFFERS_MB=$((MEM_MB / 4))
if [ "$SHARED_BUFFERS_MB" -lt 128 ]; then
  SHARED_BUFFERS_MB=128
elif [ "$SHARED_BUFFERS_MB" -gt 8192 ]; then
  SHARED_BUFFERS_MB=8192
fi

# effective_cache_size: 75% of host RAM, min 256MB, max 24GB (24576MB).
EFFECTIVE_CACHE_MB=$((MEM_MB * 3 / 4))
if [ "$EFFECTIVE_CACHE_MB" -lt 256 ]; then
  EFFECTIVE_CACHE_MB=256
elif [ "$EFFECTIVE_CACHE_MB" -gt 24576 ]; then
  EFFECTIVE_CACHE_MB=24576
fi

# maintenance_work_mem: ~1/32 of host RAM, min 64MB, max 1GB (1024MB).
MAINTENANCE_WORK_MEM_MB=$((MEM_MB / 32))
if [ "$MAINTENANCE_WORK_MEM_MB" -lt 64 ]; then
  MAINTENANCE_WORK_MEM_MB=64
elif [ "$MAINTENANCE_WORK_MEM_MB" -gt 1024 ]; then
  MAINTENANCE_WORK_MEM_MB=1024
fi

# work_mem and parallel workers scaled conservatively to host RAM.
if [ "$MEM_MB" -ge 24576 ]; then
  WORK_MEM="32MB"
elif [ "$MEM_MB" -ge 12288 ]; then
  WORK_MEM="16MB"
elif [ "$MEM_MB" -ge 6144 ]; then
  WORK_MEM="8MB"
else
  WORK_MEM="4MB"
fi

if [ "$MEM_MB" -ge 16384 ]; then
  MAX_PARALLEL_WORKERS=4
elif [ "$MEM_MB" -ge 6144 ]; then
  MAX_PARALLEL_WORKERS=2
else
  MAX_PARALLEL_WORKERS=1
fi

SHARED_BUFFERS="$(format_pg_mem "$SHARED_BUFFERS_MB")"
EFFECTIVE_CACHE_SIZE="$(format_pg_mem "$EFFECTIVE_CACHE_MB")"
MAINTENANCE_WORK_MEM="$(format_pg_mem "$MAINTENANCE_WORK_MEM_MB")"

BODY_TMP="${OUTPUT_FILE}.body.$$"
OUT_TMP="${OUTPUT_FILE}.tmp.$$"
trap 'rm -f "$BODY_TMP" "$OUT_TMP"' EXIT HUP INT TERM

{
  printf 'services:\n'
  printf '  memory-db:\n'
  printf '    command:\n'
  printf '      - "postgres"\n'
  printf '      - "-c"\n'
  printf '      - "shared_buffers=%s"\n' "$SHARED_BUFFERS"
  printf '      - "-c"\n'
  printf '      - "effective_cache_size=%s"\n' "$EFFECTIVE_CACHE_SIZE"
  printf '      - "-c"\n'
  printf '      - "maintenance_work_mem=%s"\n' "$MAINTENANCE_WORK_MEM"
  printf '      - "-c"\n'
  printf '      - "work_mem=%s"\n' "$WORK_MEM"
  printf '      - "-c"\n'
  printf '      - "max_parallel_workers_per_gather=%s"\n' "$MAX_PARALLEL_WORKERS"
  printf '      - "-c"\n'
  printf '      - "random_page_cost=1.1"\n'
  printf '      - "-c"\n'
  printf '      - "effective_io_concurrency=200"\n'
  printf '      - "-c"\n'
  printf '      - "autovacuum_analyze_scale_factor=0.01"\n'
  printf '      - "-c"\n'
  printf '      - "autovacuum_vacuum_scale_factor=0.02"\n'

  if [ "$ENABLE_GPU" = "1" ]; then
    printf '\n'
    printf '  ollama:\n'
    printf '    deploy:\n'
    printf '      resources:\n'
    printf '        reservations:\n'
    printf '          devices:\n'
    printf '            - driver: nvidia\n'
    printf '              count: 1\n'
    printf '              capabilities: [gpu]\n'
  fi

  printf '\n'
  printf '  memory-dashboard:\n'
  printf '    user: "%s:%s"\n' "$HOST_UID" "$HOST_GID"
  if [ "$ENABLE_PROXY" = "1" ]; then
    printf '    networks:\n'
    printf '      - proxy\n'
  fi

  if [ "$ENABLE_PROXY" = "1" ]; then
    printf '\n'
    printf '  agentmemory:\n'
    printf '    networks:\n'
    printf '      - proxy\n'
    printf '\n'
    printf '  embedding-worker:\n'
    printf '    networks:\n'
    printf '      - proxy\n'
    printf '\n'
    printf '  embedding-worker-remote:\n'
    printf '    networks:\n'
    printf '      - proxy\n'
    printf '\n'
    printf '  memory-agent-gateway:\n'
    printf '    networks:\n'
    printf '      - proxy\n'
    printf '\n'
    printf 'networks:\n'
    printf '  proxy:\n'
    printf '    external: true\n'
  fi
} > "$BODY_TMP"

BODY_CHECKSUM="$(cksum < "$BODY_TMP" | awk '{print $1 "-" $2}')"

{
  printf '%s\n' "$MANAGED_HEADER"
  printf '%s%s\n' "$CHECKSUM_PREFIX" "$BODY_CHECKSUM"
  cat "$BODY_TMP"
} > "$OUT_TMP"

if [ "$CURRENT_UID" = "0" ] && [ "$HOST_UID" != "0" ]; then
  chown "${HOST_UID}:${HOST_GID}" "$OUT_TMP" 2>/dev/null || true
fi
mv "$OUT_TMP" "$OUTPUT_FILE"
rm -f "$BODY_TMP"

gpu_label="off"
[ "$ENABLE_GPU" = "1" ] && gpu_label="on (nvidia)"
proxy_label="off"
[ "$ENABLE_PROXY" = "1" ] && proxy_label="on (external proxy network)"

printf 'Generated %s (RAM=%sMB, shared_buffers=%s, effective_cache_size=%s, GPU=%s, proxy=%s, dashboard_user=%s:%s).\n' \
  "$OUTPUT_FILE" "$MEM_MB" "$SHARED_BUFFERS" "$EFFECTIVE_CACHE_SIZE" "$gpu_label" "$proxy_label" "$HOST_UID" "$HOST_GID"
