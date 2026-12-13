#!/usr/bin/env bash
# Run on a second trusted Linux host with existing SSH access.
set -euo pipefail
umask 077
host=${1:?Provide an SSH host}
dest=${2:-"$HOME/.local/share/personal-hub/offsite"}
verify="$(dirname "$0")/backup-personal-state.py"
mkdir -p "$dest"
exec 9>"$dest/.lock"
flock -n 9 || exit 0
latest=$(ssh -o BatchMode=yes "$host" 'cd ~/.local/share/personal-hub/snapshots && find . -mindepth 2 -maxdepth 2 -name manifest.json -printf "%h\n" | sort | tail -1')
[[ $latest =~ ^\./[0-9]{8}-[0-9]{6}$ ]] || exit 1
name=${latest#./}
stage=$(mktemp -d "$dest/.transfer.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
if [[ ! -d $dest/$name ]]; then
    scp -q -r -o BatchMode=yes "$host:.local/share/personal-hub/snapshots/$name" "$stage/source"
    python3 "$verify" restore "$stage/source" "$dest/$name"
fi
python3 "$verify" restore "$dest/$name" "$stage/restore"
echo "Restored and verified $name"
