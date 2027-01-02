#!/usr/bin/env python3
"""Online snapshot and isolated restore of the personal service's defined state."""
import argparse
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

DATABASES = {"activity.sqlite", "changes.sqlite", "atlas.sqlite", "radar.sqlite", "focus.sqlite", "work.sqlite", "outcomes.sqlite", "mail/actions.sqlite"}
MAIL_JOURNAL_HINT = (
    'Stage a readable SQLite snapshot in "$MEMORY_DATA_DIR/backups/mail-journal" '
    '(see docs/mail.md) and pass --mail-journal "$MEMORY_DATA_DIR/backups/mail-journal".'
)


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_file(src, dst):
    copied = 0
    with src.open("rb") as reader, dst.open("wb") as writer:
        for chunk in iter(lambda: reader.read(65536), b""):
            writer.write(chunk)
            copied += len(chunk)
    return copied


def regular(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Expected a private regular file")
    return path


def mail_journal_source(mail):
    src = mail / "actions.sqlite"
    try:
        if mail.is_symlink():
            raise ValueError("Expected a private regular directory for --mail-journal")
        if not mail.exists():
            raise FileNotFoundError(
                f"Mail journal directory not found at {mail}. {MAIL_JOURNAL_HINT}"
            )
        if not mail.is_dir():
            raise ValueError(
                f"Mail journal path is not a directory: {mail}. {MAIL_JOURNAL_HINT}"
            )
        if src.is_symlink():
            return regular(src)
        if not src.exists():
            raise FileNotFoundError(
                f"Mail journal database not found at {src}. {MAIL_JOURNAL_HINT}"
            )
        regular(src)
        with src.open("rb"):
            pass
    except PermissionError as exc:
        raise PermissionError(
            f"Cannot read mail journal at {src}: {exc}. {MAIL_JOURNAL_HINT}"
        ) from exc
    return src


def database(path):
    return contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def load_manifest(root):
    raw = regular(root / "manifest.json").read_bytes()
    manifest = json.loads(raw.decode("utf-8"))
    if not isinstance(manifest, dict) or "activity.sqlite" not in manifest:
        raise ValueError("Missing activity database")
    # Reject unexpected names before anything is read or written under them.
    for name in manifest:
        parts = Path(name).parts
        if name not in DATABASES and not (len(parts) == 2 and parts[0] == "files"
                and parts[1] != ".." and not parts[1].startswith(".")):
            raise ValueError("Unexpected snapshot entry")
        if (root / name).parent.is_symlink():
            raise ValueError("Invalid snapshot checksum or directory")
    return manifest, raw


def verify(root):
    manifest, _ = load_manifest(root)
    for name, digest in manifest.items():
        target = root / name
        if checksum(regular(target)) != digest:
            raise ValueError("Invalid snapshot checksum or directory")
        if name in DATABASES:
            with database(target) as conn:
                if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("Database integrity check failed")
    return manifest


def _utc_timestamp(now=None):
    current = datetime.now(timezone.utc) if now is None else now
    if current.tzinfo is None:
        raise ValueError("Expected a timezone-aware timestamp")
    return current.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def snapshot(root, stage, mail, now=None):
    files = root / "files"
    if files.is_symlink() or not files.is_dir():
        raise ValueError("Expected a workspace files directory")
    (stage / "files").mkdir()
    copied_files = {}
    fd = os.open(files, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        for path in files.iterdir():
            if path.name.startswith("."):
                continue
            name = "files/" + path.name
            copied_files[name] = _copy_file(regular(path), stage / name)
    finally:
        os.close(fd)
    copied_databases = []
    for name in sorted(DATABASES):
        if name.startswith("mail/"):
            if not mail:
                continue
            src = mail_journal_source(mail)
            (stage / "mail").mkdir()
        else:
            src = root / name
            if name in {"work.sqlite", "changes.sqlite", "atlas.sqlite", "radar.sqlite", "focus.sqlite", "outcomes.sqlite"} and not src.exists() and not src.is_symlink():
                continue
            src = regular(src)
        dest_path = stage / name
        with database(src) as source, contextlib.closing(sqlite3.connect(dest_path)) as dest:
            source.backup(dest)
            dest.execute("PRAGMA journal_mode=DELETE")
        copied_databases.append(name)
    # Single sequential post-copy verification pass over all staged entries.
    manifest = {}
    for name, expected_size in copied_files.items():
        target = regular(stage / name)
        if target.stat().st_size != expected_size:
            raise ValueError("Invalid snapshot checksum or directory")
        manifest[name] = checksum(target)
    for name in copied_databases:
        target = regular(stage / name)
        manifest[name] = checksum(target)
        with database(target) as conn:
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Database integrity check failed")
    (stage / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))
    (stage / "metadata.json").write_text(
        json.dumps({"created_at": _utc_timestamp(now)}, sort_keys=True) + "\n"
    )
    return manifest


def restore(source, stage):
    manifest, raw_manifest = load_manifest(source)
    (stage / "files").mkdir()
    (stage / "manifest.json").write_bytes(raw_manifest)
    for name in manifest:
        (stage / name).parent.mkdir(exist_ok=True)
        shutil.copyfile(regular(source / name), stage / name)
    metadata = source / "metadata.json"
    if metadata.exists() or metadata.is_symlink():
        shutil.copyfile(regular(metadata), stage / "metadata.json")
    # Checking the copy against the manifest also catches a damaged source.
    return verify(stage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["backup", "restore", "verify"])
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path, nargs="?")
    parser.add_argument(
        "--mail-journal",
        type=Path,
        help='Directory containing staged actions.sqlite (e.g. "$MEMORY_DATA_DIR/backups/mail-journal")',
    )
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
            try:
                manifest = snapshot(args.source, stage, args.mail_journal)
            except (FileNotFoundError, PermissionError) as exc:
                print(f"Error: {exc}", file=sys.stderr)
                raise SystemExit(1) from exc
        else:
            manifest = restore(args.source, stage)
        stage.rename(target)
        print("Verified entries", len(manifest))


if __name__ == "__main__":
    main()
