#!/usr/bin/env bash
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run this installer with sudo." >&2
  exit 1
fi

repo_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
unit_dir="${repo_dir}/deploy/systemd"
systemd_dir=/etc/systemd/system

install -d -m 0755 "${systemd_dir}"
ln -sfn "${unit_dir}/memory-hub-ollama-nvidia-refresh.path" "${systemd_dir}/memory-hub-ollama-nvidia-refresh.path"
ln -sfn "${unit_dir}/memory-hub-ollama-nvidia-refresh.service" "${systemd_dir}/memory-hub-ollama-nvidia-refresh.service"

systemctl daemon-reload
systemctl enable --now memory-hub-ollama-nvidia-refresh.path
