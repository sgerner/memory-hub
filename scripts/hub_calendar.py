"""Read-only, local calendar preparation for the personal outcomes worker."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from zoneinfo import ZoneInfo

UTC = timezone.utc
DAY = timedelta(days=1)
MAX_SOURCES = 4000
MAX_ITEMS = 100
HEADER_LIMIT = 512
TEXT_LIMIT = 6000
_SQL_CHUNK = 400
_LINE_BREAKS = "\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
HEADER_FIELDS = frozenset({
    "dtstart", "dtend", "rrule", "tzid", "exdate", "sequence",
    "transp", "status", "duration", "location", "unsupported",
})
SAFE_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
INVALID = (ValueError, TypeError, KeyError, OverflowError, AttributeError, RecursionError)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:32]


def _clean(text, limit=150):
    text = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]", " ", text or "")
    text = re.sub(r"(?i)(?:https?://|www\.)\S+|\S+@\S+", "[private]", text)
    return " ".join(text.split())[:limit]


def _read(path):
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return closing(db)


def _source_count(db):
    return db.execute(
        """SELECT COUNT(*) FROM (
            SELECT 1 FROM sources
            WHERE category='calendar'
            ORDER BY occurred_at DESC, id
            LIMIT ?
        )""",
        (MAX_SOURCES + 1,),
    ).fetchone()[0]


def _decisions(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
        return []
    return db.execute(
        """SELECT source_id,title FROM records
        WHERE source_category='calendar' AND kind='decision'
        ORDER BY occurred_at DESC,id LIMIT 500"""
    ).fetchall()


def _candidates(db, now):
    low = (now - 367 * DAY).strftime("%Y-%m-%d")
    high = (now + 3 * DAY).strftime("%Y-%m-%dT%H:%M:%SZ")
    return db.execute(
        f"""WITH recent AS (
            SELECT rowid, id, title, text, occurred_at
            FROM sources
            WHERE category='calendar'
            ORDER BY occurred_at DESC, id
            LIMIT ?
        )
        SELECT
            rowid,
            id,
            title,
            substr(text, 1, {HEADER_LIMIT}),
            length(substr(text, 1, {HEADER_LIMIT + 1})) > {HEADER_LIMIT},
            substr(text, 1, {TEXT_LIMIT}) LIKE '%rrule:%',
            occurred_at
        FROM recent
        WHERE (
            occurred_at IS NULL
            OR occurred_at = ''
            OR occurred_at NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
            OR (occurred_at >= ? AND occurred_at <= ?)
            OR id IS NULL
            OR typeof(id) != 'text'
            OR length(id) NOT BETWEEN 1 AND 128
            OR id GLOB '*[^A-Za-z0-9_.-]*'
            OR substr(text, 1, {TEXT_LIMIT}) LIKE '%rrule:%'
        )""",
        (MAX_SOURCES, low, high),
    ).fetchall()


def _full_texts(db, rowids):
    texts = {}
    unique = list(dict.fromkeys(rowids))
    for offset in range(0, len(unique), _SQL_CHUNK):
        chunk = unique[offset:offset + _SQL_CHUNK]
        marks = ",".join("?" * len(chunk))
        for rowid, text in db.execute(
            f"SELECT rowid, substr(text, 1, {TEXT_LIMIT}) FROM sources WHERE rowid IN ({marks})",
            chunk,
        ):
            texts[rowid] = text
    return texts


def _history(db, upcoming, now, local):
    titles = list(dict.fromkeys(
        event["title"] for event in upcoming
        if "[private]" not in event["title"] and event["title"].casefold() != "untitled"
    ))
    if not titles:
        return {}
    marks = ",".join("?" * len(titles))
    rows = db.execute(
        f"""WITH recent AS (
            SELECT rowid, id, title, text, occurred_at
            FROM sources
            WHERE category='calendar'
            ORDER BY occurred_at DESC, id
            LIMIT ?
        )
        SELECT
            rowid,
            id,
            title,
            substr(text, 1, {HEADER_LIMIT}),
            length(substr(text, 1, {HEADER_LIMIT + 1})) > {HEADER_LIMIT},
            substr(text, 1, {TEXT_LIMIT}) LIKE '%rrule:%',
            occurred_at
        FROM recent
        WHERE trim(title) COLLATE NOCASE IN ({marks})
        ORDER BY occurred_at DESC, id""",
        (MAX_SOURCES, *titles),
    ).fetchall()
    resolved = set()
    parsed = []
    fallback_rowids = []
    for rowid, sid, title, head, truncated, has_rrule, occurred in rows:
        key = _clean(title).casefold()
        if key in resolved:
            continue
        try:
            if not SAFE_ID.fullmatch(sid):
                raise ValueError
            data = _fields(head, occurred, truncated=bool(truncated), has_rrule=bool(has_rrule))
        except INVALID:
            continue
        ref = "calendar:" + sid
        if data is None:
            parsed.append((key, ref, None, rowid, occurred))
            fallback_rowids.append(rowid)
        else:
            parsed.append((key, ref, data, rowid, occurred))
            try:
                start = _date(data["dtstart"], UTC)
                if start < now and not data.get("rrule") and data.get("status") != "CANCELLED":
                    resolved.add(key)
            except INVALID:
                pass
    full_texts = _full_texts(db, fallback_rowids) if fallback_rowids else {}
    history = {}
    for key, ref, data, rowid, occurred in parsed:
        if key in history:
            continue
        try:
            if data is None:
                data = _fields(full_texts[rowid], occurred)
            start = _date(data["dtstart"], UTC)
            if start < now and not data.get("rrule") and data.get("status") != "CANCELLED":
                history[key] = (ref, start.astimezone(local).date().isoformat())
        except INVALID:
            continue
    return history


def _collect_atlas(path, now, local):
    if not path.exists():
        return 0, [], {}, [], 0
    with _read(path) as db:
        source_count = _source_count(db)
        if not source_count:
            return 0, [], {}, [], 0
        decisions = _decisions(db)
        candidates = _candidates(db, now)
        events = []
        invalid = 0
        pending = []
        fallback_rowids = []
        for rowid, sid, title, head, truncated, has_rrule, occurred in candidates:
            try:
                if not SAFE_ID.fullmatch(sid):
                    raise ValueError
                data = _fields(head, occurred, truncated=bool(truncated), has_rrule=bool(has_rrule))
                if data is None:
                    pending.append((rowid, sid, title, occurred))
                    fallback_rowids.append(rowid)
                    continue
                _date(data["dtstart"], UTC)
                events.extend(list(_events("calendar:" + sid, title, data, now, local)))
            except INVALID:
                invalid += 1
        if fallback_rowids:
            full_texts = _full_texts(db, fallback_rowids)
            for rowid, sid, title, occurred in pending:
                try:
                    data = _fields(full_texts[rowid], occurred)
                    _date(data["dtstart"], UTC)
                    events.extend(list(_events("calendar:" + sid, title, data, now, local)))
                except INVALID:
                    invalid += 1
        events.sort(key=lambda event: (event["start"], event["key"]))
        history = _history(db, events[:MAX_ITEMS], now, local) if events else {}
        return source_count, events, history, decisions, invalid


def _context(path, decisions):
    links = {}
    for sid, title in decisions:
        ref = f"calendar:{sid}"
        links.setdefault(ref, []).append((ref, "Decision", _clean(title)))
    if not path.exists():
        return links
    with _read(path) as db:
        rows = db.execute("""SELECT id,kind,title,status,evidence_json FROM work_items
            WHERE status NOT IN ('cancelled','canceled','archived','rejected')
            ORDER BY updated_at DESC,id LIMIT 500""")
        for wid, kind, title, status, evidence in rows:
            if not SAFE_ID.fullmatch(wid):
                continue
            done = status in ("done", "complete", "completed", "closed", "accepted", "decided")
            if done and kind != "decision":
                continue
            for ref in json.loads(evidence):
                if isinstance(ref, dict):
                    ref = f"{ref.get('category')}:{ref.get('id')}"
                if isinstance(ref, str) and ref.startswith(("calendar:", "emails:")):
                    links.setdefault(ref, []).append((f"work:{wid}", "Decision" if done else "Open work",
                                                      _clean(title)))
    return links


def _fields(text, occurred, *, truncated=False, has_rrule=None):
    # Imported metadata precedes free text. Never parse an event description
    # as scheduling instructions. Manual Atlas records can use occurred_at.
    values = {}
    complete = not truncated
    for raw_line in text.splitlines(keepends=True):
        line = raw_line.rstrip(_LINE_BREAKS)
        has_eol = len(line) < len(raw_line)
        name, sep, value = line.partition(":")
        name = name.lower()
        if not sep or name not in HEADER_FIELDS:
            if sep or has_eol or not any(field.startswith(name) for field in HEADER_FIELDS):
                complete = True
            break
        if name in values:
            raise ValueError
        values[name] = value.strip()
        if name == "location":
            if has_eol or not truncated:
                complete = True
            break
    if not complete:
        return None
    if "rrule" not in values:
        if re.search(r"(?im)^rrule:", text):
            # Old exports could place the rule after arbitrary description text.
            raise ValueError
        if truncated and (has_rrule is None or has_rrule):
            return None
    values.setdefault("dtstart", occurred)
    return values


def _date(value, zone):
    value = value.strip()
    if re.fullmatch(r"\d{8}(?:T\d{6}Z?)?", value):
        fmt = "%Y%m%d" if len(value) == 8 else "%Y%m%dT%H%M%S"
        dt = datetime.strptime(value.removesuffix("Z"), fmt)
        if value.endswith("Z"):
            dt = dt.replace(tzinfo=UTC)
    else:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=zone)


def _starts(start, rule, now):
    """Seek directly to the relevant day/week, even for old series."""
    if not rule:
        yield start
        return
    parts = dict(field.split("=", 1) for field in rule.upper().split(";"))
    if set(parts) - {"FREQ", "BYDAY", "INTERVAL", "COUNT", "UNTIL", "WKST"}:
        raise ValueError
    weekly = parts["FREQ"] == "WEEKLY"
    if not weekly and (parts["FREQ"] != "DAILY" or "BYDAY" in parts):
        raise ValueError
    interval = int(parts.get("INTERVAL", "1"))
    count = int(parts.get("COUNT", "100000000"))
    if not 1 <= interval <= 365 or count <= 0 or parts.get("WKST", "MO") != "MO":
        raise ValueError
    until = _date(parts["UNTIL"], start.tzinfo) if "UNTIL" in parts else None
    days = [start.weekday()] if weekly else [0]
    if "BYDAY" in parts:
        names = "MO TU WE TH FR SA SU".split()
        days = sorted({names.index(d) for d in parts["BYDAY"].split(",")})
        if start.weekday() not in days:
            raise ValueError
    base = start - (start.weekday() * DAY if weekly else timedelta())
    step = interval * (7 if weekly else 1)
    first = max(0, (now.astimezone(start.tzinfo).date() - base.date()).days // step - 1)
    offset = days.index(start.weekday()) if weekly else 0
    for period in range(first, first + 6):
        for index, day in enumerate(days):
            current = base + (period * step + day) * DAY
            if period * len(days) + index - offset >= count or (until and current > until):
                return
            if current >= start:
                yield current


def _events(ref, title, data, now, local):
    if data.get("status", "").upper() == "CANCELLED":
        return
    if data.get("unsupported"):
        raise ValueError
    raw = data["dtstart"]
    all_day = bool(re.fullmatch(r"\d{4}-?\d\d-?\d\d", raw))
    zone = ZoneInfo(data["tzid"]) if data.get("tzid") else (local if all_day else UTC)
    start = _date(raw, zone)
    if data.get("tzid"):
        start = start.astimezone(zone)
    duration = DAY if all_day else timedelta()
    if data.get("dtend"):
        duration = _date(data["dtend"], zone).astimezone(start.tzinfo) - start
        if duration <= timedelta():
            raise ValueError
    elif data.get("duration"):
        duration = timedelta(seconds=int(data["duration"]))
    rule = data.get("rrule", "")
    if duration < timedelta() or duration > (DAY if rule else 366 * DAY):
        raise ValueError
    excluded = {_date(v, start.tzinfo) for v in data.get("exdate", "").split(",") if v}
    title = _clean(title) or "Untitled event"
    for occurrence in _starts(start, rule, now):
        when = occurrence.astimezone(UTC)
        end = (occurrence + duration).astimezone(UTC)
        if max(when, end) <= now or when >= now + 2 * DAY or occurrence in excluded:
            continue
        yield dict(ref=ref, title=title, start=when, end=end, all_day=all_day,
                   sequence=int(data.get("sequence", 0)), location=_clean(data.get("location")),
                   busy=(ref.startswith("calendar:") and not all_day and end > when
                         and data.get("transp", "").upper() != "TRANSPARENT"),
                   key=_digest([data.get("uid", ref), when.isoformat() if rule else "single"]))


def _mail(sql):
    if sql is None:
        return []
    columns = sql("""SELECT attname FROM pg_attribute WHERE attrelid=to_regclass('memory_emails')
        AND NOT attisdropped AND attname IN ('calendar_invite','lifecycle_status')""")
    if "calendar_invite" not in columns:
        return []
    active = "AND (lifecycle_status IS NULL OR lifecycle_status='active')" if "lifecycle_status" in columns else ""
    # Invitations are only hints. Read no bodies, attachments or addresses.
    return sql(f"""SELECT json_build_array(id,left(calendar_invite,2049))
        FROM memory_emails WHERE calendar_invite IS NOT NULL {active}
        ORDER BY id DESC LIMIT 501""")


def _item(event, clashes, history, links, local):
    when = event["start"].astimezone(local)
    stamp = when.strftime("%a %b %d, all day" if event["all_day"] else "%a %b %d, %H:%M %Z")
    mail = event["ref"].startswith("emails:")
    heading = "Unconfirmed invitation" if mail else "Prepare for event"
    reason = "Review the agenda and related work."
    step = "Confirm the desired outcome and bring any open questions."
    if event["sequence"] > 0:
        reason = "Updated event. Check the latest time and location."
    if clashes:
        heading = "Calendar overlap"
        reason = "Overlaps another timed event." if len(clashes) == 1 else f"Overlaps {len(clashes)} other events."
        step = "Compare the times and decide which commitment to move."
    if mail:
        reason = "Email only. Attendance and conflicts are unknown."
        if event["sequence"] > 0:
            reason += " Check the updated invitation."
        step = "Check the original invitation and your calendar before making plans."
    evidence = [event["ref"]]
    lines = [event["title"], stamp]
    if event["end"] > event["start"] and not event["all_day"]:
        lines[-1] += event["end"].astimezone(local).strftime(" to %b %d, %H:%M %Z")
    if event["location"]:
        lines.append("Location — " + event["location"])
    if mail:
        lines.append("Unconfirmed invitation from email. Calendar availability is unknown.")
    if event["sequence"] > 0:
        lines.append(f"Organizer revision {event['sequence']}. Verify changes in the original.")
    for other in clashes[:4]:
        evidence.append(other["ref"])
        time = other["start"].astimezone(local).strftime("%b %d %H:%M")
        lines.append(f"Overlap — {time} {other['title']} [{other['ref']}]")
    prior = history.get(event["title"].casefold())
    refs = [event["ref"]]
    if (prior and prior[0] != event["ref"] and "[private]" not in event["title"]
            and event["title"].casefold() != "untitled"):
        ref, date = prior
        refs.append(ref)
        evidence.append(ref)
        lines.append(f"Previous event with this title — {date} [{ref}]")
    for ref in refs:
        for pointer, label, title in links.get(ref, [])[:3]:
            evidence.append(pointer)
            lines.append(f"{label} — {title} [{pointer}]")
    lines.append("What needs a decision, and who will take the next step?")
    body = dict(key=event["key"], title=f"{heading} · {stamp}", reason=reason,
                priority=4 if clashes else (2 if mail or event["all_day"] else 3),
                next_step=step, prepared="\n".join(lines)[:4000],
                evidence=list(dict.fromkeys(evidence)), expires=int(event["end"].timestamp()))
    return dict(body, revision=_digest(body))


def collect(home: Path, *, now: datetime, sql=None):
    """Build one private, bounded publish snapshot without changing any source."""
    if now.tzinfo is None:
        raise ValueError("An aware timestamp is required")
    now = now.astimezone(UTC)
    state = Path(home) / "state"
    metrics = dict(sources=0, invitations=0, invalid=0, upcoming=0, conflicts=0, limited=0)

    def snapshot(status, reason, items=None):
        return dict(feed="calendar", state=status, reason=reason, metrics=metrics, items=items or [])

    try:
        local = ZoneInfo(os.getenv("HUB_CALENDAR_TZ") or "America/Phoenix")
        source_count, events, history, decisions, invalid = _collect_atlas(state / "atlas.sqlite", now, local)
    except (OSError, sqlite3.Error, *INVALID):
        return snapshot("offline", "Calendar storage or time zone unavailable.")
    metrics["sources"] = source_count
    metrics["limited"] = int(source_count > MAX_SOURCES)
    metrics["invalid"] = invalid
    if not source_count:
        try:
            invites = _mail(sql)
        except (OSError, subprocess.SubprocessError, RuntimeError, *INVALID):
            return snapshot("offline", "No calendar source. Invitation lookup unavailable.")
        if not invites:
            return snapshot("unconfigured", "No calendar source. Import an ICS export with hub-sync.py.")
        metrics.update(invitations=len(invites), limited=int(len(invites) > 500))
        latest = {}
        for line in invites[:500]:
            try:
                mid, raw = json.loads(line)
                data = json.loads(raw)
                if not re.fullmatch("[1-9][0-9]{0,19}", str(mid)) or not SAFE_ID.fullmatch(data["uid"]):
                    raise ValueError
                rank = (int(data.get("sequence", 0)), int(mid))
                if data["uid"] not in latest or rank > latest[data["uid"]][0]:
                    latest[data["uid"]] = (rank, f"emails:{mid}", data)
            except INVALID:
                metrics["invalid"] += 1
        for _, ref, data in latest.values():
            try:
                events.extend(list(_events(ref, data.get("summary"), data, now, local)))
            except INVALID:
                metrics["invalid"] += 1
    try:
        links = _context(state / "work.sqlite", decisions) if events else {}
    except (OSError, sqlite3.Error, *INVALID):
        links = {}
        metrics["invalid"] += 1
    events.sort(key=lambda event: (event["start"], event["key"]))
    metrics.update(upcoming=len(events), limited=int(metrics["limited"] or len(events) > MAX_ITEMS))
    items = []
    for event in events[:MAX_ITEMS]:
        clashes = [other for other in events if other is not event and other["busy"]
                   and other["start"] < event["end"] and event["start"] < other["end"]] if event["busy"] else []
        metrics["conflicts"] += int(bool(clashes))
        items.append(_item(event, clashes, history, links, local))
    if not source_count:
        # Bound stale hints if the next refresh fails. Never infer a commitment.
        for item in items:
            item["expires"] = min(item["expires"], int(now.timestamp()) + 3600)
        if metrics["invalid"] or metrics["limited"]:
            return snapshot("partial", "No calendar source. Incomplete email invitation scan. Attendance and conflicts are unknown.", items)
        return snapshot("ok", "No calendar source. Indexed invitations only. Attendance and conflicts are unknown.", items)
    if metrics["invalid"] or metrics["limited"]:
        return snapshot("partial", "Some calendar entries or related records could not be checked.", items)
    return snapshot("ok", "Next 48 hours from the local Atlas calendar snapshot.", items)
