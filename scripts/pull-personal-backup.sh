#!/usr/bin/env bash
# Run on a second trusted Linux host with existing SSH access.
set -euo pipefail
umask 077
host=${1:?Provide an SSH host}
dest=${2:-"$HOME/.local/share/personal-hub/offsite"}
raw_remote_dir=${3:-${PERSONAL_BACKUP_REMOTE_DIR:-.local/share/personal-hub/snapshots}}
remote_dir=${raw_remote_dir#\~/}
while [[ $remote_dir == */ ]]; do
    remote_dir=${remote_dir%/}
done
if [[ -z $remote_dir || $remote_dir == -* || $remote_dir == *$'\n'* || $remote_dir == *$'\r'* || $remote_dir =~ (^|/)\.\.(/|$) || ! $remote_dir =~ ^/?[A-Za-z0-9._+-]+(/[A-Za-z0-9._+-]+)*$ ]]; then
    echo "Invalid remote snapshot directory: $raw_remote_dir" >&2
    exit 1
fi
verify="$(dirname "$0")/backup-personal-state.py"
mkdir -p "$dest"
exec 9>"$dest/.lock"
flock -n 9 || exit 0
remote_cmd="cd -- '$remote_dir'"' && find . -mindepth 2 -maxdepth 2 -name manifest.json -printf '\''%h\n'\'' | sed -n '\''/^\.\/[0-9]\{8\}-[0-9]\{6\}$/p'\'' | sort | tail -1'
if ! latest=$(ssh -o BatchMode=yes "$host" "$remote_cmd"); then
    echo "Failed to list snapshots on $host in $remote_dir" >&2
    exit 1
fi
if [[ ! $latest =~ ^\./[0-9]{8}-[0-9]{6}$ ]]; then
    echo "No valid snapshot found on $host in $remote_dir" >&2
    exit 1
fi
name=${latest#./}
stage=$(mktemp -d "$dest/.transfer.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
if [[ ! -d $dest/$name ]]; then
    scp -q -r -o BatchMode=yes "$host:$remote_dir/$name" "$stage/source"
    python3 "$verify" restore "$stage/source" "$dest/$name"
else
    python3 "$verify" restore "$dest/$name" "$stage/restore"
fi
echo "Restored and verified $name"
if [[ ${PERSONAL_BACKUP_REPORT:-0} == 1 ]]; then
    # A receipt means this exact manifest passed an isolated off-host restore.
    # Do not acknowledge an older local copy if the server changed under it.
    digest=$(sha256sum < "$dest/$name/manifest.json")
    digest=${digest%% *}
    [[ $digest =~ ^[0-9a-f]{64}$ ]] || exit 1
    ssh -o BatchMode=yes "$host" "cd -- '$remote_dir' &&
        printf '%s  %s\n' '$digest' '$name/manifest.json' | sha256sum --check --status &&
        umask 077 && tmp=\$(mktemp .offsite-XXXXXXXX) &&
        trap 'rm -f -- \"\$tmp\"' EXIT &&
        printf '%s %s\n' '$name' '$digest' > \"\$tmp\" &&
        mv -- \"\$tmp\" .offsite-verified"
fi
