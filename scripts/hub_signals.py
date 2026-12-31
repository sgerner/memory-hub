"""Read-only, host-local evidence for decision, opportunity and date reviews."""

from collections import deque
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import re
import sqlite3
import subprocess
from typing import NamedTuple


UTC = timezone.utc
FRESH = timedelta(days=14)
LOOKBACK = timedelta(days=180)
ATLAS_LIMIT = 20000
INDEX_LIMIT = 1000
CATEGORIES = ("agent", "obsidian", "documents", "emails", "calendar", "contacts", "code")
# Everything else, including custom categories, holds notes: they stay relevant
# for longer and may state dates or blockers.
SHORT_LIVED = ("emails", "calendar", "contacts", "code")
FEEDS = {
    "decision": "decisions", "change": "decisions", "opportunity": "opportunities",
    "deadline": "renewals", "renewal": "renewals",
}
SAFE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
SECRET = re.compile(r"password|private key|api[_ -]?key|bearer\s|access[_ -]?token|https?://\S+\?", re.I)
REPLY = re.compile(r"^(?:on .+ wrote:|--+$|[- ]*(?:original|forwarded) message|begin forwarded|from:)", re.I)
CHANGED = re.compile(
    r"\b(?:changed|revised|approved|rejected|cancelled|canceled|replaced|superseded|"
    r"reversed|switched|moved|delayed|decided|deprecated|removed|instead|no longer|now)\b", re.I,
)
AVAILABLE = re.compile(
    r"\b(?:now supports?|now available|generally available|released|launched|shipped|"
    r"unblocked|enabled|restored|resolved|approved|went live|is available)\b", re.I,
)
NEGATED = re.compile(r"\b(?:if|not|never|no longer|isn['’]t|planned|expected|might|will be|may be|unavailable|withdrawn)\b|\?", re.I)
PARKED = re.compile(
    r"\b(?:(?:parked|paused|deferred|on hold)\b.{0,90}?\b(?:until|pending)|"
    r"blocked (?:on|by)|waiting for)\s+(?:the )?([\w .+/-]{4,90})", re.I,
)
PARKED_SPLIT = re.compile(r"\b(?:is|becomes|gets|ships|launches)\b|[.] ", re.I)
DATE_CUE = re.compile(
    r"\b(renews?|renewal(?: date)?|expires?|expiration date|expiry|deadline|payment due|due date)"
    r"\s*(?:is\s+)?(?:on\s+|by\s+|:\s*)?(\d{4}-\d{2}-\d{2})\b", re.I,
)
CLOSED = re.compile(r"\b(?:cancell?ed|paid|resolved|completed|declined|do not renew|already renewed)\b", re.I)


class Source(NamedTuple):
    ref: str
    at: datetime
    title: str
    lines: tuple
    projects: tuple = ()
    previous: str = ""
    before_ref: str = ""
    decision: str = ""
    blob: str = ""


def _clean(value):
    return " ".join(CONTROL.sub(" ", str(value or "")).split())


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:32]


def _time(value):
    if re.fullmatch(r"[0-9]{1,12}(?:\.\d+)?", str(value)):
        return datetime.fromtimestamp(float(value), UTC)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _lines(category, text):
    if category == "emails" and text.startswith("Subject:"):
        text = text.partition("\nBody:\n")[2]
    fenced = False
    for raw in text.splitlines():
        line = _clean(raw)
        if line.startswith(("```", "~~~")):
            fenced = not fenced
        if category == "emails" and REPLY.match(line):
            break
        if (fenced or not line or len(line) > 600 or line.startswith((">", "Title:", "# Example"))
                or SECRET.search(line) or re.match(r"^(?:Example|Template|Sample):", line, re.I)):
            continue
        yield line


def _atlas(path, now, gaps, categories):
    sources, changes = {}, []
    # Use the existing schema without initializing, repairing or migrating a store.
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("BEGIN")
        pending = []
        for category in categories:
            horizon = FRESH if category in SHORT_LIVED else LOOKBACK
            rows = db.execute("""
                SELECT s.id,s.occurred_at,s.title,substr(s.text,1,5000)
                FROM sources s WHERE s.category=? AND s.occurred_at>=? AND s.occurred_at<=?
                  AND (s.category!='code' OR s.title LIKE 'Title: Issue #%'
                       OR s.title LIKE 'Title: Pull Request #%' OR s.title LIKE 'Issue #%'
                       OR s.title LIKE 'Pull Request #%')
                ORDER BY s.occurred_at DESC,s.id LIMIT ?
            """, (category, (now-horizon).isoformat(), now.isoformat(), ATLAS_LIMIT+1))
            for idx, (sid, at, title, text) in enumerate(rows):
                if idx == ATLAS_LIMIT:
                    gaps.add(category)
                    break
                if not SAFE.fullmatch(sid) or not _clean(title) or SECRET.search(title):
                    continue
                if category == "code" and not re.match(r"^(?:Title: )?(?:Issue|Pull Request) #\d+", title):
                    continue  # A file excerpt alone proves neither its identity nor its contents.
                pending.append((category, sid, at, title, text))
        projects_by_key = {}
        keys = list(dict.fromkeys((category, sid) for category, sid, *_ in pending))
        for start in range(0, len(keys), 400):
            chunk = keys[start:start+400]
            marks = ",".join("(?,?)" for _ in chunk)
            flat = [part for pair in chunk for part in pair]
            for category, sid, name in db.execute(f"""
                SELECT l.category,l.source_id,e.name
                FROM source_entities l JOIN entities e ON e.id=l.entity_id
                WHERE (l.category,l.source_id) IN (VALUES {marks}) AND l.type='project'
                ORDER BY l.category,l.source_id,l.entity_id
            """, flat):
                projects_by_key.setdefault((category, sid), []).append(name)
        for category, sid, at, title, text in pending:
            ref = f"{category}:{sid}"
            sources[ref] = Source(ref, _time(at), _clean(title)[:180],
                                  tuple(_lines(category, text)),
                                  tuple(projects_by_key.get((category, sid), ())))
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='chronicle_assertions'").fetchone():
            return sources, changes
        rows = db.execute("""
            SELECT a.fact_id,a.subject,a.predicate,a.text,b.text,a.valid_from,
                   cur.source_category,cur.source_id,prev.source_category,prev.source_id,a.kind
            FROM chronicle_assertions a
            JOIN chronicle_assertions b ON a.supersedes=b.assertion_id AND a.fact_id=b.fact_id
            JOIN records cur ON cur.id=a.assertion_id JOIN records prev ON prev.id=b.assertion_id
            JOIN sources s ON s.category=cur.source_category AND s.id=cur.source_id
            JOIN sources p ON p.category=prev.source_category AND p.id=prev.source_id
            WHERE a.valid_from>=? AND a.valid_from<=? AND a.recorded_at<=?
              AND (a.valid_to IS NULL OR a.valid_to>?) AND a.value_json!=b.value_json
            ORDER BY a.valid_from DESC,a.seq DESC LIMIT ?
        """, ((now-FRESH).isoformat(), now.isoformat(), now.isoformat(), now.isoformat(), ATLAS_LIMIT+1))
        for idx, (fid, subject, prop, value, before, at, cat, sid, old_cat, old_sid, kind) in enumerate(rows):
            if idx == ATLAS_LIMIT:
                gaps.add("chronicle")
                break
            if (cat not in categories or old_cat not in categories or not SAFE.fullmatch(sid)
                    or not SAFE.fullmatch(old_sid) or SECRET.search(f"{subject} {prop} {value} {before}")):
                continue
            ref = f"{cat}:{sid}"
            projects = sources[ref].projects if ref in sources else ()
            changes.append(Source(ref, _time(at), _clean(f"{subject or ''} {prop}")[:180],
                                  (_clean(value)[:350],), projects, _clean(before)[:350],
                                  f"{old_cat}:{old_sid}", fid if kind == "decision" else ""))
    return sources, changes


def _indexed(sql, category, now, sources, gaps, columns=None):
    # Neither user phrases nor metadata are interpolated into SQL. Columns
    # vary by worker generation. Never materialize embedding vectors.
    if columns is None:
        fields = set(sql(f"""SELECT attname FROM pg_attribute
            WHERE attrelid=to_regclass('memory_{category}') AND NOT attisdropped"""))
    else:
        fields = set(columns(category))
    if not fields:
        return False
    wanted = ("created_at", "mtime", "title", "project", "enrichment_project", "source",
              "repo", "path", "type", "sha", "github_updated_at")
    columns = ", ".join(key if key in fields else f"NULL AS {key}" for key in wanted)
    active = "WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')" if "lifecycle_status" in fields else ""
    # A generic updated_at bump can be re-embedding. Never use it as a change event.
    order = next((key for key in ("mtime", "created_at") if key in fields), "id")
    rows = sql(f"""SELECT row_to_json(r) FROM (
        SELECT id,left(document,16384) AS body,{columns} FROM memory_{category}
        {active} ORDER BY {order} DESC NULLS LAST,id DESC LIMIT {INDEX_LIMIT+1}) r""")
    for idx, raw in enumerate(rows):
        row = json.loads(raw)
        if not SAFE.fullmatch(str(row["id"])):
            continue
        ref = f"{category}:{row['id']}"
        at = _time(row.get("mtime") or row.get("github_updated_at") or row["created_at"])
        if idx == INDEX_LIMIT:
            if at >= now - (LOOKBACK if category == "obsidian" else FRESH):
                gaps.add(category)
            break
        prior = sources.pop(ref, None)
        horizon = LOOKBACK if category == "obsidian" else FRESH
        if not now-horizon <= at <= now:
            continue
        body = row["body"] or ""
        title = row.get("title") or body.partition("\n")[0]
        project = row.get("project") or row.get("enrichment_project")
        projects = prior.projects if prior else ()
        if project:
            projects += (project,)
        blob = ""
        if category == "code":
            if row.get("type") == "source_code":
                repo, path = row.get("repo"), row.get("path")
                if (not repo or not path or row.get("source") != "github"
                        or re.search(r"(^|/)(tests?|examples?|fixtures?|vendor|node_modules|test_|\.env)", path, re.I)):
                    continue
                title = f"{repo}/{path}"
                prefix = f"Title: File: {path} ({repo})\n\n"
                if not body.startswith(prefix):
                    continue
                body = body[len(prefix):]
                data = body.encode()
                # The GitHub worker indexes the default branch. Verify the
                # actual blob, rejecting truncated files and stale metadata.
                blob = hashlib.sha1(f"blob {len(data)}\0".encode()+data, usedforsecurity=False).hexdigest()
                if blob != row.get("sha"):
                    continue
                projects += (repo,)
            elif row.get("type") != "github_discussion":
                continue
        if _clean(title) and not SECRET.search(title):
            sources[ref] = Source(ref, at, _clean(title)[:180], tuple(_lines(category, body)),
                                  projects, blob=blob)
    return True


def _item(key, title, reason, step, prepared, refs, expires, revision, *,
          watch=None, priority=3, due_date=None):
    watch = watch or {}
    item = dict(key=_digest(key), title=_clean(title)[:300], reason=_clean(reason)[:700],
                next_step=_clean(watch.get("next_step") or step)[:700], priority=priority,
                prepared=prepared[:4000], evidence=list(dict.fromkeys(refs + watch.get("evidence", [])))[:20],
                expires=int(expires.timestamp()), revision=_digest(revision), due_date=due_date,
                watch_id=watch.get("id"), watch_version=watch.get("version"))
    if watch.get("project"):
        item["project"] = _clean(watch["project"])[:150]
    return item


class _PreparedSource(NamedTuple):
    source: Source
    at_ts: float
    category: str
    is_email: bool
    projects: frozenset
    title_cf: str
    lines_cf: tuple


def _prepare_source(source):
    category = source.ref.partition(":")[0]
    return _PreparedSource(
        source=source,
        at_ts=source.at.timestamp(),
        category=category,
        is_email=category == "emails",
        projects=frozenset(p for p in (_clean(item).casefold() for item in source.projects) if p),
        title_cf=source.title.casefold(),
        lines_cf=tuple(line.casefold() for line in source.lines),
    )


def _match_prepared(kind, query, entry):
    source = entry.source
    # A reply subject often repeats an older request verbatim.
    title_match = not entry.is_email and query in entry.title_cf
    for line, line_cf in zip(source.lines, entry.lines_cf):
        if title_match or query in line_cf:
            if kind == "decision" and not (source.previous or source.blob or CHANGED.search(line)):
                continue
            if kind == "opportunity":
                if NEGATED.search(line):
                    return False  # Do not fall back to an older claim of availability.
                if source.blob or not AVAILABLE.search(line):
                    continue
            return line
    return None


def _matches(watch, source):
    scope = watch.get("scope", "all")
    entry = _prepare_source(source)
    if scope != "all" and (scope != entry.category or
                           (source.before_ref and not source.before_ref.startswith(scope + ":"))):
        return None
    project = _clean(watch.get("project")).casefold()
    if project and project not in entry.projects:
        return None
    if entry.at_ts <= watch.get("updated", watch.get("created", 0)):
        return None
    query = _clean(watch.get("query")).casefold()
    if not query:
        return None
    return _match_prepared(watch["kind"], query, entry)


def _brief(source, line, watch=None):
    watch = watch or {}
    title = watch.get("title") or source.title
    refs = [source.ref]
    step = "Check whether this changes the current plan and record the decision."
    if source.previous:
        refs.append(source.before_ref)
        reason = f"{source.title} changed from “{source.previous}” to “{line}”."
        detail = f"Earlier evidence [{source.before_ref}]\n{source.previous}\n\nCurrent evidence [{source.ref}]\n{line}"
    elif source.blob:
        reason = f"The indexed GitHub file {source.title} matches “{_clean(watch['query'])}”."
        detail = f"Verified indexed blob {source.blob} [{source.ref}]\n{source.title}"
        step = "Review the matching file and test the affected behavior before relying on it."
    else:
        reason = f"{source.title} · {line}"
        detail = f"New evidence [{source.ref}]\n{line}"
    prepared = f"{title}\n\n{detail}\n\nReview\n{watch.get('next_step') or step}"
    return _item(watch.get("id") or "decision." + source.decision, title, reason, step, prepared, refs,
                 source.at+FRESH, (source.previous, source.blob or line.casefold()), watch=watch)


def _experiment(parked, evidence, line, watch=None):
    watch = watch or {}
    title = watch.get("title") or parked.title
    reason = f"A possible blocker changed in {evidence.title}. {line}"
    step = "Try the previously blocked step once in isolation and record whether it succeeds."
    refs = [evidence.ref]
    context = f"Goal\n{title}"
    if parked:
        refs.append(parked.ref)
        context = f"Earlier blocker [{parked.ref}]\n{parked.title}\n{parked.previous}"
    prepared = (f"{context}\n\nNew evidence [{evidence.ref}]\n{line}\n\n"
                f"Small test\n{watch.get('next_step') or step}\n\n"
                "If it works, update the plan with the result. If it fails, keep the plan parked and note the remaining blocker.")
    return _item(watch.get("id") or parked.ref, f"Revisit {title}", reason, step, prepared,
                 refs, evidence.at+FRESH, line.casefold(), watch=watch)


def _dated(title, due, now, watch=None, source=None, line=""):
    remaining = (due-now.date()).days
    if not 0 <= remaining <= 30:
        return
    watch = watch or {}
    refs = [source.ref] if source else []
    reason = f"{title} is due on {due}." if watch else f"{source.title} · {line}"
    renewal = watch.get("kind") == "renewal" or re.search(r"renew|expir", line, re.I)
    if renewal:
        step = "Check the original terms and decide whether to renew before the cutoff."
        check = "Confirm the notice period, cost and owner."
    else:
        step = "Confirm the deadline and list what remains to submit."
        check = "Identify the owner, delivery method and any missing inputs."
    prepared = (f"{title}\nDue {due}\n\n{reason}\n\nReview checklist\n"
                f"1. {watch.get('next_step') or step}\n"
                f"2. {check}\n"
                "3. Record the decision and keep confirmation of any action.")
    return _item(watch.get("id") or _digest(source.title.casefold(), line.casefold()), title, reason, step, prepared, refs,
                 datetime.combine(due+timedelta(days=1), time.min, UTC),
                 (due.isoformat(), line.casefold()), watch=watch,
                 priority=5 if remaining <= 3 else 3, due_date=due.isoformat())


def _find_phrase_updates(phrases, updates):
    """Map each phrase to matching update entries in descending update order."""
    goto = [{}]
    out = [[]]
    for phrase in phrases:
        state = 0
        for ch in phrase:
            nxt = goto[state].get(ch)
            if nxt is None:
                nxt = len(goto)
                goto[state][ch] = nxt
                goto.append({})
                out.append([])
            state = nxt
        out[state].append(phrase)

    fail = [0] * len(goto)
    queue = deque(goto[0].values())
    while queue:
        state = queue.popleft()
        for ch, nxt in goto[state].items():
            queue.append(nxt)
            fallback = fail[state]
            while fallback and ch not in goto[fallback]:
                fallback = fail[fallback]
            fail[nxt] = goto[fallback].get(ch, 0)
            if out[fail[nxt]]:
                out[nxt].extend(out[fail[nxt]])

    matches = {phrase: [] for phrase in phrases}
    for entry in updates:
        line_cf = entry[2]
        state = 0
        for ch in line_cf:
            while state and ch not in goto[state]:
                state = fail[state]
            state = goto[state].get(ch, 0)
            if out[state]:
                for phrase in out[state]:
                    hits = matches[phrase]
                    if not hits or hits[-1] is not entry:
                        hits.append(entry)
    return matches


def _automatic(sources, fresh, now, results, covered):
    # A positive cue must occur on the same line as the earlier dependency.
    # Never infer unblocking from two items merely sharing a project.
    seen_renewals = set()
    parked_sources = []
    for s in sources:
        category = s.ref.partition(":")[0]
        if category in ("calendar", "contacts", "code"):
            continue
        if not s.lines or CLOSED.search(s.title) or any(CLOSED.search(line) for line in s.lines):
            continue
        dates = [(line, m[2]) for line in s.lines if not NEGATED.search(line)
                 for m in DATE_CUE.finditer(line)]
        if len(dates) == 1 and s.ref not in covered["renewals"]:
            line, raw_date = dates[0]
            try:
                due = date.fromisoformat(raw_date)
            except ValueError:
                continue
            signature = (s.title.casefold(), line.casefold())
            if signature not in seen_renewals:
                item = _dated(s.title, due, now, source=s, line=line)
                if item:
                    results["renewals"].append(item)
                    seen_renewals.add(signature)
        if category == "emails" or s.ref in covered["opportunities"]:
            continue
        blocker = next(((line, m[1]) for line in s.lines if (m := PARKED.search(line))), None)
        if not blocker:
            continue
        parked, phrase = blocker
        phrase = PARKED_SPLIT.split(phrase, maxsplit=1)[0].strip(" .").casefold()
        if len(phrase.split()) < 2 or len(phrase) < 8:
            continue
        parked_sources.append((s, parked, phrase))

    if not parked_sources:
        return

    oldest_parked_at = min(s.at for s, _, _ in parked_sources)
    updates = []
    for s in fresh:
        if s.at <= oldest_parked_at:
            break
        if s.blob or s.previous:
            continue
        update_projects = frozenset(s.projects)
        for line in s.lines:
            negated = bool(NEGATED.search(line))
            if negated or AVAILABLE.search(line):
                updates.append((s, line, line.casefold(), negated, update_projects))
    if not updates:
        return

    phrases = list(dict.fromkeys(phrase for _, _, phrase in parked_sources))
    matches = _find_phrase_updates(phrases, updates)
    seen_phrases = set()
    for s, parked, phrase in parked_sources:
        if phrase in seen_phrases:
            continue
        s_projects = frozenset(s.projects) if s.projects else None
        for update, line, _, negated, update_projects in matches[phrase]:
            if update.at <= s.at:
                break
            if update.ref == s.ref or (s_projects and update_projects and s_projects.isdisjoint(update_projects)):
                continue
            if not negated and update.ref not in covered["opportunities"]:
                results["opportunities"].append(_experiment(s._replace(previous=parked), update, line))
                seen_phrases.add(phrase)
            break


def collect(home, watches, *, now, sql=None, categories=(), columns=None):
    """Return complete or explicitly degraded snapshots. Never mutate sources or watches.

    categories adds configured memory categories to the built-in ones.
    """
    if now.tzinfo is None:
        raise ValueError("now must include a time zone")
    now = now.astimezone(UTC)
    active = [w for w in watches if w.get("state") == "active" and w.get("kind") in FEEDS]
    results = {name: [] for name in ("decisions", "opportunities", "renewals")}
    covered = {name: set() for name in results}
    gaps = set()
    sources, changes = {}, []
    try:
        sources, changes = _atlas(home / "state" / "atlas.sqlite", now, gaps,
                                  tuple(dict.fromkeys(CATEGORIES + tuple(categories))))
    except (sqlite3.Error, ValueError, OSError, OverflowError):
        gaps.add("atlas")
    code_requested = any(w.get("scope") == "code" and FEEDS[w["kind"]] != "renewals" for w in active)
    if sql:
        for category in ("obsidian", "code"):
            if category == "code" and not any(
                w.get("scope", "all") in ("code", "all") and FEEDS[w["kind"]] != "renewals"
                for w in active
            ):
                continue
            try:
                present = _indexed(sql, category, now, sources, gaps, columns=columns)
                if not present and category == "code" and code_requested:
                    gaps.add("code")
            except (ValueError, TypeError, KeyError, OSError, OverflowError, subprocess.SubprocessError):
                gaps.add(category)
    elif code_requested:
        gaps.add("code")

    ordered = sorted(sources.values(), key=lambda s: (s.at, s.ref), reverse=True)
    fresh = sorted([s for s in ordered + changes if now-FRESH < s.at <= now],
                   key=lambda s: (s.at, bool(s.previous), s.ref), reverse=True)
    fresh_all = []
    fresh_by_scope = {}
    fresh_by_project = {}
    fresh_by_scope_project = {}
    if any(FEEDS[w["kind"]] != "renewals" for w in active):
        for source in fresh:
            entry = _prepare_source(source)
            fresh_all.append(entry)
            scope_ok = not source.before_ref or source.before_ref.startswith(entry.category + ":")
            if scope_ok:
                fresh_by_scope.setdefault(entry.category, []).append(entry)
            for proj in entry.projects:
                fresh_by_project.setdefault(proj, []).append(entry)
                if scope_ok:
                    fresh_by_scope_project.setdefault((entry.category, proj), []).append(entry)
    for watch in active:
        feed = FEEDS[watch["kind"]]
        if feed == "renewals":
            item = _dated(watch["title"], date.fromisoformat(watch["due_date"]), now, watch)
        else:
            item = None
            query = _clean(watch.get("query")).casefold()
            if query:
                scope = watch.get("scope", "all")
                project = _clean(watch.get("project")).casefold()
                cutoff = watch.get("updated", watch.get("created", 0))
                if scope == "all":
                    candidates = fresh_by_project.get(project, ()) if project else fresh_all
                elif project:
                    candidates = fresh_by_scope_project.get((scope, project), ())
                else:
                    candidates = fresh_by_scope.get(scope, ())
                kind = watch["kind"]
                for entry in candidates:
                    if entry.at_ts <= cutoff:
                        break
                    line = _match_prepared(kind, query, entry)
                    if line is False:
                        break
                    if not line:
                        continue
                    if feed == "opportunities":
                        item = _experiment(None, entry.source, line, watch)
                    else:
                        item = _brief(entry.source, line, watch)
                    break
        if item:
            results[feed].append(item)
            covered[feed].update(item["evidence"])
    decided = set()
    for change in changes:
        if (change.decision and change.decision not in decided and change.ref not in covered["decisions"]
                and now-FRESH < change.at <= now):
            results["decisions"].append(_brief(change, change.lines[0]))
            decided.add(change.decision)
    _automatic(ordered, fresh, now, results, covered)

    snapshots = []
    for feed, items in results.items():
        missing = set(gaps)
        if feed == "renewals":
            missing -= {"code", "calendar", "contacts", "chronicle"}
        elif feed == "decisions":
            scopes = {w.get("scope", "all") for w in active if FEEDS[w["kind"]] == feed}
            if "all" not in scopes:
                missing &= {"atlas", "chronicle"} | scopes
        if len(items) > 500:
            missing.add("limit")
        state = "ok"
        if missing:
            state = "offline" if "atlas" in missing and not sources and not items else "partial"
        reason = "Incomplete coverage for " + ", ".join(sorted(missing)) if missing else ""
        snapshots.append(dict(
            feed=feed, state=state, reason=reason, items=items[:500],
            metrics=dict(watches=sum(FEEDS[w["kind"]] == feed for w in active),
                         sources=len(ordered), changes=len(changes), matches=len(items)),
        ))
    return snapshots
