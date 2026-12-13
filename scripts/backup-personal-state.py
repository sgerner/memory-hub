#!/usr/bin/env python3
"""Online snapshot and isolated restore of the personal service's defined state."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

DATABASES = {"activity.sqlite", "changes.sqlite", "atlas.sqlite", "radar.sqlite", "focus.sqlite", "work.sqlite", "mail/actions.sqlite"}


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def regular(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Expected a private regular file")
    return path


def database(path):
    return contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def verify(root):
    manifest = json.loads(regular(root / "manifest.json").read_text())
    if not isinstance(manifest, dict) or "activity.sqlite" not in manifest:
        raise ValueError("Missing activity database")
    for name, digest in manifest.items():
        parts = Path(name).parts
        if name not in DATABASES and not (len(parts) == 2 and parts[0] == "files"
                and parts[1] != ".." and not parts[1].startswith(".")):
            raise ValueError("Unexpected snapshot entry")
        target = root / name
        if target.parent.is_symlink() or checksum(regular(target)) != digest:
            raise ValueError("Invalid snapshot checksum or directory")
        if name in DATABASES:
            with database(target) as conn:
                if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Database integrity check failed")
    return manifest


def snapshot(root, stage, mail):
    files = root / "files"
    if files.is_symlink() or not files.is_dir():
        raise ValueError("Expected a workspace files directory")
    (stage / "files").mkdir()
    names = []
    fd = os.open(files, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        for path in files.iterdir():
            if path.name.startswith("."):
                continue
            name = "files/" + path.name
            shutil.copyfile(regular(path), stage / name)
            names.append(name)
    finally:
        os.close(fd)
    for name in sorted(DATABASES):
        if name.startswith("mail/"):
            if not mail:
                continue
            src = mail / "actions.sqlite"
            (stage / "mail").mkdir()
        else:
            src = root / name
            if name in {"work.sqlite", "changes.sqlite", "atlas.sqlite", "radar.sqlite", "focus.sqlite"} and not src.exists() and not src.is_symlink():
                continue
        with database(regular(src)) as source, contextlib.closing(sqlite3.connect(stage / name)) as dest:
            source.backup(dest)
            dest.execute("PRAGMA journal_mode=DELETE")
        names.append(name)
    (stage / "manifest.json").write_text(json.dumps({n:checksum(stage / n) for n in names}, sort_keys=True))
    return verify(stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["backup", "restore", "verify"])
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path, nargs="?")
    parser.add_argument("--mail-journal", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.mode == "verify":
        print("Verified entries", len(verify(args.source)))
        return
    target = args.target
    if not target or target.exists() or target.is_symlink() or target.resolve().is_relative_to(args.source.resolve()):
        parser.error("Choose a new isolated target outside source")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        stage = Path(temp) / "state"
        stage.mkdir()
        if args.mode == "backup":
            manifest = snapshot(args.source, stage, args.mail_journal)
        else:
            manifest = verify(args.source)
            (stage / "files").mkdir()
            for name in [*manifest, "manifest.json"]:
                (stage / name).parent.mkdir(exist_ok=True)
                shutil.copyfile(regular(args.source / name), stage / name)
            if verify(stage) != manifest:
                raise ValueError("Restore did not match snapshot")
        stage.rename(target)
        print("Verified entries", len(manifest))


if __name__ == "__main__":
    main()
