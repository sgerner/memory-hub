#!/usr/bin/env python3
"""Deliver coalesced Postgres changes to the local personal bridge."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import importlib.util
import json
from functools import cache
import os
import re
import secrets
import sqlite3
import tempfile
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timezone, timedelta
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT.parent / ".env"


def load_categories():
    """Built-in categories plus custom ones from MEMORY_CATEGORIES (environment, then .env)."""
    configured = os.environ.get("MEMORY_CATEGORIES", "")
    if not configured and ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            match = re.match(r"\s*(?:export\s+)?MEMORY_CATEGORIES\s*=(.*)", line)
            if match:
                configured = re.sub(r"\s#.*", "", match[1]).strip().strip("\"'")
    # Built-ins always stay: events already queued for them must still be delivered.
    names = ["agent", "emails", "documents", "obsidian", "code"]
    names += [name.strip() for name in configured.split(",")]
    return tuple(dict.fromkeys(n for n in names if re.fullmatch(r"[a-z][a-z0-9_]{0,62}", n)))


CATEGORIES = load_categories()
MAX_WORKERS = 6
MAX_ATLAS_INGEST_ITEMS = 100
MAX_ATLAS_INGEST_BYTES = 400 * 1024
_ATLAS_INGEST_ENVELOPE_BYTES = len(b'{"action": "ingest", "args": {"items": []}}')
MAX_ATLAS_FORGET_ITEMS = 100
MAX_ATLAS_FORGET_BYTES = 400 * 1024
_ATLAS_FORGET_ENVELOPE_BYTES = len(b'{"action": "forget", "args": {"items": []}}')
MAX_RADAR_SCAN_ITEMS = 100
MAX_RADAR_SCAN_BYTES = 400 * 1024
_RADAR_SCAN_ENVELOPE_BYTES = len(b'{"action": "scan", "args": {"items": []}}')
_PSQL_CMD = [
    "docker",
    "exec",
    "-i",
    "memory-db",
    "sh",
    "-ec",
    'exec psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
]
_DELIVERY_ERRORS = (
    ValueError,
    TypeError,
    KeyError,
    subprocess.SubprocessError,
    OSError,
)


class _PsqlSession:
    """Lazy persistent `docker exec ... psql` subprocess reused across a pump tick."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._stderr = None
        self._counter = 0

    def _start(self):
        if self._proc is not None and self._proc.poll() is None:
            return
        self.close()
        self._stderr = tempfile.TemporaryFile()
        try:
            self._proc = subprocess.Popen(
                _PSQL_CMD,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._stderr,
            )
        except BaseException:
            self.close()
            raise

    def close(self):
        proc, self._proc = self._proc, None
        stderr_file, self._stderr = self._stderr, None
        if proc is not None:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            if proc.stdout and not proc.stdout.closed:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
        if stderr_file is not None:
            try:
                stderr_file.close()
            except OSError:
                pass

    def _read_stderr(self, offset=0):
        if self._stderr is None:
            return ""
        try:
            self._stderr.seek(offset)
            return self._stderr.read().decode("utf-8", errors="replace")
        except OSError:
            return ""

    def query(self, statement):
        with self._lock:
            self._start()
            self._counter += 1
            sentinel = (
                f"__HUB_PUMP_END_{os.getpid()}_{self._counter}_{secrets.token_hex(8)}__"
            )
            sentinel_line = (sentinel + "\n").encode("utf-8")
            body = statement.rstrip()
            if body and not body.endswith(";"):
                body += "\n;"
            payload = f"{body}\n\\echo {sentinel}\n".encode("utf-8")
            err_offset = self._stderr.seek(0, os.SEEK_END) if self._stderr else 0
            proc = self._proc
            lines = []
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
                while True:
                    raw = proc.stdout.readline()
                    if not raw:
                        rc = proc.wait() or 1
                        err = self._read_stderr(err_offset)
                        self.close()
                        raise subprocess.CalledProcessError(
                            rc,
                            _PSQL_CMD,
                            output="\n".join(lines),
                            stderr=err,
                        )
                    if raw == sentinel_line:
                        return lines
                    if raw.endswith(b"\n"):
                        raw = raw[:-1]
                    lines.append(raw.decode("utf-8"))
            except subprocess.CalledProcessError:
                raise
            except (OSError, ValueError):
                err = self._read_stderr(err_offset)
                rc = proc.poll()
                self.close()
                raise subprocess.CalledProcessError(
                    rc or 1,
                    _PSQL_CMD,
                    output="\n".join(lines),
                    stderr=err,
                )


_SQL_SESSION = None


@contextmanager
def sql_session():
    """Reuse a single lazy `psql` subprocess for all `sql()` calls in this block."""
    global _SQL_SESSION
    prev = _SQL_SESSION
    session = _PsqlSession()
    _SQL_SESSION = session
    try:
        yield session
    finally:
        _SQL_SESSION = prev
        session.close()


def sql(statement):
    if _SQL_SESSION is not None:
        return _SQL_SESSION.query(statement)
    output = subprocess.run(
        _PSQL_CMD,
        input=statement,
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    # Unicode line and paragraph separators are valid inside JSON strings.
    return output.rstrip("\n").split("\n") if output else []


def _load_agent_module():
    spec = importlib.util.spec_from_file_location("hub_agent", ROOT / "hub-agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_AGENT = _load_agent_module()
HubError = _AGENT.HubError
_UNSET = object()


@cache
def _get_client(url, token):
    return _AGENT.HubClient(url, token)


def call(tool, action, **args):
    url = os.environ.get("HUB_AGENT_URL") or _AGENT.DEFAULT_URL
    token = _AGENT.get_token(os.environ)
    return _get_client(url, token).call_tool(tool, action, args)


def names(value):
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = None
    return [
        x.strip()[:120]
        for x in (parsed if isinstance(parsed, list) else [value])
        if isinstance(x, str) and x.strip()
    ][:12]


def table_exists(name):
    return sql(f"SELECT 1 WHERE to_regclass('{name}') IS NOT NULL") == ["1"]


def install_outbox():
    sql((ROOT / "outbox.sql").read_text())
    reconcile_triggers()  # outbox.sql covers the built-in tables; this adds custom ones.
    installed = []
    skipped = []
    for cat in CATEGORIES:
        table = f"memory_{cat}"
        if table_exists(table):
            installed.append(table)
        else:
            skipped.append(table)
    installed_text = ", ".join(installed) if installed else "none"
    skipped_text = ", ".join(skipped) if skipped else "none"
    print(f"Outbox installed triggers: {installed_text}")
    print(f"Outbox skipped absent tables: {skipped_text}")
    return {"installed": installed, "skipped": skipped}


def reconcile_triggers():
    cat_array = ",".join(f"'{cat}'" for cat in CATEGORIES)
    rows = sql(
        f"""WITH schema_state AS (
            SELECT
                EXISTS (
                    SELECT 1
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_schema()
                      AND c.relname = 'hub_pending'
                      AND c.relkind IN ('r', 'p')
                ) AS has_pending,
                EXISTS (
                    SELECT 1
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = current_schema()
                      AND p.proname = 'hub_notify'
                      AND p.pronargs = 0
                ) AS has_notify,
                EXISTS (
                    SELECT 1
                    FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = current_schema()
                      AND p.proname = 'hub_notify_update'
                      AND p.pronargs = 0
                ) AS has_notify_update,
                EXISTS (
                    SELECT 1
                    FROM pg_indexes
                    WHERE schemaname = current_schema()
                      AND tablename = 'hub_pending'
                      AND indexname = 'hub_historical_cat_rev'
                ) AS has_historical_idx,
                EXISTS (
                    SELECT 1
                    FROM pg_indexes
                    WHERE schemaname = current_schema()
                      AND tablename = 'hub_pending'
                      AND indexname = 'hub_historical_ready_cat_rev'
                ) AS has_historical_ready_idx,
                EXISTS (
                    SELECT 1
                    FROM pg_indexes
                    WHERE schemaname = current_schema()
                      AND tablename = 'hub_pending'
                      AND indexname = 'hub_live_pending_due'
                ) AS has_live_pending_idx,
                EXISTS (
                    SELECT 1
                    FROM pg_class c
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_schema()
                      AND c.relname = 'hub_pending'
                      AND c.relkind IN ('r', 'p')
                      AND c.reloptions IS NOT NULL
                      AND (
                        SELECT count(DISTINCT split_part(opt, '=', 1))
                        FROM unnest(c.reloptions) AS opt
                        WHERE split_part(opt, '=', 1) IN (
                            'autovacuum_vacuum_threshold',
                            'autovacuum_vacuum_scale_factor',
                            'autovacuum_analyze_threshold',
                            'autovacuum_analyze_scale_factor'
                        )
                      ) = 4
                ) AS has_pending_autovacuum
        )
        SELECT 'missing:' || req.obj
        FROM schema_state
        CROSS JOIN LATERAL (VALUES
            ('hub_pending', schema_state.has_pending),
            ('hub_notify()', schema_state.has_notify),
            ('hub_notify_update()', schema_state.has_notify_update),
            ('hub_historical_cat_rev', schema_state.has_historical_idx),
            ('hub_historical_ready_cat_rev', schema_state.has_historical_ready_idx),
            ('hub_live_pending_due', schema_state.has_live_pending_idx),
            ('hub_pending autovacuum', schema_state.has_pending_autovacuum)
        ) AS req(obj, present)
        WHERE (
            schema_state.has_pending
            OR schema_state.has_notify
            OR schema_state.has_notify_update
            OR schema_state.has_historical_idx
            OR schema_state.has_historical_ready_idx
            OR schema_state.has_live_pending_idx
            OR schema_state.has_pending_autovacuum
        )
          AND NOT (
            schema_state.has_pending
            AND schema_state.has_notify
            AND schema_state.has_notify_update
            AND schema_state.has_historical_idx
            AND schema_state.has_historical_ready_idx
            AND schema_state.has_live_pending_idx
            AND schema_state.has_pending_autovacuum
        )
          AND NOT req.present
        UNION ALL
        SELECT cat
        FROM unnest(ARRAY[{cat_array}]) AS cat
        CROSS JOIN schema_state
        WHERE schema_state.has_pending
          AND schema_state.has_notify
          AND schema_state.has_notify_update
          AND schema_state.has_historical_idx
          AND schema_state.has_historical_ready_idx
          AND schema_state.has_live_pending_idx
          AND schema_state.has_pending_autovacuum
          AND to_regclass('memory_' || cat) IS NOT NULL
          AND (
            SELECT count(DISTINCT tgname)
            FROM pg_trigger
            WHERE tgrelid = to_regclass('memory_' || cat)
              AND tgname IN ('hub_change_event', 'hub_change_event_update')
              AND NOT tgisinternal
          ) < 2"""
    )
    missing_objects = [
        row[len("missing:") :] for row in rows if row.startswith("missing:")
    ]
    if missing_objects:
        print(
            "Error: partial or legacy outbox schema detected "
            f"(missing: {', '.join(missing_objects)}). "
            "Run `python3 scripts/hub-pump.py --install` to upgrade the outbox schema.",
            file=sys.stderr,
        )
        sys.exit(1)
    missing = rows
    reconciled = []
    for cat in missing:
        if cat not in CATEGORIES:
            continue
        try:
            active = (
                "WHERE lifecycle_status IS NULL OR lifecycle_status='active'"
                if "t.lifecycle_status" in columns(cat)
                else ""
            )
            sql(
                f"""BEGIN;
                SET LOCAL lock_timeout = '2s';
                DO $$
                DECLARE
                    tbl text := 'memory_{cat}';
                    tbl_oid regclass := to_regclass('memory_{cat}');
                BEGIN
                    IF tbl_oid IS NOT NULL AND (
                        SELECT count(DISTINCT tgname) FROM pg_trigger
                        WHERE tgrelid = tbl_oid
                          AND tgname IN ('hub_change_event', 'hub_change_event_update')
                          AND NOT tgisinternal
                    ) < 2 THEN
                        EXECUTE format(
                            'CREATE OR REPLACE TRIGGER hub_change_event AFTER INSERT OR DELETE ON %I FOR EACH ROW EXECUTE FUNCTION %I.hub_notify(%L)',
                            tbl, current_schema(), '{cat}'
                        );
                        EXECUTE format(
                            'CREATE OR REPLACE TRIGGER hub_change_event_update AFTER UPDATE ON %I REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION %I.hub_notify_update(%L)',
                            tbl, current_schema(), '{cat}'
                        );
                    END IF;
                END $$;
                INSERT INTO hub_pending(category,source_id,historical)
                SELECT '{cat}',id,true FROM memory_{cat} {active}
                ON CONFLICT DO NOTHING;
                COMMIT;"""
            )
        except subprocess.CalledProcessError as exc:
            raw_stderr = exc.stderr
            if isinstance(raw_stderr, bytes):
                raw_stderr = raw_stderr.decode("utf-8", errors="replace")
            detail = (raw_stderr or "").strip()
            suffix = f": {detail}" if detail else ""
            print(
                f"Warning: failed to reconcile outbox trigger for memory_{cat}{suffix}",
                file=sys.stderr,
            )
            continue
        reconciled.append(cat)
        print(f"Reconciled outbox trigger for memory_{cat}", file=sys.stderr)
    return reconciled


_KNOWN_COLUMNS = (
    "account",
    "created_at",
    "date",
    "enrichment_people",
    "enrichment_project",
    "folder",
    "github_updated_at",
    "in_reply_to",
    "lifecycle_status",
    "message_id",
    "project",
    "receiver",
    "references_ids",
    "sender",
    "subject",
    "thread_id",
    "title",
    "type",
)


@cache
def _all_columns():
    union_sql = " UNION ALL ".join(
        f"SELECT '{cat}' AS cat, attname FROM pg_attribute "
        f"WHERE attrelid=to_regclass('memory_{cat}') AND attnum > 0 AND NOT attisdropped"
        for cat in CATEGORIES
    )
    found_by_cat = {cat: set() for cat in CATEGORIES}
    for line in sql(union_sql):
        cat, sep, attname = line.partition("|")
        if sep and cat in found_by_cat:
            found_by_cat[cat].add(attname)
    return {
        cat: ", ".join(
            "t." + key if key in found_by_cat[cat] else "NULL AS " + key
            for key in _KNOWN_COLUMNS
        )
        for cat in CATEGORIES
    }


def columns(cat):
    if cat not in CATEGORIES:
        return ", ".join("NULL AS " + key for key in _KNOWN_COLUMNS)
    return _all_columns()[cat]


def _should_radar_scan(event, row, cat):
    if event.get("historical"):
        return False
    if cat == "code":
        return row["meta"].get("type") == "github_discussion"
    if cat == "emails":
        received = mail_date(row["meta"].get("date"))
        if not received or received < datetime.now(timezone.utc) - timedelta(days=14):
            return False
    return True


def _deliver_primary(event, row=_UNSET):
    """Run atlas ingest (or radar+atlas forget) and return radar scan item if eligible."""
    cat, mid = event["category"], int(event["source_id"])
    if cat not in CATEGORIES:
        raise ValueError
    ref = dict(category=cat, id=str(mid))
    if row is _UNSET:
        # Select only small metadata fields. Never serialize the vector column.
        rows = sql(f"""SELECT json_build_object('body',left(document,6000),'meta',
            (SELECT row_to_json(m) FROM (SELECT {columns(cat)}) m))
            FROM memory_{cat} t WHERE id={mid};""")
        row = json.loads(rows[0]) if rows else None
    if not row or row["meta"]["lifecycle_status"] not in (None, "active"):
        for tool in ("radar", "atlas"):
            call(tool, "forget", **ref)
        return None
    source, item = normalize(row, ref)
    call("atlas", "ingest", **source)
    if _should_radar_scan(event, row, cat):
        if "revision" in event:
            item["source_revision"] = int(event["revision"])
        return item
    return None


def deliver(event, row=_UNSET):
    item = _deliver_primary(event, row=row)
    if item is not None:
        call("radar", "scan", items=[item])


def _chunk_payload_items(
    entries,
    get_item,
    *,
    max_items,
    max_bytes,
    envelope_bytes,
):
    """Pack entries into count- and byte-bounded JSON array chunks."""
    chunks = []
    current = []
    current_bytes = envelope_bytes
    for entry in entries:
        item = get_item(entry)
        item_bytes = len(json.dumps(item, ensure_ascii=False).encode("utf-8"))
        sep_bytes = 2 if current else 0
        if current and (
            len(current) >= max_items
            or current_bytes + sep_bytes + item_bytes > max_bytes
        ):
            chunks.append(current)
            current = [entry]
            current_bytes = envelope_bytes + item_bytes
        else:
            current.append(entry)
            current_bytes += sep_bytes + item_bytes
    if current:
        chunks.append(current)
    return chunks


def _chunk_atlas_items(
    pending_items,
    *,
    max_items=MAX_ATLAS_INGEST_ITEMS,
    max_bytes=MAX_ATLAS_INGEST_BYTES,
):
    """Pack (index, source, radar_item) tuples into count- and byte-bounded Atlas ingest chunks."""
    return _chunk_payload_items(
        pending_items,
        lambda entry: entry[1],
        max_items=max_items,
        max_bytes=max_bytes,
        envelope_bytes=_ATLAS_INGEST_ENVELOPE_BYTES,
    )


def _chunk_atlas_forgets(
    pending_forgets,
    *,
    max_items=MAX_ATLAS_FORGET_ITEMS,
    max_bytes=MAX_ATLAS_FORGET_BYTES,
):
    """Pack (index, ref) tuples into count- and byte-bounded Atlas forget chunks."""
    return _chunk_payload_items(
        pending_forgets,
        lambda entry: entry[1],
        max_items=max_items,
        max_bytes=max_bytes,
        envelope_bytes=_ATLAS_FORGET_ENVELOPE_BYTES,
    )


def _chunk_radar_items(
    pending_items,
    *,
    max_items=MAX_RADAR_SCAN_ITEMS,
    max_bytes=MAX_RADAR_SCAN_BYTES,
):
    """Pack (index, revision, item) tuples into count- and byte-bounded radar scan chunks."""
    return _chunk_payload_items(
        pending_items,
        lambda entry: entry[2],
        max_items=max_items,
        max_bytes=max_bytes,
        envelope_bytes=_RADAR_SCAN_ENVELOPE_BYTES,
    )


def mail_date(value):
    try:
        dt = datetime.fromisoformat(value)
        return (
            dt.replace(tzinfo=timezone.utc)
            if not dt.tzinfo
            else dt.astimezone(timezone.utc)
        )
    except (TypeError, ValueError, OverflowError):
        return None


def repair_dates(home):
    """Update only timestamps for existing registry entries without reingestion."""
    state = home / "state"
    atlas_db = state / "atlas.sqlite"
    if not atlas_db.is_file() or "NULL AS date" in columns("emails"):
        print("Corrected email dates", 0)
        return
    dates = sql(
        "SELECT json_build_array(id,date) FROM memory_emails WHERE date IS NOT NULL"
    )
    with closing(sqlite3.connect(atlas_db, timeout=15)) as db:
        for start in range(0, len(dates), 1000):
            changes = []
            for line in dates[start : start + 1000]:
                mid, raw = json.loads(line)
                dt = mail_date(raw)
                if dt:
                    changes.append((dt.isoformat(), str(mid), dt.isoformat()))
            with db:
                db.executemany(
                    "UPDATE sources SET occurred_at=? WHERE category='emails' AND id=? AND occurred_at<>?",
                    changes,
                )
        print("Corrected email dates", db.total_changes)
        if (state / "radar.sqlite").is_file():
            db.execute("ATTACH DATABASE ? AS radar", (str(state / "radar.sqlite"),))
            with db:
                cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
                db.execute(
                    """DELETE FROM radar.radar_evidence WHERE category='emails'
                  AND subscription_id IS NULL AND item_id IN
                    (SELECT id FROM radar.radar_items WHERE status='needs_review')
                  AND EXISTS (SELECT 1 FROM sources WHERE category='emails'
                    AND id=radar_evidence.source_id AND occurred_at<?)""",
                    (cutoff,),
                )
                db.execute("""DELETE FROM radar.radar_items WHERE status='needs_review'
                  AND NOT EXISTS(SELECT 1 FROM radar.radar_evidence WHERE item_id=radar_items.id)""")


def clean(value):
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", value)


def normalize(row, ref):
    cat, mid = ref["category"], ref["id"]
    meta = row["meta"]
    body = clean(row["body"] or "")
    title = meta.get("subject") or meta.get("title") or body.strip().partition("\n")[0]
    item = dict(
        **ref,
        title=(clean(title).strip() or f"{cat} {mid}")[:160],
        text=body,
        url=f"/memories/{cat}/{mid}",
    )
    source = dict(
        {**item, "text": body[:420]},
        people=names(meta.get("enrichment_people") or meta.get("sender")),
        projects=names(meta.get("project") or meta.get("enrichment_project")),
    )
    if meta["created_at"]:
        source["occurred_at"] = meta["created_at"]
    # Keep transport and provenance fields out of the Atlas payload.
    if cat == "emails":
        for key in ("sender", "receiver", "account", "folder", "thread_id", "references_ids",
                    "in_reply_to", "message_id"):
            if meta.get(key):
                item[key] = clean(str(meta[key])).strip()[:500]
        if dt := mail_date(meta.get("date")):
            source["occurred_at"] = item["occurred_at"] = dt.isoformat()
    elif cat == "code":
        item["source_type"] = meta.get("type")
        if dt := mail_date(meta.get("github_updated_at")):
            item["occurred_at"] = dt.isoformat()
    return source, item


def history(home, size):
    # Host-local import uses the same SQLite writer under the pump lock.
    sys.path.insert(0, str(ROOT.parent / "agent-gateway"))
    import atlas

    total = 0
    pending = {
        cat
        for cat in sql(
            "SELECT DISTINCT category FROM hub_pending "
            "WHERE historical AND attempts = 0 AND due <= now()"
        )
        if cat in CATEGORIES
    }
    for cat in CATEGORIES:
        if cat not in pending:
            continue
        rows = sql(f"""SELECT json_build_object('revision',p.revision,'id',t.id,
            'body',left(t.document,420),'meta',
            (SELECT row_to_json(m) FROM (SELECT {columns(cat)}) m))
            FROM hub_pending p LEFT JOIN memory_{cat} t ON t.id=p.source_id
            WHERE p.category='{cat}' AND p.historical AND p.attempts=0 AND p.due<=now()
            ORDER BY p.revision LIMIT {size}""")
        items, revisions, inactive = [], [], []
        for line in rows:
            row = json.loads(line)
            if row["id"] is None or row["meta"]["lifecycle_status"] not in (
                None,
                "active",
            ):
                inactive.append(str(int(row["revision"])))
                continue
            ref = dict(category=cat, id=str(row["id"]))
            items.append(normalize(row, ref)[0])
            revisions.append(str(int(row["revision"])))
        if inactive:
            sql(
                "UPDATE hub_pending SET attempts=1 WHERE historical AND revision IN ("
                + ",".join(inactive)
                + ")"
            )
        if items:
            try:
                atlas.ingest_batch(home / "state/atlas.sqlite", "operator", items)
            except (ValueError, OverflowError, sqlite3.Error, OSError):
                # Skip the batch path on retries, preserving history-only delivery.
                sql(
                    "UPDATE hub_pending SET attempts=1 WHERE historical AND revision IN ("
                    + ",".join(revisions)
                    + ")"
                )
                print("Batch deferred for individual delivery", file=sys.stderr)
                continue
            sql(
                "DELETE FROM hub_pending WHERE historical AND revision IN ("
                + ",".join(revisions)
                + ")"
            )
            total += len(items)
    return total


def _prefetch_rows(ids_by_cat):
    prefetched = {}
    if not ids_by_cat:
        return prefetched
    if len(ids_by_cat) > 1:
        union_parts = []
        for cat, mids in ids_by_cat.items():
            id_list = ",".join(str(mid) for mid in sorted(mids))
            union_parts.append(
                f"SELECT json_build_object('category','{cat}','id',t.id,"
                f"'body',left(document,6000),'meta',"
                f"(SELECT row_to_json(m) FROM (SELECT {columns(cat)}) m)) "
                f"FROM memory_{cat} t WHERE id IN ({id_list})"
            )
        try:
            fetched = sql(" UNION ALL ".join(union_parts) + ";")
            by_cat = {cat: {} for cat in ids_by_cat}
            for line in fetched:
                data = json.loads(line)
                cat = data.pop("category")
                if cat in by_cat:
                    by_cat[cat][int(data["id"])] = data
            return by_cat
        except (ValueError, KeyError, TypeError, subprocess.SubprocessError, OSError):
            pass
    for cat, mids in ids_by_cat.items():
        id_list = ",".join(str(mid) for mid in sorted(mids))
        try:
            fetched = sql(
                f"""SELECT json_build_object('id',t.id,'body',left(document,6000),'meta',
                (SELECT row_to_json(m) FROM (SELECT {columns(cat)}) m))
                FROM memory_{cat} t WHERE id IN ({id_list});"""
            )
            cat_rows = {}
            for line in fetched:
                data = json.loads(line)
                cat_rows[int(data["id"])] = data
            prefetched[cat] = cat_rows
        except (ValueError, KeyError, TypeError, subprocess.SubprocessError, OSError):
            pass
    return prefetched


def process(limit):
    rows = sql(f"""SELECT row_to_json(p) FROM hub_pending p
        WHERE due<=now() ORDER BY due,revision LIMIT {limit}""")
    events = [json.loads(line) for line in rows]
    if not events:
        return {"processed": 0, "failed": 0}
    ids_by_cat = {}
    for event in events:
        cat = event.get("category")
        if cat not in CATEGORIES:
            continue
        try:
            mid = int(event["source_id"])
        except (KeyError, TypeError, ValueError):
            continue
        ids_by_cat.setdefault(cat, set()).add(mid)

    prefetched = _prefetch_rows(ids_by_cat)

    delivery_errors = _DELIVERY_ERRORS + (HubError,)
    outcomes = [None] * len(events)
    pending_forgets = []
    pending_ingests = []
    pending_radar = []

    for idx, event in enumerate(events):
        cat = event.get("category")
        if cat not in CATEGORIES:
            outcomes[idx] = "failed"
            continue
        try:
            mid = int(event["source_id"])
        except (KeyError, TypeError, ValueError):
            outcomes[idx] = "failed"
            continue
        ref = dict(category=cat, id=str(mid))
        if cat in prefetched:
            row = prefetched[cat].get(mid)
        else:
            try:
                fetched = sql(
                    f"""SELECT json_build_object('body',left(document,6000),'meta',
                    (SELECT row_to_json(m) FROM (SELECT {columns(cat)}) m))
                    FROM memory_{cat} t WHERE id={mid};"""
                )
                row = json.loads(fetched[0]) if fetched else None
            except delivery_errors:
                outcomes[idx] = "failed"
                continue
        if not row or row["meta"]["lifecycle_status"] not in (None, "active"):
            pending_forgets.append((idx, ref))
            continue
        try:
            source, item = normalize(row, ref)
        except delivery_errors:
            outcomes[idx] = "failed"
            continue
        radar_item = None
        if _should_radar_scan(event, row, cat):
            if "revision" in event:
                item["source_revision"] = int(event["revision"])
            radar_item = item
        pending_ingests.append((idx, source, radar_item))

    def _run_radar_forget(entry):
        idx, ref = entry
        try:
            call("radar", "forget", **ref)
        except delivery_errors:
            return idx, ref, False
        return idx, ref, True

    pending_atlas_forgets = []
    if pending_forgets:
        if len(pending_forgets) == 1:
            idx, ref, ok = _run_radar_forget(pending_forgets[0])
            if ok:
                pending_atlas_forgets.append((idx, ref))
            else:
                outcomes[idx] = "failed"
        else:
            workers = min(MAX_WORKERS, len(pending_forgets))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for idx, ref, ok in pool.map(_run_radar_forget, pending_forgets):
                    if ok:
                        pending_atlas_forgets.append((idx, ref))
                    else:
                        outcomes[idx] = "failed"

    if pending_atlas_forgets:
        for chunk in _chunk_atlas_forgets(pending_atlas_forgets):
            if len(chunk) == 1:
                idx, ref = chunk[0]
                try:
                    call("atlas", "forget", **ref)
                except delivery_errors:
                    outcomes[idx] = "failed"
                else:
                    outcomes[idx] = "succeeded"
                continue
            try:
                call("atlas", "forget", items=[ref for _, ref in chunk])
            except delivery_errors:
                for idx, ref in chunk:
                    try:
                        call("atlas", "forget", **ref)
                    except delivery_errors:
                        outcomes[idx] = "failed"
                    else:
                        outcomes[idx] = "succeeded"
            else:
                for idx, _ref in chunk:
                    outcomes[idx] = "succeeded"

    def _record_ingest_ok(idx, radar_item):
        if radar_item is not None:
            pending_radar.append((idx, int(events[idx]["revision"]), radar_item))
        else:
            outcomes[idx] = "succeeded"

    if pending_ingests:
        for chunk in _chunk_atlas_items(pending_ingests):
            if len(chunk) == 1:
                idx, source, radar_item = chunk[0]
                try:
                    call("atlas", "ingest", **source)
                except delivery_errors:
                    outcomes[idx] = "failed"
                else:
                    _record_ingest_ok(idx, radar_item)
                continue
            try:
                call("atlas", "ingest", items=[source for _, source, _ in chunk])
            except delivery_errors:
                for idx, source, radar_item in chunk:
                    try:
                        call("atlas", "ingest", **source)
                    except delivery_errors:
                        outcomes[idx] = "failed"
                    else:
                        _record_ingest_ok(idx, radar_item)
            else:
                for idx, _source, radar_item in chunk:
                    _record_ingest_ok(idx, radar_item)

    if pending_radar:
        chunks = _chunk_radar_items(pending_radar)
        for chunk in chunks:
            try:
                call("radar", "scan", items=[item for _, _, item in chunk])
            except delivery_errors:
                if len(chunk) == 1:
                    outcomes[chunk[0][0]] = "failed"
                    continue
                for idx, _rev, item in chunk:
                    try:
                        call("radar", "scan", items=[item])
                    except delivery_errors:
                        outcomes[idx] = "failed"
                    else:
                        outcomes[idx] = "succeeded"
            else:
                for idx, _rev, _item in chunk:
                    outcomes[idx] = "succeeded"

    succeeded = [
        str(int(events[idx]["revision"]))
        for idx, status in enumerate(outcomes)
        if status == "succeeded"
    ]
    failed_revs = [
        str(int(events[idx]["revision"]))
        for idx, status in enumerate(outcomes)
        if status == "failed"
    ]

    updates = []
    if succeeded:
        updates.append(
            "DELETE FROM hub_pending WHERE revision IN ("
            + ",".join(succeeded)
            + ")"
        )
    if failed_revs:
        updates.append(
            "UPDATE hub_pending SET attempts=attempts+1, "
            "due=now()+interval '1 minute' * (1 << least(attempts,10)) "
            "WHERE revision IN ("
            + ",".join(failed_revs)
            + ")"
        )
    if updates:
        sql(";\n".join(updates))
    return {"processed": len(events), "failed": len(failed_revs)}


def research():
    due = call("radar", "research")["due"][:10]
    if not due:
        return 0

    def _run_monitor(monitor):
        try:
            response = call("knowledge", "search", query=monitor["query"], limit=10)
            if response.get("partial"):
                return 0
            items = [
                dict(
                    category=r["category"],
                    id=str(r["id"]),
                    title=clean(r["summary"]).strip()[:120] or r["category"],
                    text=clean(r["summary"]),
                    historical=True,
                    url=f"/memories/{r['category']}/{r['id']}",
                )
                for r in response["results"]
            ]
            call("radar", "scan", items=items, subscription_id=monitor["id"])
            return 1
        except (ValueError, KeyError, HubError, subprocess.SubprocessError, OSError):
            print("Research monitor deferred", file=sys.stderr)
            return 0

    workers = min(MAX_WORKERS, len(due))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return sum(pool.map(_run_monitor, due))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--install", action="store_true")
    cli.add_argument(
        "--seed", type=int, default=0, help="Queue latest N per source for history only"
    )
    cli.add_argument("--limit", type=int, default=100)
    cli.add_argument("--history-batches", type=int, default=0)
    cli.add_argument("--repair-dates", action="store_true")
    args = cli.parse_args()
    if not 0 <= args.limit <= 10000 or args.seed < 0:
        cli.error("Invalid count")
    home = Path(os.getenv("HUB_HOME", "~/.local/share/personal-hub")).expanduser()
    with (home / ".pump.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with sql_session():
            if args.repair_dates:
                repair_dates(home)
            if args.install:
                install_outbox()
            if args.seed:
                for cat in CATEGORIES:
                    if not table_exists(f"memory_{cat}"):
                        continue
                    active = (
                        "WHERE lifecycle_status IS NULL OR lifecycle_status='active'"
                        if "t.lifecycle_status" in columns(cat)
                        else ""
                    )
                    sql(f"""INSERT INTO hub_pending(category,source_id,historical)
                        SELECT '{cat}',id,true FROM memory_{cat} {active} ORDER BY id DESC LIMIT {args.seed}
                        ON CONFLICT DO NOTHING""")
            if args.limit:
                token = os.environ.get("HUB_AGENT_TOKEN", "").strip()
                if not token:
                    operator_client = home / "clients/operator"
                    try:
                        token = operator_client.read_text().strip()
                    except OSError:
                        token = ""
                if not token:
                    print(
                        f"Missing HUB_AGENT_TOKEN and {home / 'clients/operator'}",
                        file=sys.stderr,
                    )
                    sys.exit(2)
                os.environ["HUB_AGENT_TOKEN"] = token
                os.environ["HUB_AGENT_URL"] = (
                    os.environ.get("HUB_AGENT_URL", "").strip() or _AGENT.DEFAULT_URL
                )
            if args.history_batches or args.limit:
                reconcile_triggers()
            for _ in range(args.history_batches):
                count = history(home, 1000)
                print("Indexed", count, flush=True)
                if not count:
                    break
            if args.limit:
                result = process(args.limit)
        if args.limit:
            result["monitors"] = research()
            print(json.dumps(result))
            if result["failed"]:
                sys.exit(1)


if __name__ == "__main__":
    main()
