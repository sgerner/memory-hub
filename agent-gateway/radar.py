"""Shared evidence radar for candidate commitments and recurring research.

Only extracted sentences and source pointers are stored. Extracted items
always require review; scanning never silently creates trusted commitments.
"""

import hashlib
import math
import re
import sqlite3
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone


MAX_SCAN_ITEMS = 100
MAX_TEXT = 50_000
MAX_LIMIT = 100
DIGEST_LIMIT = 3
STALE_PENDING_DAYS = 30
STALE_PENDING_SECONDS = STALE_PENDING_DAYS * 86400
NEAR_DUPLICATE_SIMILARITY = 0.8
_SCHEMA_VERSION = 1
_DELETE_CHUNK_SIZE = 500
_EVIDENCE_CHUNK_SIZE = 500
_READ_ACTIONS = frozenset({"inbox", "digest", "subscriptions", "research"})
_BAD_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPLIT_SENTENCES = re.compile(r"(?<=[.!?])\s+|\n+")
_COMMITMENT = re.compile(
    r"\b(?:i|we)(?:(?:\s+(?:will|shall|need to|should|am going to|are going to))|"
    r"(?:['’]ll)|(?:['’](?:m|re)\s+going to))\s+"
    r"(?:send|share|write|draft|prepare|review|check|contact|schedule|deliver|"
    r"build|create|finish|complete|update|investigate|research|fix|provide|"
    r"confirm|make|handle|take|look|follow)\b",
    re.I,
)
_FOLLOWUP = re.compile(
    r"\b(?:follow[ -]?up|circle back|check back|touch base|revisit|remind me to)\b",
    re.I,
)
_ACTION_LABEL = re.compile(r"^\s*(?:todo|to-do|action item)\s*:\s*\S", re.I)
_CONTRACTIONS = (
    (re.compile(r"\bi'll\b"), "i will"),
    (re.compile(r"\bwe'll\b"), "we will"),
    (re.compile(r"\bi'm\b"), "i am"),
    (re.compile(r"\bwe're\b"), "we are"),
    (re.compile(r"\bi've\b"), "i have"),
    (re.compile(r"\bwe've\b"), "we have"),
    (re.compile(r"\bi'd\b"), "i would"),
    (re.compile(r"\bwe'd\b"), "we would"),
)
_TIME_SIGNAL = re.compile(
    r"\b(?:today|tomorrow|tonight|monday|tuesday|wednesday|thursday|friday|"
    r"saturday|sunday|weekend|eod|deadline|this week|next week|end of (?:the )?"
    r"(?:day|week|month)|due (?:by|on|before))\b|\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{2,4}",
    re.I,
)
_URGENCY_SIGNAL = re.compile(r"\b(?:urgent|asap|immediately|priority|critical)\b", re.I)

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS radar_items (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'needs_review',
    created_by TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    reviewed_by TEXT,
    reviewed_at INTEGER
)""",
    "CREATE INDEX IF NOT EXISTS radar_items_pending ON radar_items(status, created_at DESC, id)",
    """CREATE TABLE IF NOT EXISTS radar_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL REFERENCES radar_items(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_title TEXT NOT NULL,
    url TEXT,
    excerpt TEXT NOT NULL,
    subscription_id TEXT,
    UNIQUE(item_id, category, source_id, excerpt)
)""",
    "CREATE INDEX IF NOT EXISTS radar_evidence_source ON radar_evidence(category, source_id)",
    "CREATE INDEX IF NOT EXISTS radar_evidence_item ON radar_evidence(item_id, id)",
    """CREATE TABLE IF NOT EXISTS radar_subscriptions (
    id TEXT PRIMARY KEY,
    query TEXT NOT NULL,
    query_key TEXT NOT NULL UNIQUE,
    interval_days INTEGER NOT NULL,
    next_due INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    last_researched INTEGER
)""",
    "CREATE INDEX IF NOT EXISTS radar_subscriptions_due ON radar_subscriptions(next_due, id)",
    """CREATE TABLE IF NOT EXISTS radar_monitor_results (
    subscription_id TEXT NOT NULL REFERENCES radar_subscriptions(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    source_id TEXT NOT NULL,
    source_title TEXT NOT NULL,
    url TEXT,
    excerpt TEXT NOT NULL,
    scanned_at INTEGER NOT NULL,
    PRIMARY KEY(subscription_id, category, source_id)
)""",
    "CREATE INDEX IF NOT EXISTS radar_monitor_results_recent ON radar_monitor_results(subscription_id, scanned_at DESC, category, source_id)",
    "CREATE INDEX IF NOT EXISTS radar_monitor_results_source ON radar_monitor_results(category, source_id)",
)
_SCHEMA = ";\n".join(_SCHEMA_STATEMENTS) + ";\n"


def _fail(message="invalid radar arguments"):
    raise ValueError(message)


def _text(value, field, maximum, *, required=True):
    if not isinstance(value, str):
        _fail(f"{field} must be a string")
    value = value.strip()
    if required and not value:
        _fail(f"{field} must not be empty")
    if len(value) > maximum or _BAD_CONTROL.search(value):
        _fail(f"invalid {field}")
    return value


def _now(args):
    value = args.get("now")
    if value is None:
        return int(time.time())
    if type(value) is int:
        return value
    if not isinstance(value, str):
        _fail("now must be an ISO timestamp or integer timestamp")
    candidate = value.strip()
    if candidate.endswith("Z"):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        _fail("now must be an ISO timestamp or integer timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _iso(timestamp):
    return (
        datetime.fromtimestamp(timestamp, timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _limit(args, default=50):
    value = args.get("limit", default)
    if type(value) is not int or not 1 <= value <= MAX_LIMIT:
        _fail("limit must be an integer from 1 to 100")
    return value


def _key(kind, title):
    normalized = " ".join(re.findall(r"[\w']+", title.casefold()))
    return hashlib.sha256((kind + "\0" + normalized).encode("utf-8")).hexdigest()


def _tokens(title):
    text = title.casefold().replace("’", "'")
    for pattern, replacement in _CONTRACTIONS:
        text = pattern.sub(replacement, text)
    return re.findall(r"[^\W_]+", text, flags=re.UNICODE)


def _near_duplicate(left, right):
    if left == right:
        return True
    if min(len(left), len(right)) < 4:
        return False
    # A differing number (draft 1 vs draft 2, version, date) usually marks a
    # distinct item, not a rewording of the same one.
    if any(token.isdigit() for token in left ^ right):
        return False
    union = left | right
    return len(left & right) / len(union) >= NEAR_DUPLICATE_SIMILARITY


class _NearDuplicateIndex:
    """Exact prefix-filtered in-memory index for _near_duplicate matching."""

    def __init__(self, initial_token_sets=()):
        df = {}
        for tokens in initial_token_sets:
            for token in tokens:
                df[token] = df.get(token, 0) + 1
        # Keep document frequencies frozen for the lifetime of this index so
        # initial entries, dynamically added entries, and queries share a
        # single global token order.
        self._df = df
        self._entries = []
        self._postings = {}
        self._empty = {}

    def _prefix(self, tokens):
        ordered = sorted(tokens, key=lambda tok: (self._df.get(tok, 0), tok))
        length = len(ordered)
        prefix_len = max(
            1, length - math.ceil(NEAR_DUPLICATE_SIMILARITY * length) + 1
        )
        return ordered[:prefix_len]

    def add(self, kind, tokens, payload):
        if not tokens:
            self._empty.setdefault(kind, []).append(payload)
            return
        entry_id = len(self._entries)
        self._entries.append((payload, tokens, len(tokens)))
        digit_sig = frozenset(tok for tok in tokens if tok.isdigit())
        bucket = self._postings.setdefault((kind, digit_sig), {})
        for tok in self._prefix(tokens):
            bucket.setdefault(tok, []).append(entry_id)

    def matches(self, kind, tokens):
        if not tokens:
            return list(self._empty.get(kind, ()))
        digit_sig = frozenset(tok for tok in tokens if tok.isdigit())
        bucket = self._postings.get((kind, digit_sig))
        if not bucket:
            return []
        q_len = len(tokens)
        min_len = q_len * NEAR_DUPLICATE_SIMILARITY
        max_len = q_len / NEAR_DUPLICATE_SIMILARITY
        seen = set()
        matched = []
        for tok in self._prefix(tokens):
            postings = bucket.get(tok)
            if not postings:
                continue
            for entry_id in postings:
                if entry_id in seen:
                    continue
                seen.add(entry_id)
                payload, cand_tokens, cand_len = self._entries[entry_id]
                if cand_len < min_len or cand_len > max_len:
                    continue
                if _near_duplicate(cand_tokens, tokens):
                    matched.append(payload)
        return matched


def _expired(created_at, status, reference_now):
    if status == "expired":
        return True
    return reference_now is not None and reference_now - created_at > STALE_PENDING_SECONDS


def _score(
    kind,
    title,
    source_count,
    category_count,
    evidence_count,
    created_at,
    reference_now,
    *,
    token_count=None,
):
    score = 6.0 * source_count + 2.0 * category_count + float(evidence_count)
    score += 5.0 if kind == "commitment" else 2.0
    if _TIME_SIGNAL.search(title):
        score += 4.0
    if _URGENCY_SIGNAL.search(title):
        score += 3.0
    if token_count is None:
        token_count = len(_tokens(title))
    score += 0.25 * min(token_count, 12)
    if reference_now is not None:
        age_days = (reference_now - created_at) / 86400
        if age_days <= 1:
            score += 3.0
        elif age_days <= 7:
            score += 2.0
        elif age_days <= STALE_PENDING_DAYS:
            score += 1.0
    return round(score, 2)


def _extract(text):
    candidates = []
    for raw in _SPLIT_SENTENCES.split(text):
        sentence = " ".join(raw.split()).strip(" \t-*•")
        if not sentence:
            continue
        if len(sentence) > 1000:
            sentence = sentence[:1000].rstrip()
        if _ACTION_LABEL.match(raw):
            kind = "commitment"
            sentence = re.sub(
                r"^(?:todo|to-do|action item)\s*:\s*", "", sentence, flags=re.I
            )
        elif _FOLLOWUP.search(sentence):
            kind = "follow_up"
        elif _COMMITMENT.search(sentence):
            kind = "commitment"
        else:
            continue
        candidates.append((kind, sentence))
    return candidates


def _source(item):
    if not isinstance(item, dict):
        _fail("each scan item must be an object")
    category = _text(item.get("category"), "category", 64)
    raw_id = item.get("id")
    if type(raw_id) not in (str, int) or (
        isinstance(raw_id, str) and not raw_id.strip()
    ):
        _fail("source id must be a non-empty string or integer")
    source_id = _text(str(raw_id), "source id", 128)
    title = _text(item.get("title"), "source title", 500)
    text = _text(item.get("text"), "text", MAX_TEXT, required=False)
    url = item.get("url")
    if url is not None:
        url = _text(url, "url", 2000)
    return category, source_id, title, text, url


def _rollback_quietly(db):
    try:
        if db.in_transaction:
            db.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _ensure_schema(db):
    if db.execute("PRAGMA user_version").fetchone()[0] >= _SCHEMA_VERSION:
        return
    try:
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:
        pass
    db.execute("BEGIN IMMEDIATE")
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
            for stmt in _SCHEMA_STATEMENTS:
                db.execute(stmt)
            db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
        db.execute("COMMIT")
    except BaseException:
        _rollback_quietly(db)
        raise


def _evidence(db, item_id):
    rows = db.execute(
        """SELECT category,source_id,source_title,url,excerpt
           FROM radar_evidence WHERE item_id=? ORDER BY id""",
        (item_id,),
    ).fetchall()
    return [
        {
            "category": row[0],
            "id": row[1],
            "title": row[2],
            "url": row[3],
            "excerpt": row[4],
        }
        for row in rows
    ]


def _evidence_by_items(db, item_ids):
    if not item_ids:
        return {}
    grouped = {item_id: [] for item_id in item_ids}
    for start in range(0, len(item_ids), _EVIDENCE_CHUNK_SIZE):
        chunk = item_ids[start : start + _EVIDENCE_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.execute(
            f"""SELECT item_id,category,source_id,source_title,url,excerpt
                FROM radar_evidence
                WHERE item_id IN ({placeholders})
                ORDER BY item_id,id""",
            chunk,
        ).fetchall()
        for row in rows:
            grouped[row[0]].append(
                {
                    "category": row[1],
                    "id": row[2],
                    "title": row[3],
                    "url": row[4],
                    "excerpt": row[5],
                }
            )
    return grouped


def _evidence_counts_by_items(db, item_ids):
    if not item_ids:
        return {}
    counts = {item_id: 0 for item_id in item_ids}
    for start in range(0, len(item_ids), _EVIDENCE_CHUNK_SIZE):
        chunk = item_ids[start : start + _EVIDENCE_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.execute(
            f"""SELECT item_id,count(*)
                FROM radar_evidence
                WHERE item_id IN ({placeholders})
                GROUP BY item_id""",
            chunk,
        ).fetchall()
        for item_id, count in rows:
            counts[item_id] = count
    return counts


def _evidence_stats(evidence):
    sources = {(row["category"], row["id"]) for row in evidence}
    categories = {row["category"] for row in evidence}
    return len(sources), len(categories), len(evidence)


def _public_item(row, evidence, reference_now, score=None, duplicate_ids=()):
    sources, categories, count = _evidence_stats(evidence)
    if score is None:
        score = _score(
            row[1], row[2], sources, categories, count, row[4], reference_now
        )
    return {
        "id": row[0],
        "kind": row[1],
        "title": row[2],
        "status": row[3],
        "created_at": _iso(row[4]),
        "evidence": evidence,
        "score": score,
        "evidence_count": count,
        "source_count": sources,
        "category_count": categories,
        "expired": _expired(row[4], row[3], reference_now),
        "expires_at": _iso(row[4] + STALE_PENDING_SECONDS),
        "duplicate_ids": list(duplicate_ids),
    }


def _item(db, row, reference_now=None):
    return _public_item(row, _evidence(db, row[0]), reference_now)


def _consolidate_rows(rows, evidence_by_item, reference_now, *, consolidate=True, token_counts=None):
    if token_counts is None:
        token_counts = {}
    token_sets = {}
    for row in rows:
        toks = _tokens(row[2])
        token_counts[row[0]] = len(toks)
        token_sets[row[0]] = frozenset(toks)

    def individual_score(row):
        sources, categories, count = _evidence_stats(
            evidence_by_item.get(row[0], [])
        )
        return _score(
            row[1],
            row[2],
            sources,
            categories,
            count,
            row[4],
            reference_now,
            token_count=token_counts[row[0]],
        )

    ranked = sorted(
        rows,
        key=lambda row: (
            _expired(row[4], row[3], reference_now),
            -individual_score(row),
            -row[4],
            row[0],
        ),
    )
    # Consolidate near duplicates under the highest-ranked member. Every
    # member stays in the database and is named in duplicate_ids, so human
    # review by id still reaches each original suggestion.
    if consolidate:
        matcher = _NearDuplicateIndex(token_sets.values())
        groups = []
        for row in ranked:
            tokens = token_sets[row[0]]
            matched_groups = matcher.matches(row[1], tokens)
            if matched_groups:
                groups[min(matched_groups)].append(row)
            else:
                group_idx = len(groups)
                groups.append([row])
                matcher.add(row[1], tokens, group_idx)
    else:
        groups = [[row] for row in ranked]
    return groups


def _merge_evidence(group, evidence_by_item):
    evidence = []
    seen = set()
    for member in group:
        for entry in evidence_by_item.get(member[0], []):
            key = (
                entry["category"],
                entry["id"],
                entry["title"],
                entry["url"],
                entry["excerpt"],
            )
            if key not in seen:
                seen.add(key)
                evidence.append(entry)
    return evidence


def _ranked_pending(db, reference_now, limit, *, include_expired=False, consolidate=True):
    """Return (page, active_total, expired_total) for pending suggestions.

    Expiry uses the current clock and also honours the materialized
    'expired' status written by scan sweeps. Rows are never deleted here.
    """
    rows = db.execute(
        """SELECT id,kind,title,status,created_at FROM radar_items
           WHERE status IN ('needs_review','expired')"""
    ).fetchall()
    expired_total = sum(
        1 for row in rows if _expired(row[4], row[3], reference_now)
    )
    active_total = len(rows) - expired_total
    visible = [
        row
        for row in rows
        if include_expired or not _expired(row[4], row[3], reference_now)
    ]
    if not visible:
        return [], active_total, expired_total
    evidence_by_item = _evidence_by_items(db, [row[0] for row in visible])
    token_counts = {}
    groups = _consolidate_rows(
        visible, evidence_by_item, reference_now, consolidate=consolidate, token_counts=token_counts
    )

    merged = []
    for group in groups:
        canonical = group[0]
        evidence = _merge_evidence(group, evidence_by_item)
        sources, categories, count = _evidence_stats(evidence)
        group_score = _score(
            canonical[1],
            canonical[2],
            sources,
            categories,
            count,
            canonical[4],
            reference_now,
            token_count=token_counts[canonical[0]],
        )
        merged.append(
            (
                _expired(canonical[4], canonical[3], reference_now),
                -group_score,
                -canonical[4],
                canonical[0],
                _public_item(
                    canonical,
                    evidence,
                    reference_now,
                    score=group_score,
                    duplicate_ids=[member[0] for member in group[1:]],
                ),
            )
        )
    merged.sort(key=lambda entry: entry[:4])
    return [entry[4] for entry in merged[:limit]], active_total, expired_total


def _due(db, now, limit):
    rows = db.execute(
        """SELECT id,query,interval_days,next_due FROM radar_subscriptions
           WHERE next_due<=? ORDER BY next_due,id LIMIT ?""",
        (now, limit),
    ).fetchall()
    return [
        {"id": row[0], "query": row[1], "interval_days": row[2], "due_at": _iso(row[3])}
        for row in rows
    ]


def _monitor_results_by_subscriptions(db, subscription_ids, limit=10):
    if not subscription_ids:
        return {}
    placeholders = ",".join("?" for _ in subscription_ids)
    rows = db.execute(
        f"""WITH ranked AS (
                SELECT rowid AS rid,
                       subscription_id,
                       ROW_NUMBER() OVER (
                           PARTITION BY subscription_id
                           ORDER BY scanned_at DESC,category,source_id
                       ) AS rn
                FROM radar_monitor_results
                WHERE subscription_id IN ({placeholders})
            )
            SELECT m.subscription_id,m.category,m.source_id,m.source_title,m.url,m.excerpt,m.scanned_at
            FROM ranked
            JOIN radar_monitor_results m ON m.rowid = ranked.rid
            WHERE ranked.rn <= ?
            ORDER BY ranked.subscription_id,ranked.rn""",
        (*subscription_ids, limit),
    ).fetchall()
    grouped = {sub_id: [] for sub_id in subscription_ids}
    for row in rows:
        grouped[row[0]].append(
            {
                "category": row[1],
                "id": row[2],
                "title": row[3],
                "url": row[4],
                "excerpt": row[5],
                "scanned_at": _iso(row[6]),
            }
        )
    return grouped


def run(path, actor, action, args, on_accept=None):
    """Run a radar action against the shared pilot database.

    Actor is audit attribution; records are shared by all actors on this path.
    """
    actions = {
        "scan",
        "inbox",
        "review",
        "rules",
        "subscribe",
        "subscriptions",
        "unsubscribe",
        "research",
        "digest",
        "forget",
    }
    if (
        not isinstance(actor, str)
        or not actor.strip()
        or not isinstance(args, dict)
        or (on_accept is not None and not callable(on_accept))
    ):
        _fail()
    if not isinstance(action, str) or action not in actions:
        _fail("unknown radar action")
    now = _now(args)

    if action == "rules":
        return {
            "review_required": True,
            "stale_after_days": STALE_PENDING_DAYS,
            "digest_limit": DIGEST_LIMIT,
            "rules": [
                {
                    "kind": "commitment",
                    "matches": "I/we will, shall, need to, or should do a recognized action; or TODO/action item labels.",
                },
                {
                    "kind": "follow_up",
                    "matches": "follow up, circle back, check back, touch base, revisit, or remind me to.",
                },
            ],
        }

    with closing(sqlite3.connect(path, timeout=15, isolation_level=None)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        _ensure_schema(db)
        db.execute("BEGIN" if action in _READ_ACTIONS else "BEGIN IMMEDIATE")
        try:
            result = _dispatch(db, actor, action, args, now, on_accept)
            db.execute("COMMIT")
            return result
        except BaseException:
            _rollback_quietly(db)
            raise


def _dispatch(db, actor, action, args, now, on_accept):
    if action == "scan":
        sources = args.get("items")
        if not isinstance(sources, list) or len(sources) > MAX_SCAN_ITEMS:
            _fail("items must be a list of at most 100 sources")
        subscription_id = args.get("subscription_id")
        subscription = None
        if subscription_id is not None:
            subscription_id = _text(subscription_id, "subscription_id", 64)
            subscription = db.execute(
                "SELECT id,interval_days,next_due FROM radar_subscriptions WHERE id=?",
                (subscription_id,),
            ).fetchone()
            if not subscription:
                _fail("unknown subscription_id")
        # Materialize stale pending rows as expired. Nothing is deleted:
        # evidence stays and review by id still works for expired rows.
        expired_swept = db.execute(
            """UPDATE radar_items SET status='expired'
               WHERE status='needs_review' AND created_at < ?""",
            (now - STALE_PENDING_SECONDS,),
        ).rowcount
        extracted = added = evidence_added = consolidated = 0
        scan_matcher = None
        scan_created_at = None
        scan_evidence_counts = None

        def _ensure_scan_index():
            nonlocal scan_matcher, scan_created_at, scan_evidence_counts
            if scan_matcher is not None:
                return
            pending_rows = db.execute(
                """SELECT id,kind,title,created_at
                   FROM radar_items
                   WHERE status='needs_review'"""
            ).fetchall()
            scan_evidence_counts = _evidence_counts_by_items(
                db, [pending[0] for pending in pending_rows]
            )
            scan_created_at = {}
            precomputed = []
            for cand_id, cand_kind, cand_title, cand_created in pending_rows:
                cand_tokens = frozenset(_tokens(cand_title))
                scan_created_at[cand_id] = cand_created
                precomputed.append((cand_id, cand_kind, cand_tokens))
            scan_matcher = _NearDuplicateIndex(
                cand_tokens for _id, _kind, cand_tokens in precomputed
            )
            for cand_id, cand_kind, cand_tokens in precomputed:
                scan_matcher.add(cand_kind, cand_tokens, cand_id)

        for raw in sources:
            category, source_id, source_title, text, url = _source(raw)
            if subscription:
                db.execute(
                    """INSERT INTO radar_monitor_results
                       (subscription_id,category,source_id,source_title,url,excerpt,scanned_at)
                       VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(subscription_id,category,source_id) DO UPDATE SET
                       source_title=excluded.source_title,url=excluded.url,
                       excerpt=excluded.excerpt,scanned_at=excluded.scanned_at""",
                    (
                        subscription_id,
                        category,
                        source_id,
                        source_title,
                        url,
                        text[:1000],
                        now,
                    ),
                )
            for kind, sentence in _extract(text):
                extracted += 1
                key = _key(kind, sentence)
                row = db.execute(
                    "SELECT id FROM radar_items WHERE dedup_key=?", (key,)
                ).fetchone()
                if row:
                    item_id = row[0]
                else:
                    # Consolidate near duplicates into the best pending
                    # match instead of raising a second review card. The
                    # new wording is kept as evidence on the canonical row.
                    _ensure_scan_index()
                    tokens = frozenset(_tokens(sentence))
                    best = None
                    for cand_id in scan_matcher.matches(kind, tokens):
                        rank = (
                            -scan_evidence_counts[cand_id],
                            scan_created_at[cand_id],
                            cand_id,
                        )
                        if best is None or rank < best[0]:
                            best = (rank, cand_id)
                    if best is not None:
                        item_id = best[1]
                        consolidated += 1
                    else:
                        item_id = uuid.uuid4().hex
                        db.execute(
                            """INSERT INTO radar_items
                               (id,kind,title,dedup_key,status,created_by,created_at)
                               VALUES(?,?,?,?,'needs_review',?,?)""",
                            (item_id, kind, sentence, key, actor, now),
                        )
                        added += 1
                        scan_created_at[item_id] = now
                        scan_evidence_counts[item_id] = 0
                        scan_matcher.add(kind, tokens, item_id)
                if db.execute(
                    """INSERT OR IGNORE INTO radar_evidence
                       (item_id,category,source_id,source_title,url,excerpt,subscription_id)
                       VALUES(?,?,?,?,?,?,?)""",
                    (
                        item_id,
                        category,
                        source_id,
                        source_title,
                        url,
                        sentence,
                        subscription_id,
                    ),
                ).rowcount:
                    evidence_added += 1
                    if (
                        scan_evidence_counts is not None
                        and item_id in scan_evidence_counts
                    ):
                        scan_evidence_counts[item_id] += 1
        if subscription and subscription[2] <= now:
            seconds = subscription[1] * 86400
            next_due = (
                subscription[2] + ((now - subscription[2]) // seconds + 1) * seconds
            )
            db.execute(
                "UPDATE radar_subscriptions SET next_due=?,last_researched=? WHERE id=?",
                (next_due, now, subscription_id),
            )
        return {
            "scanned": len(sources),
            "extracted": extracted,
            "added": added,
            "duplicates": extracted - added,
            "consolidated": consolidated,
            "expired": expired_swept,
            "evidence_added": evidence_added,
            "subscription_id": subscription_id,
        }

    if action == "inbox":
        include_expired = args.get("include_expired", False)
        consolidate = args.get("consolidate", True)
        if type(include_expired) is not bool or type(consolidate) is not bool:
            _fail("include_expired and consolidate must be booleans")
        reference_now = now
        items, active, expired = _ranked_pending(
            db,
            reference_now,
            _limit(args),
            include_expired=include_expired,
            consolidate=consolidate,
        )
        # Full human review access is preserved: expired rows stay listed
        # here on request (and every row stays reviewable by id).
        total = active + expired if include_expired else active
        return {
            "items": items,
            "total": total,
            "expired": expired,
            "review_required": bool(total),
            "review_action": {
                "action": "review",
                "decisions": ["accept", "dismiss"],
            },
        }

    if action == "review":
        item_id = _text(args.get("id"), "id", 64)
        decision = args.get("decision")
        if decision not in ("accept", "dismiss"):
            _fail("decision must be accept or dismiss")
        resolve_duplicates = args.get("resolve_duplicates", True)
        if type(resolve_duplicates) is not bool:
            _fail("resolve_duplicates must be a boolean")
        status = "accepted" if decision == "accept" else "dismissed"
        reference_now = now
        row = db.execute(
            """SELECT id,kind,title,status,created_at FROM radar_items
               WHERE id=? AND status IN ('needs_review','expired')""",
            (item_id,),
        ).fetchone()
        if not row:
            _fail("unknown or already reviewed item")
        if resolve_duplicates:
            kind_rows = db.execute(
                """SELECT id,kind,title,status,created_at FROM radar_items
                   WHERE kind=? AND status IN ('needs_review','expired')""",
                (row[1],),
            ).fetchall()
            evidence_by_item = _evidence_by_items(db, [r[0] for r in kind_rows])
            groups = _consolidate_rows(
                kind_rows, evidence_by_item, reference_now, consolidate=True
            )
            matched = next(
                (group for group in groups if any(m[0] == item_id for m in group)),
                [row],
            )
            group = [row, *(m for m in matched if m[0] != item_id)]
            merged_evidence = _merge_evidence(group, evidence_by_item)
        else:
            group = [row]
            merged_evidence = _evidence(db, item_id)
        duplicate_ids = [member[0] for member in group[1:]]
        candidate = _public_item(
            row, merged_evidence, reference_now, duplicate_ids=duplicate_ids
        )
        accept_result = None
        if decision == "accept" and on_accept is not None:
            candidate["status"] = status
            accept_result = on_accept(candidate)
        resolved_ids = [member[0] for member in group]
        changed = 0
        for start in range(0, len(resolved_ids), _EVIDENCE_CHUNK_SIZE):
            chunk = resolved_ids[start : start + _EVIDENCE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            changed += db.execute(
                f"""UPDATE radar_items SET status=?,reviewed_by=?,reviewed_at=?
                    WHERE id IN ({placeholders}) AND status IN ('needs_review','expired')""",
                (status, actor, now, *chunk),
            ).rowcount
        if changed != len(resolved_ids):
            _fail("unknown or already reviewed item")
        row = db.execute(
            "SELECT id,kind,title,status,created_at FROM radar_items WHERE id=?",
            (item_id,),
        ).fetchone()
        result = {
            "item": _public_item(
                row, merged_evidence, reference_now, duplicate_ids=duplicate_ids
            ),
            "duplicate_ids": duplicate_ids,
            "reviewed_by": actor,
            "reviewed_at": _iso(now),
        }
        if decision == "accept" and on_accept is not None:
            result["accept_result"] = accept_result
        return result

    if action == "subscribe":
        query = _text(args.get("query"), "query", 500)
        interval = args.get("interval_days", 7)
        if type(interval) is not int or not 1 <= interval <= 365:
            _fail("interval_days must be an integer from 1 to 365")
        query_key = " ".join(query.casefold().split())
        existing = db.execute(
            "SELECT id,query,interval_days,next_due FROM radar_subscriptions WHERE query_key=?",
            (query_key,),
        ).fetchone()
        if existing:
            return {
                "id": existing[0],
                "query": existing[1],
                "interval_days": existing[2],
                "next_due": _iso(existing[3]),
                "created": False,
            }
        sub_id = uuid.uuid4().hex
        db.execute(
            """INSERT INTO radar_subscriptions
               (id,query,query_key,interval_days,next_due,created_by,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (sub_id, query, query_key, interval, now, actor, now),
        )
        return {
            "id": sub_id,
            "query": query,
            "interval_days": interval,
            "next_due": _iso(now),
            "created": True,
        }

    if action == "subscriptions":
        rows = db.execute(
            """SELECT id,query,interval_days,next_due,last_researched
               FROM radar_subscriptions ORDER BY query_key LIMIT ?""",
            (_limit(args),),
        ).fetchall()
        if not rows:
            return {"subscriptions": []}
        results_by_sub = _monitor_results_by_subscriptions(
            db, [row[0] for row in rows]
        )
        return {
            "subscriptions": [
                {
                    "id": row[0],
                    "query": row[1],
                    "interval_days": row[2],
                    "next_due": _iso(row[3]),
                    "last_researched": _iso(row[4]) if row[4] is not None else None,
                    "results": results_by_sub.get(row[0], []),
                }
                for row in rows
            ]
        }

    if action == "unsubscribe":
        sub_id = _text(args.get("id"), "id", 64)
        if not db.execute(
            "DELETE FROM radar_subscriptions WHERE id=?", (sub_id,)
        ).rowcount:
            _fail("unknown subscription")
        return {"unsubscribed": True, "id": sub_id}

    if action == "research":
        return {"due": _due(db, now, _limit(args))}

    if action == "digest":
        limit = _limit(args)
        reference_now = now
        # Highly selective: only the top DIGEST_LIMIT consolidated,
        # non-expired suggestions, regardless of the caller's limit.
        items, active, expired = _ranked_pending(
            db, reference_now, min(limit, DIGEST_LIMIT)
        )
        due = _due(db, now, limit)
        return {
            "generated_at": _iso(now),
            "items": items,
            "due": due,
            "counts": {
                "review": active,
                "expired": expired,
                "research": db.execute(
                    "SELECT count(*) FROM radar_subscriptions WHERE next_due<=?",
                    (now,),
                ).fetchone()[0],
            },
        }

    if action == "forget":
        category = _text(args.get("category"), "category", 64)
        raw_id = args.get("id")
        if type(raw_id) not in (str, int):
            _fail("id must be a string or integer")
        source_id = _text(str(raw_id), "id", 128)
        ids = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT item_id FROM radar_evidence WHERE category=? AND source_id=?",
                (category, source_id),
            )
        ]
        evidence_count = db.execute(
            "DELETE FROM radar_evidence WHERE category=? AND source_id=?",
            (category, source_id),
        ).rowcount
        result_count = db.execute(
            "DELETE FROM radar_monitor_results WHERE category=? AND source_id=?",
            (category, source_id),
        ).rowcount
        removed = 0
        for i in range(0, len(ids), _DELETE_CHUNK_SIZE):
            chunk = ids[i : i + _DELETE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            removed += db.execute(
                f"""DELETE FROM radar_items
                    WHERE id IN ({placeholders})
                    AND NOT EXISTS (
                        SELECT 1 FROM radar_evidence WHERE item_id=radar_items.id
                    )""",
                chunk,
            ).rowcount
        return {
            "forgotten_evidence": evidence_count,
            "forgotten_results": result_count,
            "forgotten_items": removed,
        }
