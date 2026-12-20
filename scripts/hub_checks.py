"""Evidence for recovery, ingestion health and feedback-driven improvements."""

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3
import stat
import tempfile

import outcomes

DAY = 86400
STAMP = re.compile(r"^\d{8}-\d{6}$")
WORKERS = {
    "backup": 36,
    "email-worker": 2,
    "docs-worker": 8,
    "obsidian-worker": 8,
    "github-worker": 12,
}
REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = REPO_ROOT / ".env"
LEGACY_STATUS_DIR = Path("~/opt/appdata/memory-hub/status")
VERIFY = runpy.run_path(str(Path(__file__).with_name("backup-personal-state.py")))[
    "verify"
]
LOCAL_RECEIPT = ".local-verified"


def _stamp(name):
    return datetime.strptime(name, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)


def _stat_tuple(st):
    return [
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_ctime_ns,
        st.st_nlink,
    ]


def _read_regular_file(path, *, require_single_link=False):
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    if require_single_link and st.st_nlink != 1:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = None
    try:
        fd = os.open(path, flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (
            st.st_dev,
            st.st_ino,
        ):
            return None
        if require_single_link and fst.st_nlink != 1:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = None
            data = stream.read()
        if len(data) != fst.st_size:
            return None
        return data, _stat_tuple(fst)
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _read_regular_bytes(path, *, require_single_link=False):
    result = _read_regular_file(path, require_single_link=require_single_link)
    return None if result is None else result[0]


def _entry_meta(root, name):
    parts = Path(name).parts
    if not parts or ".." in parts or Path(name).is_absolute():
        return None
    target = root / name
    try:
        current = root
        for part in parts[:-1]:
            current = current / part
            parent_st = os.lstat(current)
            if not stat.S_ISDIR(parent_st.st_mode):
                return None
        st = os.lstat(target)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        return None
    return _stat_tuple(st)


def _capture_snapshot_state(latest):
    try:
        dir_st = os.lstat(latest)
    except OSError:
        return None
    if not stat.S_ISDIR(dir_st.st_mode):
        return None
    manifest_file = _read_regular_file(
        latest / "manifest.json", require_single_link=True
    )
    if manifest_file is None:
        return None
    manifest_bytes, manifest_meta = manifest_file
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(manifest, dict) or "activity.sqlite" not in manifest:
        return None
    entries = {}
    parents = {}
    for name in manifest:
        meta = _entry_meta(latest, name)
        if meta is None:
            return None
        entries[name] = meta
        parts = Path(name).parts
        current = latest
        for part in parts[:-1]:
            current = current / part
            key = str(current)
            if key not in parents:
                try:
                    parent_st = os.lstat(current)
                except OSError:
                    return None
                if not stat.S_ISDIR(parent_st.st_mode):
                    return None
                parents[key] = (parent_st.st_dev, parent_st.st_ino)
    return {
        "dir_id": (dir_st.st_dev, dir_st.st_ino),
        "parents": parents,
        "manifest_meta": manifest_meta,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "manifest": manifest,
        "entries": entries,
    }


def _unlink_receipt(receipt):
    try:
        receipt.unlink(missing_ok=True)
    except OSError:
        pass


def _read_local_receipt(receipt):
    raw = _read_regular_bytes(receipt)
    if raw is None:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def _cached_manifest(latest, now, cached):
    if not isinstance(cached, dict) or cached.get("snapshot") != latest.name:
        return None
    verified_at = cached.get("verified_at")
    if isinstance(verified_at, bool) or not isinstance(verified_at, (int, float)):
        return None
    age = now.timestamp() - verified_at
    if not (0 <= age <= DAY):
        return None
    try:
        if not stat.S_ISDIR(os.lstat(latest).st_mode):
            return None
    except OSError:
        return None
    manifest_bytes = _read_regular_bytes(
        latest / "manifest.json", require_single_link=True
    )
    if manifest_bytes is None:
        return None
    if hashlib.sha256(manifest_bytes).hexdigest() != cached.get("manifest_sha256"):
        return None
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(manifest, dict) or "activity.sqlite" not in manifest:
        return None
    entries = cached.get("entries")
    if not isinstance(entries, dict) or set(entries.keys()) != set(manifest.keys()):
        return None
    for name in manifest:
        meta = _entry_meta(latest, name)
        if meta is None or entries.get(name) != meta:
            return None
    return manifest


def _write_local_receipt(directory, latest, now, state):
    payload = {
        "snapshot": latest.name,
        "verified_at": now.timestamp(),
        "manifest_sha256": state["manifest_sha256"],
        "entries": state["entries"],
    }
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=directory,
            prefix=LOCAL_RECEIPT + ".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, directory / LOCAL_RECEIPT)
        tmp_path = None
    except OSError:
        pass
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _verify_local(directory, latest, now):
    receipt = directory / LOCAL_RECEIPT
    cached = _read_local_receipt(receipt)
    manifest = _cached_manifest(latest, now, cached)
    if manifest is not None:
        return manifest
    before = _capture_snapshot_state(latest)
    try:
        manifest = VERIFY(latest)
    except Exception:
        if isinstance(cached, dict) and cached.get("snapshot") == latest.name:
            _unlink_receipt(receipt)
        raise
    after = _capture_snapshot_state(latest)
    if before is not None and after == before and after["manifest"] == manifest:
        _write_local_receipt(directory, latest, now, after)
    elif isinstance(cached, dict) and cached.get("snapshot") == latest.name:
        _unlink_receipt(receipt)
    return manifest


def _snapshot_time(snapshot_dir):
    metadata = snapshot_dir / "metadata.json"
    if metadata.exists() or metadata.is_symlink():
        if metadata.is_symlink() or not metadata.is_file():
            raise ValueError("Invalid metadata.json file")
        doc = json.loads(metadata.read_text())
        if not isinstance(doc, dict):
            raise ValueError("Invalid metadata.json object")
        raw = doc.get("created_at")
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError("Missing created_at in metadata.json")
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("Naive created_at in metadata.json")
        return parsed.astimezone(timezone.utc), "metadata"
    return _stamp(snapshot_dir.name), "dirname"


def _read_dotenv(path):
    values = {}
    if not path or path.is_symlink() or not path.is_file():
        return values
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, val = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key and val:
            values[key] = val
    return values


def _resolve_status_dir(env_file=None):
    explicit = os.getenv("HUB_STATUS_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    dotenv = _read_dotenv(ENV_FILE if env_file is None else env_file)
    dotenv_status = dotenv.get("HUB_STATUS_DIR", "").strip()
    if dotenv_status:
        return Path(dotenv_status).expanduser()
    data_dir = os.getenv("MEMORY_DATA_DIR", "").strip() or dotenv.get(
        "MEMORY_DATA_DIR", ""
    ).strip()
    if data_dir:
        candidate = Path(data_dir).expanduser() / "status"
        if candidate.is_dir():
            return candidate
    legacy = LEGACY_STATUS_DIR.expanduser()
    if legacy.is_dir():
        return legacy
    return None


def _backup(home, now, metrics, issues):
    directory = home / "snapshots"
    candidates = sorted(
        p
        for p in directory.glob("????????-??????")
        if STAMP.fullmatch(p.name)
        and p.is_dir()
        and not p.is_symlink()
        and (p / "manifest.json").is_file()
    )
    metrics["local_verified"] = 0
    if candidates:
        latest = candidates[-1]
        try:
            manifest = _verify_local(directory, latest, now)
        except (ValueError, OSError, TypeError, sqlite3.Error):
            issues.append(
                (
                    "snapshot-integrity",
                    "The newest personal snapshot failed checksum or SQLite integrity verification.",
                )
            )
        else:
            metrics["local_verified"] = 1
            metrics["journal_included"] = int("mail/actions.sqlite" in manifest)
            metrics["outcomes_included"] = int("outcomes.sqlite" in manifest)
            if (home / "mail/policy.json").exists() and not metrics["journal_included"]:
                issues.append(
                    ("journal", "The personal snapshot lacks the mail action journal.")
                )
        try:
            when, source = _snapshot_time(latest)
        except (ValueError, OSError, TypeError):
            issues.append(
                (
                    "snapshot-metadata",
                    "The newest personal snapshot metadata.json is unreadable or has an invalid UTC created_at timestamp.",
                )
            )
        else:
            age = int((now - when).total_seconds())
            if age < -60:
                if source == "dirname":
                    msg = (
                        "The newest personal snapshot directory timestamp is in the future "
                        "(likely local-time naming or clock skew). Use UTC directory names or record metadata.json."
                    )
                else:
                    msg = (
                        "The newest personal snapshot created_at timestamp is in the future "
                        "(possible clock skew)."
                    )
                issues.append(("snapshot-skew", msg))
            else:
                metrics["snapshot_age_minutes"] = max(0, age // 60)
                if age > 36 * 3600:
                    issues.append(
                        (
                            "snapshot-late",
                            "The latest personal snapshot is older than 36 hours.",
                        )
                    )
    else:
        issues.append(("snapshot", "There is no completed local personal snapshot."))
    receipt = directory / ".offsite-verified"
    metrics["offsite_verified"] = 0
    if not receipt.exists() and not receipt.is_symlink() and not (home / "offsite.enabled").exists():
        return
    if not receipt.exists() and not receipt.is_symlink():
        issues.append(("offsite-missing", "The off-host restore receipt is missing."))
        return
    try:
        if receipt.is_symlink() or not receipt.is_file():
            raise ValueError("Invalid receipt file")
        parts = receipt.read_text().strip().split()
        if len(parts) != 2:
            raise ValueError("Invalid receipt format")
        name, digest = parts
        if not STAMP.fullmatch(name) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid receipt contents")
    except (OSError, ValueError):
        issues.append(
            (
                "offsite-invalid",
                "The off-host restore receipt is invalid or unreadable.",
            )
        )
        return
    manifest = directory / name / "manifest.json"
    try:
        if (
            manifest.is_symlink()
            or manifest.parent.is_symlink()
            or not manifest.is_file()
            or hashlib.sha256(manifest.read_bytes()).hexdigest() != digest
        ):
            raise ValueError("Manifest digest mismatch")
    except (OSError, ValueError):
        issues.append(
            (
                "offsite-mismatch",
                "The off-host restore receipt does not match its snapshot manifest.",
            )
        )
        return
    try:
        when, source = _snapshot_time(directory / name)
    except (OSError, ValueError, TypeError):
        issues.append(
            (
                "offsite-metadata",
                "The off-host snapshot metadata.json is unreadable or has an invalid UTC created_at timestamp.",
            )
        )
        return
    age = int((now - when).total_seconds())
    if age < -60:
        if source == "dirname":
            msg = (
                "The off-host snapshot directory timestamp is in the future "
                "(likely local-time naming or clock skew). Use UTC directory names or record metadata.json."
            )
        else:
            msg = (
                "The off-host snapshot created_at timestamp is in the future "
                "(possible clock skew)."
            )
        issues.append(("offsite-skew", msg))
        return
    metrics["offsite_age_minutes"] = max(0, age // 60)
    if age > 48 * 3600:
        issues.append(
            (
                "offsite-late",
                "No confirmed off-host restore of a snapshot from the last 48 hours.",
            )
        )
    else:
        metrics["offsite_verified"] = 1


def operations(home, *, now, sql):
    issues, metrics = [], {}
    _backup(home, now, metrics, issues)
    status_dir = _resolve_status_dir()
    checked_workers = status_dir is not None and status_dir.is_dir()
    if checked_workers:
        for service, hours in WORKERS.items():
            label = (
                "Database dump staging"
                if service == "backup"
                else service.replace("-worker", " ingestion")
            )
            try:
                doc = json.loads((status_dir / (service + ".json")).read_text())
                stamp = datetime.fromisoformat(
                    doc["last_success_at"].replace("Z", "+00:00")
                )
                age = int((now - stamp).total_seconds())
                if age < -300:
                    raise ValueError
                metrics[service.replace("-", "_") + "_age_minutes"] = max(0, age // 60)
                if age > hours * 3600:
                    issues.append(
                        (service, f"{label} has no verified success in {hours} hours.")
                    )
                elif service == "backup" and doc.get("status") == "error":
                    issues.append(
                        (
                            service,
                            "The latest database dump failed. Check the prior copy before any retry.",
                        )
                    )
                if service == "email-worker":
                    metrics["dead_letters"] = max(
                        0, int(doc.get("details", {}).get("dead_letter_count") or 0)
                    )
                    if metrics["dead_letters"]:
                        issues.append(
                            (
                                "email-repair",
                                "Mail ingestion has messages awaiting repair.",
                            )
                        )
            except (KeyError, TypeError, AttributeError, ValueError, OSError):
                issues.append(
                    (
                        service,
                        f"{label} status is unavailable. Check the worker before assuming a failure.",
                    )
                )
    rows = sql("""SELECT json_build_array(count(*),count(*) FILTER
              (WHERE attempts>=5 OR due < now()-interval '15 minutes'))
              FROM hub_pending WHERE NOT historical""")
    metrics["queued"], metrics["delayed"] = json.loads(rows[0])
    if metrics["delayed"]:
        issues.append(
            (
                "queue",
                "Personal events are overdue or have failed at least five attempts.",
            )
        )
    items = []
    if issues:
        items.append(
            dict(
                key="health",
                revision=outcomes.fingerprint(sorted(code for code, _ in issues)),
                title="Check recovery or source coverage",
                priority=4,
                reason=issues[0][1]
                + (f" Plus {len(issues) - 1} other checks." if len(issues) > 1 else ""),
                next_step="Review the failed checks. Confirm a verified copy before attempting any repair.",
                prepared="\n".join(msg for _, msg in issues),
            )
        )
    state = "ok" if checked_workers else "partial"
    reason = (
        "Verifies personal snapshots and matching off-host receipts when enabled. Database staging is a separate check."
        if checked_workers
        else "Verified personal snapshots and event queue; skipped database dump and worker status checks because no status directory is configured or present."
    )
    return dict(
        feed="operations",
        state=state,
        items=items,
        metrics=dict(metrics, concerns=len(issues)),
        reason=reason,
    )


def _read(path):
    return closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    )


def learning(home, *, now):
    """Report only explicit evidence. Never count silence, selection or byte counts as success."""
    start = int(now.timestamp()) - 30 * DAY
    metrics, items = {}, []
    state = home / "state"
    with _read(state / "outcomes.sqlite") as db:
        votes = defaultdict(Counter)
        for feed, action, count in db.execute(
            """
            SELECT feed,event,count(*) FROM (
                SELECT DISTINCT f.feed,s.id,s.revision,s.event FROM signals s
                JOIN findings f ON f.id=s.id WHERE s.at>=? AND f.feed!='learning'
            ) GROUP BY feed,event""",
            (start,),
        ):
            votes[feed][action] += count
            metrics[action] = metrics.get(action, 0) + count
        (
            metrics["batches_delivered"],
            metrics["batches_suppressed"],
            metrics["batches_failed"],
        ) = db.execute(
            """
            SELECT count(*) FILTER (WHERE outcome='delivered'),
                   count(*) FILTER (WHERE outcome='suppressed'),
                   count(*) FILTER (WHERE outcome='failed')
            FROM reservations WHERE created>=?""",
            (int(now.timestamp()) - 7 * DAY,),
        ).fetchone()
    for feed, counts in votes.items():
        bad, good = counts["irrelevant"], counts["helpful"]
        missed = counts["missed"]
        if bad >= 3 and bad >= good * 2:
            items.append(
                dict(
                    key="noise-" + feed,
                    title="Review alerts for " + feed,
                    priority=1,
                    reason=f"{bad} of {bad + good} explicit ratings marked changes irrelevant in 30 days.",
                    next_step="Inspect those updates and pause or narrow a watch if it no longer helps.",
                    revision="noise",
                )
            )
        if missed >= 2:
            items.append(
                dict(
                    key="missed-" + feed,
                    title="Check what slipped through in " + feed,
                    priority=2,
                    reason=f"{missed} distinct updates were marked missed in 30 days.",
                    next_step="Check source freshness, delivery receipts and the watch scope for these examples.",
                    revision="missed",
                )
            )
    if (state / "focus.sqlite").is_file():
        with _read(state / "focus.sqlite") as db:
            rows = db.execute(
                """SELECT rating,count(*),coalesce(sum(bytes),0)
              FROM impressions WHERE ts>=? GROUP BY rating""",
                (start,),
            ).fetchall()
        metrics["recalls"] = sum(row[1] for row in rows)
        metrics["context_bytes"] = sum(max(0, int(row[2])) for row in rows)
        metrics["saved_repeats"] = sum(
            row[1] for row in rows if row[0] == "saved_repeat"
        )
        metrics["rated_recalls"] = sum(row[1] for row in rows if row[0])
        misses = sum(row[1] for row in rows if row[0] in ("missed", "stale"))
        if misses >= 3 and misses * 2 >= metrics["rated_recalls"]:
            items.append(
                dict(
                    key="recall",
                    title="Check retrieval against recent misses",
                    priority=2,
                    reason=f"{misses} of {metrics['rated_recalls']} rated recalls were stale or missed relevant evidence.",
                    next_step="Replay the missed queries with known source IDs before changing the retrieval settings.",
                    revision="review",
                )
            )
    return dict(
        feed="learning",
        state="ok",
        items=items,
        metrics=metrics,
        reason="30 days of explicit feedback and recall activity. Batch delivery counts cover seven days and do not prove a read.",
    )
