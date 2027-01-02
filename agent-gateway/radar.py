"""Shared evidence radar for candidate commitments and recurring research.

Only extracted sentences and source pointers are stored. Extracted items
always require review; scanning never silently creates trusted commitments.
"""

import hashlib
import heapq
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path


MAX_SCAN_ITEMS = 100
MAX_TEXT = 50_000
MAX_LIMIT = 100
DIGEST_LIMIT = 3
STALE_PENDING_DAYS = 30
STALE_PENDING_SECONDS = STALE_PENDING_DAYS * 86400
NEAR_DUPLICATE_SIMILARITY = 0.8
_SCHEMA_VERSION = 2
SCHEMA_VERSION = _SCHEMA_VERSION
_DELETE_CHUNK_SIZE = 500
_EVIDENCE_CHUNK_SIZE = 500
_READ_ACTIONS = frozenset({"inbox", "digest", "subscriptions", "research"})
_BAD_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPLIT_SENTENCES = re.compile(r"(?<=[.!?])\s+|\n+")
_ACTION = (
    r"send|share|write|draft|prepare|review|check|contact|schedule|deliver|"
    r"build|create|finish|complete|update|investigate|research|fix|provide|"
    r"confirm|make|handle|take|look|follow[ -]?up|approve|reply|respond|"
    r"sign|submit|call|pay|book|upload|return|forward|meet|file|let me know|"
    r"circle back|touch base|revisit|check back"
)
_COMMITMENT = re.compile(
    r"\b(?:i|we)(?:(?:\s+(?:will|shall|need to|should|am going to|are going to))|"
    r"(?:['’]ll)|(?:['’](?:m|re)\s+going to))\s+"
    rf"(?P<action>{_ACTION})\b",
    re.I,
)
_FOLLOWUP = re.compile(
    r"\b(?:follow[ -]?up|circle back|check back|touch base|revisit|remind me to)\b",
    re.I,
)
_ACTION_LABEL = re.compile(r"^\s*(?:todo|to-do|action item)\s*:\s*\S", re.I)
_TOKEN_RE = re.compile(r"[^\W_]+", flags=re.UNICODE)
_CONTRACTION_MAP = {
    "i'll": "i will",
    "we'll": "we will",
    "i'm": "i am",
    "we're": "we are",
    "i've": "i have",
    "we've": "we have",
    "i'd": "i would",
    "we'd": "we would",
}
_CONTRACTION_RE = re.compile(r"\b(?:i|we)'(?:ll|m|re|ve|d)\b")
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
    text = title.casefold()
    if "'" in text or "’" in text:
        text = _CONTRACTION_RE.sub(
            lambda m: _CONTRACTION_MAP[m.group(0)], text.replace("’", "'")
        )
    return _TOKEN_RE.findall(text)


def _near_duplicate(left, right):
    if left == right:
        return True
    if min(len(left), len(right)) < 4:
        return False
    # A differing number (draft 1 vs draft 2, version, date) usually marks a
    # distinct item, not a rewording of the same one.
    if any(token.isdigit() for token in left ^ right):
        return False
    # A shared sentence frame is insufficient when the object, recipient
    # or action changes (even with a high overall token overlap).
    if left - right and right - left:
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

    def add(self, kind, tokens, payload, *, digit_sig=None, prefix=None):
        if not tokens:
            self._empty.setdefault(kind, []).append(payload)
            return
        entry_id = len(self._entries)
        self._entries.append((payload, tokens, len(tokens)))
        if digit_sig is None:
            digit_sig = frozenset(tok for tok in tokens if tok.isdigit())
        if prefix is None:
            prefix = self._prefix(tokens)
        bucket = self._postings.setdefault((kind, digit_sig), {})
        for tok in prefix:
            bucket.setdefault(tok, []).append(entry_id)

    def _matches_with_prefix(self, kind, tokens, *, digit_sig=None):
        if not tokens:
            return list(self._empty.get(kind, ())), None
        if digit_sig is None:
            digit_sig = frozenset(tok for tok in tokens if tok.isdigit())
        bucket = self._postings.get((kind, digit_sig))
        if not bucket:
            return [], None
        prefix = self._prefix(tokens)
        q_len = len(tokens)
        min_len = q_len * NEAR_DUPLICATE_SIMILARITY
        max_len = q_len / NEAR_DUPLICATE_SIMILARITY
        seen = set()
        matched = []
        for tok in prefix:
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
        return matched, prefix

    def matches(self, kind, tokens, *, digit_sig=None):
        matched, _ = self._matches_with_prefix(kind, tokens, digit_sig=digit_sig)
        return matched


def _expired(created_at, status, reference_now):
    if status == "expired":
        return True
    return reference_now is not None and reference_now - created_at > STALE_PENDING_SECONDS


def _recency_bonus(created_at, reference_now):
    if reference_now is None:
        return 0.0
    age_days = (reference_now - created_at) / 86400
    if age_days <= 1:
        return 3.0
    if age_days <= 7:
        return 2.0
    if age_days <= STALE_PENDING_DAYS:
        return 1.0
    return 0.0


def _base_score(
    kind,
    title,
    source_count,
    category_count,
    evidence_count,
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
    return round(score, 2)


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
    score = _base_score(
        kind,
        title,
        source_count,
        category_count,
        evidence_count,
        token_count=token_count,
    )
    score += _recency_bonus(created_at, reference_now)
    return round(score, 2)


# Match only the current author's text. Keep the originals in memory/Atlas.
_MAIL_END = re.compile(
    r"^(?:--+$|_{4,}$|(?:-+\s*)?(?:original message|forwarded message|begin forwarded message)"
    r"|on .{1,500} wrote:|from:\s|sent from my\b|get outlook for\b|"
    r"(?:best(?: regards)?|kind regards|regards|sincerely|cheers|thanks|thank you)[,!]?$)",
    re.I,
)
_EXAMPLE = re.compile(
    r"^(?:examples?|samples?|templates?|fixtures?|tests?|e\.g\.)\b|"
    r"\{\{|\[\s*(?:name|task|action|insert|date|your)\b|<[^>]+>|"
    r"^(?:#|//|/\*|\* @|[\x22“']|\w+\s*=)|\x60", re.I,
)
_DISCUSSION = re.compile(r"^(?:Title: )?(?:Issue|Pull Request|PR|Discussion) #\d+\b", re.I)
_REQUEST = re.compile(
    rf"^(?:(?:hi |hey )?@?[\w-]+,\s+)?(?:(?:could|can|would|will) you (?:please )?|"
    rf"please |i need you to |please could you )(?P<action>{_ACTION})\b", re.I,
)
_CANCEL = re.compile(
    r"^(?:please )?(?:cancel(?:led|ed)?|never ?mind|disregard|ignore (?:my |the )?"
    r"(?:previous|earlier|last)|no (?:longer )?need to|don['’]t (?:worry|send|review)|"
    r"(?:it|this|that|the .+?) (?:is |was )?(?:cancelled|canceled|no longer needed))\b", re.I,
)
_DONE = re.compile(
    r"^(?:done|completed|resolved|all set|(?:i|we)(?:['’]ve| have)? (?:already )?"
    r"(?:sent|shared|reviewed|finished|completed|submitted|approved|delivered|paid|signed)|"
    r"(?:it|this|that|the .+?) (?:is |was )?(?:done|complete|completed|resolved))\b", re.I,
)
_CORRECT = re.compile(
    r"^(?:correction|actually|change of plans?|make that|new deadline|updated? deadline|"
    r"(?:the )?(?:due date|deadline) (?:is|moved|changed)|rescheduled)\b[:,! ]*|\binstead\b", re.I,
)
_WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
_DATE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}|today|tomorrow|tonight|eod|"
    r"end of (?:the )?day|(?:next |this )?(?:" + "|".join(_WEEKDAYS) + r"))\b", re.I,
)
_TRAILING_DATE_PREP = re.compile(r"\b(?:by|on|before|due)\s*$", re.I)


def _due_date(sentence, timestamp):
    match = _DATE.search(sentence)
    if not match:
        return None
    value = match[0].lower()
    try:
        if value[0].isdigit():
            return datetime.strptime(value, "%Y-%m-%d" if "-" in value else "%m/%d/%Y").date().isoformat()
        today = datetime.fromtimestamp(timestamp, timezone.utc).date()
        weekday = value.split()[-1]
        days = int(value == "tomorrow")
        if weekday in _WEEKDAYS:
            days = _WEEKDAYS.index(weekday) - today.weekday()
            days = days + 7 if value.startswith("next ") else days % 7
        return (today + timedelta(days=days)).isoformat()
    except (ValueError, OverflowError):
        return None


def _sentences(text, mail=False):
    if mail and text.startswith("Subject:") and "\nBody:\n" in text:
        text = text.partition("\nBody:\n")[2]
    fenced = example = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if not line:
            example = False
        elif re.fullmatch(r"(?:examples?|samples?|templates?|fixtures?):", line, re.I):
            example = True
        if example or fenced or not line or line.startswith(">"):
            continue
        if mail and _MAIL_END.match(line):
            break
        if _EXAMPLE.search(line):
            continue
        for raw in _SPLIT_SENTENCES.split(line):
            sentence = " ".join(raw.split()).strip(" \t-*•")
            if sentence and len(sentence) <= 1000 and not _EXAMPLE.search(sentence):
                yield sentence


def _extract(text, mail=False):
    for sentence in _sentences(text, mail):
        if _CANCEL.match(sentence):
            yield "cancelled", sentence
        elif _DONE.match(sentence):
            yield "completed", sentence
        elif _CORRECT.search(sentence) and _DATE.search(sentence):
            yield "updated", sentence
        elif _ACTION_LABEL.match(sentence):
            yield "commitment", re.sub(
                r"^(?:todo|to-do|action item)\s*:\s*", "", sentence, flags=re.I
            )
        elif _REQUEST.match(sentence) or _COMMITMENT.match(sentence) or _FOLLOWUP.match(sentence):
            kind = "follow_up" if _FOLLOWUP.search(sentence) else "commitment"
            yield kind, sentence


def _metadata(raw, key):
    value = raw.get(key)
    return "" if value is None else _text(value, key, 500, required=False)


def _context(raw, category, source_id, now):
    account = _metadata(raw, "account")
    thread = next(
        (value.split()[0].strip("<>") for key in ("thread_id", "references_ids", "in_reply_to", "message_id")
         if (value := _metadata(raw, key))), ""
    )
    sender = _metadata(raw, "sender")
    receiver = _metadata(raw, "receiver")
    folder = _metadata(raw, "folder")
    outgoing = bool(re.search(r"(?:^|[/\.])sent(?: items| mail| messages)?$", folder, re.I))
    outgoing |= bool(account and "@" in account and parseaddr(sender)[1].casefold() == account.casefold())
    timestamp = _now({"now": raw.get("occurred_at", now)})
    # Legacy bare scan calls can still corroborate each other. Live events
    # always have provenance and never use global wording similarity.
    scoped = account or thread or sender or folder or category == "code" or "source_revision" in raw or "occurred_at" in raw
    scope = json.dumps([category, account, thread, None if thread else source_id]) if scoped else ""
    return scope, dict(account=account or None, thread_id=thread or None,
                       _sender=sender, _receiver=receiver, _outgoing=outgoing, _at=timestamp,
                       _dated=raw.get("occurred_at") is not None)


def _counterparty(context):
    value = context["_receiver"] if context["_outgoing"] else context["_sender"]
    return (parseaddr(value)[1] or value).casefold()


def _next_step(action, waiting, owner):
    if waiting:
        return f"Follow up with {owner} about “{action}”"
    return action[:1].upper() + action[1:]


def _intent(sentence, context):
    request = _REQUEST.match(sentence)
    inbound = not context["_outgoing"]
    waiting = not inbound if request else inbound and bool(context["_sender"])
    owner = (context["_sender"] if inbound else context["_receiver"]) or "recipient"
    action = sentence
    if request:
        action = sentence[request.start("action"):]
    elif match := _COMMITMENT.match(sentence):
        action = sentence[match.start("action"):]
    action = action.rstrip(".?! ")
    step = _next_step(action, waiting, owner)
    return dict(account=context["account"], thread_id=context["thread_id"],
                direction="waiting" if waiting else "mine", owner=owner if waiting else "me",
                next_step=step, due_date=_due_date(sentence, context["_at"]), amendment=None,
                _at=context["_at"], _action=action, _counterparty=_counterparty(context))


def _without_date(action):
    return _TRAILING_DATE_PREP.sub("", _DATE.sub("", action)).strip(" ,.")


def _action_key(intent):
    return (
        intent["direction"],
        intent["_counterparty"],
        _without_date(intent["_action"]).casefold(),
    )


def _match_amendment(records, sentence):
    # A standalone "done" is useful for one open request, dangerous for two.
    # Require distinguishing words when the reply names an object.
    words = set(re.findall(r"\w+", _DATE.sub("", sentence.casefold())))
    words -= set(
        "please it this that the my your our request no longer need to needed cancel cancelled "
        "canceled never mind nevermind disregard ignore previous earlier last done completed "
        "complete all set resolved i we ve have is was already sent shared reviewed finished "
        "submitted approved delivered paid signed correction actually instead by on make "
        "change of plans deadline updated new moved rescheduled due date changed".split()
    )
    matches = []
    for record in records:
        action = record["intent"].get("_action", record["title"])
        overlap = words.intersection(re.findall(r"\w+", action.casefold()))
        if overlap or not words:
            matches.append((len(overlap), record))
    if matches:
        best = max(score for score, _ in matches)
        winners = [record for score, record in matches if score == best]
        if len(winners) == 1:
            return winners[0]
    return None


def _apply_snapshot(db, item_id, title, intent):
    # Source changes never write reviewed_by/at or reverse a human review.
    amendment = intent["amendment"]
    status = amendment if amendment in ("cancelled", "completed") else "needs_review"
    db.execute(
        """UPDATE radar_items SET title=?,intent=?,
           status=CASE WHEN status IN ('accepted','dismissed') THEN status
                       WHEN status='expired' AND ?='needs_review' THEN status ELSE ? END
           WHERE id=?""",
        (title, json.dumps(intent), status, status, item_id),
    )


def _scan_scoped(db, actor, now, source, scope, context, candidates, subscription_id, *, replacement):
    category, source_id, source_title, _, url = source
    # Also recognize a pre-migration card when its original source is edited.
    prior = db.execute(
        """SELECT id,title,intent,created_at FROM radar_items
           WHERE (scope=? OR (scope='' AND id IN (
             SELECT item_id FROM radar_evidence WHERE category=? AND source_id=?)))
           AND status!='quarantined'""", (scope, category, source_id)
    )
    records = []
    for item_id, title, data, created in prior:
        intent = json.loads(data) or _intent(title, {**context, "_at": min(context["_at"], created)})
        records.append(dict(id=item_id, title=title, intent=intent))
    # A replaced source can stop containing an action. Retire only pending
    # cards supported exclusively by that source, never a corroborated card.
    withdrawn = set()
    if replacement:
        withdrawn = {row[0] for row in db.execute(
            """SELECT DISTINCT e.item_id FROM radar_evidence e
               JOIN radar_items i ON i.id=e.item_id
               WHERE e.category=? AND e.source_id=? AND i.status='needs_review'
                 AND i.scope=? AND NOT EXISTS (
                   SELECT 1 FROM radar_evidence other WHERE other.item_id=e.item_id
                   AND (other.category!=e.category OR other.source_id!=e.source_id))""",
            (category, source_id, scope),
        )}
    added = extracted = evidence_added = 0
    by_action = None
    for kind, sentence in candidates:
        if kind in ("cancelled", "completed", "updated"):
            participant = _counterparty(context)
            active = [
                r for r in records
                if r["intent"]["amendment"] not in ("completed", "cancelled")
                and r["intent"]["_counterparty"] == participant
            ]
            record = _match_amendment(active, sentence)
            if not record or context["_at"] < record["intent"]["_at"]:
                # An ambiguous amendment is not evidence of withdrawal.
                withdrawn.clear()
                continue
            intent = dict(record["intent"], amendment=kind, _at=context["_at"])
            title = record["title"]
            if kind == "updated":
                due = _due_date(sentence, context["_at"])
                if not due:
                    continue
                intent["due_date"] = due
                title = f"{_without_date(title)} by {due}"
                intent["_action"] = f"{_without_date(intent['_action'])} by {due}"
                intent["next_step"] = _next_step(
                    intent["_action"], intent["direction"] == "waiting", intent["owner"]
                )
                if by_action is not None:
                    old_key = _action_key(record["intent"])
                    new_key = _action_key(intent)
                    if new_key != old_key:
                        bucket = by_action.get(old_key)
                        if bucket:
                            remaining = [r for r in bucket if r is not record]
                            if remaining:
                                by_action[old_key] = remaining
                            else:
                                del by_action[old_key]
                        by_action.setdefault(new_key, []).append(record)
        else:
            intent = _intent(sentence, context)
            title = sentence
            if by_action is None:
                by_action = {}
                for r in records:
                    by_action.setdefault(_action_key(r["intent"]), []).append(r)
            key = _action_key(intent)
            matches = by_action.get(key, ())
            record = matches[0] if len(matches) == 1 else None
            if record:
                withdrawn.discard(record["id"])
                old = record["intent"]
                if old["_at"] > context["_at"] or old["amendment"] in ("completed", "cancelled"):
                    continue
                if old["due_date"] != intent["due_date"]:
                    intent["amendment"] = "updated"
                else:
                    intent, title = dict(old, _at=context["_at"]), record["title"]
            else:
                item_id = uuid.uuid4().hex
                db.execute(
                    """INSERT INTO radar_items
                       (id,kind,title,dedup_key,created_by,created_at,scope,intent)
                       VALUES(?,?,?,?,?,?,?,?)""",
                    (item_id, kind, title, item_id, actor, now, scope, json.dumps(intent)),
                )
                record = dict(id=item_id)
                records.append(record)
                by_action.setdefault(key, []).append(record)
                added += 1
        # Distinguish source time from a scan-time fallback without changing public revisions.
        intent["_dated"] = context["_dated"]
        extracted += 1
        withdrawn.discard(record["id"])
        record.update(title=title, intent=intent)
        db.execute("UPDATE radar_items SET scope=? WHERE id=? AND scope=''", (scope, record["id"]))
        _apply_snapshot(db, record["id"], title, intent)
        snapshot = json.dumps([title, intent])
        evidence_added += db.execute(
            """INSERT INTO radar_evidence
               (item_id,category,source_id,source_title,url,excerpt,subscription_id,snapshot)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(item_id,category,source_id,excerpt) DO UPDATE SET
               source_title=excluded.source_title,url=excluded.url,snapshot=excluded.snapshot
               WHERE source_title!=excluded.source_title OR url IS NOT excluded.url
                  OR snapshot IS NOT excluded.snapshot""",
            (record["id"], category, source_id, source_title, url, sentence, subscription_id, snapshot),
        ).rowcount
    db.executemany("UPDATE radar_items SET status='superseded' WHERE id=?",
                   [(item_id,) for item_id in withdrawn])
    return extracted, added, evidence_added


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


_INIT_LOCK = threading.Lock()
_INITIALIZED = set()


def _file_key(path):
    if path is None:
        return None
    try:
        st = os.stat(path)
        return (os.path.realpath(path), st.st_dev, st.st_ino)
    except OSError:
        return None


_STATS_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS radar_item_stats (
    item_id TEXT PRIMARY KEY REFERENCES radar_items(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    scope TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    source_count INTEGER NOT NULL,
    category_count INTEGER NOT NULL,
    evidence_count INTEGER NOT NULL,
    token_count INTEGER NOT NULL,
    base_score REAL NOT NULL,
    cluster_id TEXT,
    rank_base_score REAL NOT NULL
)""",
    "CREATE INDEX IF NOT EXISTS radar_item_stats_rank "
    "ON radar_item_stats(status, rank_base_score DESC, created_at DESC, item_id)",
    "CREATE INDEX IF NOT EXISTS radar_item_stats_base "
    "ON radar_item_stats(status, base_score DESC, created_at DESC, item_id)",
    "CREATE INDEX IF NOT EXISTS radar_item_stats_cluster "
    "ON radar_item_stats(cluster_id) WHERE cluster_id IS NOT NULL",
    """CREATE TABLE IF NOT EXISTS radar_stats_dirty (
    item_id TEXT PRIMARY KEY
)""",
    """CREATE TRIGGER IF NOT EXISTS radar_items_stats_ai
    AFTER INSERT ON radar_items
    BEGIN
        INSERT OR IGNORE INTO radar_stats_dirty(item_id) VALUES (NEW.id);
    END""",
    """CREATE TRIGGER IF NOT EXISTS radar_items_stats_au
    AFTER UPDATE OF kind, title, status, created_at, scope ON radar_items
    BEGIN
        INSERT OR IGNORE INTO radar_stats_dirty(item_id) VALUES (NEW.id);
    END""",
    """CREATE TRIGGER IF NOT EXISTS radar_items_stats_bd
    BEFORE DELETE ON radar_items
    BEGIN
        INSERT OR IGNORE INTO radar_stats_dirty(item_id)
        SELECT item_id FROM radar_item_stats
        WHERE cluster_id IS NOT NULL
          AND cluster_id = (SELECT cluster_id FROM radar_item_stats WHERE item_id = OLD.id);
        INSERT OR IGNORE INTO radar_stats_dirty(item_id) VALUES (OLD.id);
    END""",
    """CREATE TRIGGER IF NOT EXISTS radar_evidence_stats_ai
    AFTER INSERT ON radar_evidence
    BEGIN
        INSERT OR IGNORE INTO radar_stats_dirty(item_id) VALUES (NEW.item_id);
    END""",
    """CREATE TRIGGER IF NOT EXISTS radar_evidence_stats_au
    AFTER UPDATE OF item_id, category, source_id ON radar_evidence
    BEGIN
        INSERT OR IGNORE INTO radar_stats_dirty(item_id) VALUES (OLD.item_id);
        INSERT OR IGNORE INTO radar_stats_dirty(item_id) VALUES (NEW.item_id);
    END""",
    """CREATE TRIGGER IF NOT EXISTS radar_evidence_stats_ad
    AFTER DELETE ON radar_evidence
    BEGIN
        INSERT OR IGNORE INTO radar_stats_dirty(item_id) VALUES (OLD.item_id);
    END""",
)
_REQUIRED_STATS_TABLES = frozenset({"radar_item_stats", "radar_stats_dirty"})
_REQUIRED_STATS_INDEXES = frozenset(
    {"radar_item_stats_rank", "radar_item_stats_base", "radar_item_stats_cluster"}
)
_REQUIRED_STATS_TRIGGERS = frozenset(
    {
        "radar_items_stats_ai",
        "radar_items_stats_au",
        "radar_items_stats_bd",
        "radar_evidence_stats_ai",
        "radar_evidence_stats_au",
        "radar_evidence_stats_ad",
    }
)


def _cluster_evidence_stats(db, item_ids):
    if not item_ids:
        return (0, 0, 0)
    if len(item_ids) <= _EVIDENCE_CHUNK_SIZE:
        placeholders = ",".join("?" for _ in item_ids)
        row = db.execute(
            f"""SELECT COUNT(DISTINCT category || char(0) || source_id),
                       COUNT(DISTINCT category),
                       COUNT(*)
                FROM radar_evidence
                WHERE item_id IN ({placeholders})""",
            item_ids,
        ).fetchone()
        return (row[0], row[1], row[2]) if row else (0, 0, 0)
    sources = set()
    categories = set()
    count = 0
    for start in range(0, len(item_ids), _EVIDENCE_CHUNK_SIZE):
        chunk = item_ids[start : start + _EVIDENCE_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.execute(
            f"""SELECT category, source_id
                FROM radar_evidence
                WHERE item_id IN ({placeholders})""",
            chunk,
        ).fetchall()
        count += len(rows)
        for cat, sid in rows:
            sources.add((cat, sid))
            categories.add(cat)
    return len(sources), len(categories), count


def _connected_components(items_with_tokens):
    """Partition [(item_id, kind, frozenset_tokens), ...] into near-duplicate connected components."""
    n = len(items_with_tokens)
    if n <= 1:
        return [[item[0]] for item in items_with_tokens]

    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    buckets = {}
    for idx, (_iid, kind, tokens) in enumerate(items_with_tokens):
        digit_sig = frozenset(tok for tok in tokens if tok.isdigit())
        buckets.setdefault((kind, digit_sig), []).append(idx)

    for (kind, digit_sig), indices in buckets.items():
        if len(indices) <= 1:
            continue
        matcher = _NearDuplicateIndex(items_with_tokens[i][2] for i in indices)
        for i in indices:
            tokens = items_with_tokens[i][2]
            matched, prefix = matcher._matches_with_prefix(
                kind, tokens, digit_sig=digit_sig
            )
            for m_idx in matched:
                union(i, m_idx)
            matcher.add(kind, tokens, i, digit_sig=digit_sig, prefix=prefix)

    groups = {}
    for idx, (iid, _kind, _tokens) in enumerate(items_with_tokens):
        groups.setdefault(find(idx), []).append(iid)
    return list(groups.values())


def _apply_cluster_assignments(db, components, item_meta):
    """Write cluster_id and rank_base_score for each connected component."""
    updates = []
    for comp in components:
        if len(comp) <= 1:
            iid = comp[0]
            meta = item_meta[iid]
            updates.append((None, meta["base_score"], iid))
        else:
            cluster_id = min(comp)
            c_sources, c_categories, c_count = _cluster_evidence_stats(db, comp)
            for iid in comp:
                meta = item_meta[iid]
                rank_base = _base_score(
                    meta["kind"],
                    meta["title"],
                    c_sources,
                    c_categories,
                    c_count,
                    token_count=meta["token_count"],
                )
                updates.append((cluster_id, rank_base, iid))
    if updates:
        db.executemany(
            "UPDATE radar_item_stats SET cluster_id=?, rank_base_score=? WHERE item_id=?",
            updates,
        )


def _backfill_item_stats(db):
    """Populate radar_item_stats for all existing rows and clear radar_stats_dirty."""
    rows = db.execute(
        "SELECT id, kind, title, status, created_at, scope FROM radar_items"
    ).fetchall()
    db.execute("DELETE FROM radar_item_stats")
    if not rows:
        db.execute("DELETE FROM radar_stats_dirty")
        return

    ev_stats = {}
    for item_id, sources, categories, count in db.execute(
        """SELECT item_id,
                  COUNT(DISTINCT category || char(0) || source_id),
                  COUNT(DISTINCT category),
                  COUNT(*)
           FROM radar_evidence
           GROUP BY item_id"""
    ).fetchall():
        ev_stats[item_id] = (sources, categories, count)

    stat_rows = []
    pending_unscoped = []
    item_meta = {}
    for item_id, kind, title, status, created_at, scope in rows:
        sources, categories, count = ev_stats.get(item_id, (0, 0, 0))
        toks = _tokens(title)
        token_count = len(toks)
        base = _base_score(
            kind, title, sources, categories, count, token_count=token_count
        )
        stat_rows.append(
            (
                item_id,
                status,
                scope,
                created_at,
                sources,
                categories,
                count,
                token_count,
                base,
                None,
                base,
            )
        )
        if not scope and status in ("needs_review", "expired"):
            pending_unscoped.append((item_id, kind, frozenset(toks)))
            item_meta[item_id] = {
                "kind": kind,
                "title": title,
                "token_count": token_count,
                "base_score": base,
            }

    db.executemany(
        """INSERT INTO radar_item_stats
           (item_id, status, scope, created_at, source_count, category_count,
            evidence_count, token_count, base_score, cluster_id, rank_base_score)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        stat_rows,
    )
    if len(pending_unscoped) > 1:
        components = _connected_components(pending_unscoped)
        multi = [comp for comp in components if len(comp) > 1]
        if multi:
            _apply_cluster_assignments(db, multi, item_meta)
    db.execute("DELETE FROM radar_stats_dirty")


def _sync_dirty_stats(
    db, *, item_ids=None, precomputed_tokens=None, skip_cluster_match_ids=None
):
    """Synchronize radar_item_stats for items in radar_stats_dirty and clear them."""
    if item_ids is None:
        dirty_ids = [
            row[0]
            for row in db.execute("SELECT item_id FROM radar_stats_dirty").fetchall()
        ]
    else:
        unique_ids = list(dict.fromkeys(item_ids))
        dirty_ids = []
        for start in range(0, len(unique_ids), _EVIDENCE_CHUNK_SIZE):
            chunk = unique_ids[start : start + _EVIDENCE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            dirty_ids.extend(
                row[0]
                for row in db.execute(
                    f"SELECT item_id FROM radar_stats_dirty WHERE item_id IN ({placeholders})",
                    chunk,
                ).fetchall()
            )
    if not dirty_ids:
        return

    if precomputed_tokens is None:
        precomputed_tokens = {}
    if skip_cluster_match_ids is None:
        skip_cluster_match_ids = ()
    skip_set = (
        skip_cluster_match_ids
        if isinstance(skip_cluster_match_ids, (set, frozenset))
        else set(skip_cluster_match_ids)
    )

    # Capture any existing clusters touched by dirty items before updating them.
    old_cluster_ids = set()
    for start in range(0, len(dirty_ids), _EVIDENCE_CHUNK_SIZE):
        chunk = dirty_ids[start : start + _EVIDENCE_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        for (cid,) in db.execute(
            f"""SELECT DISTINCT cluster_id FROM radar_item_stats
                WHERE item_id IN ({placeholders}) AND cluster_id IS NOT NULL""",
            chunk,
        ).fetchall():
            old_cluster_ids.add(cid)

    old_peer_ids = set()
    if old_cluster_ids:
        cluster_list = list(old_cluster_ids)
        for start in range(0, len(cluster_list), _EVIDENCE_CHUNK_SIZE):
            chunk = cluster_list[start : start + _EVIDENCE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            for (iid,) in db.execute(
                f"SELECT item_id FROM radar_item_stats WHERE cluster_id IN ({placeholders})",
                chunk,
            ).fetchall():
                old_peer_ids.add(iid)

    # Fetch current radar_items rows for dirty_ids.
    current_rows = {}
    for start in range(0, len(dirty_ids), _EVIDENCE_CHUNK_SIZE):
        chunk = dirty_ids[start : start + _EVIDENCE_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        for row in db.execute(
            f"""SELECT id, kind, title, status, created_at, scope
                FROM radar_items WHERE id IN ({placeholders})""",
            chunk,
        ).fetchall():
            current_rows[row[0]] = row

    deleted_ids = [iid for iid in dirty_ids if iid not in current_rows]
    for start in range(0, len(deleted_ids), _DELETE_CHUNK_SIZE):
        chunk = deleted_ids[start : start + _DELETE_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        db.execute(
            f"DELETE FROM radar_item_stats WHERE item_id IN ({placeholders})", chunk
        )

    existing_ids = list(current_rows.keys())
    ev_stats = _evidence_stats_by_items(db, existing_ids) if existing_ids else {}

    upserts = []
    dirty_pending_unscoped = {}
    dirty_tokens = {}
    for item_id, row in current_rows.items():
        _id, kind, title, status, created_at, scope = row
        sources, categories, count = ev_stats.get(item_id, (0, 0, 0))
        cached = precomputed_tokens.get(item_id)
        if cached is not None:
            token_count, token_set = cached
        else:
            toks = _tokens(title)
            token_count = len(toks)
            token_set = frozenset(toks)
        base = _base_score(
            kind, title, sources, categories, count, token_count=token_count
        )
        upserts.append(
            (
                item_id,
                status,
                scope,
                created_at,
                sources,
                categories,
                count,
                token_count,
                base,
                None,
                base,
            )
        )
        if not scope and status in ("needs_review", "expired"):
            dirty_pending_unscoped[item_id] = {
                "kind": kind,
                "title": title,
                "token_count": token_count,
                "base_score": base,
            }
            dirty_tokens[item_id] = token_set

    if upserts:
        db.executemany(
            """INSERT INTO radar_item_stats
               (item_id, status, scope, created_at, source_count, category_count,
                evidence_count, token_count, base_score, cluster_id, rank_base_score)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(item_id) DO UPDATE SET
                   status=excluded.status,
                   scope=excluded.scope,
                   created_at=excluded.created_at,
                   source_count=excluded.source_count,
                   category_count=excluded.category_count,
                   evidence_count=excluded.evidence_count,
                   token_count=excluded.token_count,
                   base_score=excluded.base_score,
                   cluster_id=excluded.cluster_id,
                   rank_base_score=excluded.rank_base_score""",
            upserts,
        )

    # Reconcile unscoped clusters for any pending unscoped dirty items not guaranteed
    # to be singletons, plus any surviving peers of touched clusters.
    need_match = [
        iid for iid in dirty_pending_unscoped if iid not in skip_set
    ]
    surviving_peers = old_peer_ids - set(deleted_ids)
    # Remove non-pending or now-scoped items from surviving_peers.
    if surviving_peers:
        peer_list = list(surviving_peers)
        peer_meta = {}
        for start in range(0, len(peer_list), _EVIDENCE_CHUNK_SIZE):
            chunk = peer_list[start : start + _EVIDENCE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            for iid, kind, title, status, scope, tc, bs in db.execute(
                f"""SELECT i.id, i.kind, i.title, i.status, i.scope,
                           s.token_count, s.base_score
                    FROM radar_items i
                    JOIN radar_item_stats s ON s.item_id = i.id
                    WHERE i.id IN ({placeholders})""",
                chunk,
            ).fetchall():
                if not scope and status in ("needs_review", "expired"):
                    peer_meta[iid] = {
                        "kind": kind,
                        "title": title,
                        "token_count": tc,
                        "base_score": bs,
                    }
        surviving_peers = set(peer_meta.keys())
    else:
        peer_meta = {}

    if need_match:
        # Find connected components reachable from need_match among pending unscoped items
        # of the same kind.
        by_kind = {}
        for iid in need_match:
            by_kind.setdefault(dirty_pending_unscoped[iid]["kind"], []).append(iid)

        component_ids = set(surviving_peers) | set(need_match)
        for kind, seed_ids in by_kind.items():
            kind_rows = db.execute(
                """SELECT id, title FROM radar_items
                   WHERE status IN ('needs_review','expired') AND scope='' AND kind=?""",
                (kind,),
            ).fetchall()
            if len(kind_rows) <= 1:
                continue
            seed_set = set(seed_ids)
            queue = deque()
            remaining = []
            for cand_id, cand_title in kind_rows:
                toks = dirty_tokens.get(cand_id)
                if toks is None:
                    toks = frozenset(_tokens(cand_title))
                    dirty_tokens[cand_id] = toks
                if cand_id in seed_set:
                    queue.append((toks, len(toks)))
                else:
                    remaining.append((cand_id, toks, len(toks)))
            while queue and remaining:
                curr_tokens, curr_len = queue.popleft()
                if curr_len < 4:
                    next_rem = []
                    for cand in remaining:
                        if cand[1] == curr_tokens:
                            component_ids.add(cand[0])
                            queue.append((cand[1], cand[2]))
                        else:
                            next_rem.append(cand)
                    remaining = next_rem
                    continue
                curr_digits = frozenset(t for t in curr_tokens if t.isdigit())
                min_len = curr_len * NEAR_DUPLICATE_SIMILARITY
                max_len = curr_len / NEAR_DUPLICATE_SIMILARITY
                next_rem = []
                for cand in remaining:
                    cid, ctoks, clen = cand
                    if (
                        min_len <= clen <= max_len
                        and (ctoks <= curr_tokens or curr_tokens <= ctoks)
                        and frozenset(t for t in ctoks if t.isdigit()) == curr_digits
                        and _near_duplicate(curr_tokens, ctoks)
                    ):
                        component_ids.add(cid)
                        queue.append((ctoks, clen))
                    else:
                        next_rem.append(cand)
                remaining = next_rem

        # Also include any existing cluster peers of newly discovered component_ids.
        comp_list = list(component_ids)
        extra_clusters = set()
        for start in range(0, len(comp_list), _EVIDENCE_CHUNK_SIZE):
            chunk = comp_list[start : start + _EVIDENCE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            for (cid,) in db.execute(
                f"""SELECT DISTINCT cluster_id FROM radar_item_stats
                    WHERE item_id IN ({placeholders}) AND cluster_id IS NOT NULL""",
                chunk,
            ).fetchall():
                extra_clusters.add(cid)
        if extra_clusters:
            eclist = list(extra_clusters)
            for start in range(0, len(eclist), _EVIDENCE_CHUNK_SIZE):
                chunk = eclist[start : start + _EVIDENCE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                for (iid,) in db.execute(
                    f"SELECT item_id FROM radar_item_stats WHERE cluster_id IN ({placeholders})",
                    chunk,
                ).fetchall():
                    component_ids.add(iid)

        # Hydrate metadata for all component_ids.
        missing_meta = [
            iid
            for iid in component_ids
            if iid not in dirty_pending_unscoped and iid not in peer_meta
        ]
        if missing_meta:
            for start in range(0, len(missing_meta), _EVIDENCE_CHUNK_SIZE):
                chunk = missing_meta[start : start + _EVIDENCE_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                for iid, kind, title, status, scope, tc, bs in db.execute(
                    f"""SELECT i.id, i.kind, i.title, i.status, i.scope,
                               s.token_count, s.base_score
                        FROM radar_items i
                        JOIN radar_item_stats s ON s.item_id = i.id
                        WHERE i.id IN ({placeholders})""",
                    chunk,
                ).fetchall():
                    if not scope and status in ("needs_review", "expired"):
                        peer_meta[iid] = {
                            "kind": kind,
                            "title": title,
                            "token_count": tc,
                            "base_score": bs,
                        }

        all_meta = {**peer_meta, **dirty_pending_unscoped}
        items_with_tokens = []
        for iid in component_ids:
            meta = all_meta.get(iid)
            if meta is None:
                continue
            toks = dirty_tokens.get(iid)
            if toks is None:
                toks = frozenset(_tokens(meta["title"]))
            items_with_tokens.append((iid, meta["kind"], toks))
        if items_with_tokens:
            components = _connected_components(items_with_tokens)
            _apply_cluster_assignments(db, components, all_meta)
    elif surviving_peers:
        # No new cross-cluster matching needed; just re-partition surviving peers
        # of touched old clusters (e.g. after review/forget/promotion to scoped).
        items_with_tokens = []
        for iid, meta in peer_meta.items():
            toks = dirty_tokens.get(iid)
            if toks is None:
                toks = frozenset(_tokens(meta["title"]))
            items_with_tokens.append((iid, meta["kind"], toks))
        if items_with_tokens:
            components = _connected_components(items_with_tokens)
            _apply_cluster_assignments(db, components, peer_meta)

    for start in range(0, len(dirty_ids), _DELETE_CHUNK_SIZE):
        chunk = dirty_ids[start : start + _DELETE_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        db.execute(
            f"DELETE FROM radar_stats_dirty WHERE item_id IN ({placeholders})", chunk
        )


def _ensure_schema(db, path=None):
    key = _file_key(path)
    if key is not None:
        with _INIT_LOCK:
            if key in _INITIALIZED:
                return
    with _INIT_LOCK:
        key = _file_key(path)
        if key is not None and key in _INITIALIZED:
            return
        # Keep the additive indexes and stats tables compatible with deployed v2 read-only clients.
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > _SCHEMA_VERSION:
            return
        try:
            db.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        item_indexes = (
            {row[1] for row in db.execute("PRAGMA index_list(radar_items)")}
            if version == _SCHEMA_VERSION
            else set()
        )
        evidence_indexes = (
            {row[1] for row in db.execute("PRAGMA index_list(radar_evidence)")}
            if version == _SCHEMA_VERSION
            else set()
        )
        existing_objects = (
            {
                (row[0], row[1])
                for row in db.execute(
                    "SELECT type, name FROM sqlite_master "
                    "WHERE type IN ('table', 'index', 'trigger')"
                )
            }
            if version == _SCHEMA_VERSION
            else set()
        )
        existing_tables = {name for typ, name in existing_objects if typ == "table"}
        existing_indexes = {name for typ, name in existing_objects if typ == "index"}
        existing_triggers = {name for typ, name in existing_objects if typ == "trigger"}
        has_additive_indexes = (
            version == _SCHEMA_VERSION
            and {"radar_items_reviewed", "radar_items_pending_scope"} <= item_indexes
            and "radar_evidence_stats" in evidence_indexes
            and _REQUIRED_STATS_TABLES <= existing_tables
            and _REQUIRED_STATS_INDEXES <= existing_indexes
            and _REQUIRED_STATS_TRIGGERS <= existing_triggers
        )
        if not has_additive_indexes:
            db.execute("BEGIN IMMEDIATE")
            try:
                had_stats_table = (
                    db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='radar_item_stats'"
                    ).fetchone()
                    is not None
                )
                if db.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
                    for stmt in _SCHEMA_STATEMENTS:
                        db.execute(stmt)
                    db.execute("ALTER TABLE radar_items ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
                    db.execute("ALTER TABLE radar_items ADD COLUMN intent TEXT NOT NULL DEFAULT '{}'")
                    db.execute("CREATE INDEX radar_scope ON radar_items(scope)")
                    db.execute("ALTER TABLE radar_evidence ADD COLUMN snapshot TEXT")
                    db.execute("""CREATE TABLE radar_versions (
                        category TEXT NOT NULL, source_id TEXT NOT NULL, revision INTEGER NOT NULL,
                        PRIMARY KEY(category,source_id))""")
                    # Legacy code file candidates lack typed metadata. The GitHub
                    # worker's issue/PR titles identify the discussions to retain.
                    db.create_function("discussion", 1, lambda title: bool(_DISCUSSION.match(title)))
                    db.create_function("sample", 1, lambda text: bool(_EXAMPLE.search(text) or text.startswith(">")))
                    db.execute("""UPDATE radar_items SET status='quarantined'
                        WHERE status IN ('needs_review','expired')
                        AND id IN (SELECT item_id FROM radar_evidence
                                   GROUP BY item_id
                                   HAVING max((category!='code' OR discussion(source_title)) AND NOT sample(excerpt))=0)""")
                    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                db.execute("CREATE INDEX IF NOT EXISTS radar_items_reviewed ON radar_items(status, reviewed_at)")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS radar_items_pending_scope "
                    "ON radar_items(status, scope, kind, created_at DESC, id)"
                )
                db.execute(
                    "CREATE INDEX IF NOT EXISTS radar_evidence_stats "
                    "ON radar_evidence(item_id, category, source_id)"
                )
                for stmt in _STATS_SCHEMA_STATEMENTS:
                    db.execute(stmt)
                if not had_stats_table:
                    _backfill_item_stats(db)
                else:
                    _sync_dirty_stats(db)
                db.execute("COMMIT")
            except BaseException:
                _rollback_quietly(db)
                raise
        key = _file_key(path)
        if key is not None:
            _INITIALIZED.add(key)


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


def _evidence_stats_by_items(db, item_ids):
    if not item_ids:
        return {}
    stats = {item_id: (0, 0, 0) for item_id in item_ids}
    for start in range(0, len(item_ids), _EVIDENCE_CHUNK_SIZE):
        chunk = item_ids[start : start + _EVIDENCE_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        rows = db.execute(
            f"""SELECT item_id,
                       COUNT(DISTINCT category || char(0) || source_id),
                       COUNT(DISTINCT category),
                       COUNT(*)
                FROM radar_evidence
                WHERE item_id IN ({placeholders})
                GROUP BY item_id""",
            chunk,
        ).fetchall()
        for item_id, sources, categories, count in rows:
            stats[item_id] = (sources, categories, count)
    return stats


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
    intent = json.loads(row[6])
    if not intent:
        intent = _intent(row[2], _context({}, "", "", row[4])[1])
    fields = {key: value for key, value in intent.items() if not key.startswith("_")}
    revision = hashlib.sha256(json.dumps(
        [row[1], row[2], fields, evidence], sort_keys=True
    ).encode()).hexdigest()
    return {
        **fields,
        "revision": revision,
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


def _consolidate_rows(rows, evidence_stats, reference_now, *, consolidate=True, token_counts=None, scores=None):
    if token_counts is None:
        token_counts = {}
    if scores is None:
        scores = {}
    token_sets = {}
    for row in rows:
        item_id = row[0]
        toks = _tokens(row[2])
        token_counts[item_id] = len(toks)
        if consolidate and not row[5]:
            token_sets[item_id] = frozenset(toks)
        sources, categories, count = evidence_stats.get(item_id, (0, 0, 0))
        scores[item_id] = _score(
            row[1],
            row[2],
            sources,
            categories,
            count,
            row[4],
            reference_now,
            token_count=token_counts[item_id],
        )

    ranked = sorted(
        rows,
        key=lambda row: (
            _expired(row[4], row[3], reference_now),
            -scores[row[0]],
            -row[4],
            row[0],
        ),
    )
    # Consolidate near duplicates under the highest-ranked member. Every
    # member stays in the database and is named in duplicate_ids, so human
    # review by id still reaches each original suggestion.
    if consolidate:
        bucket_counts = {}
        digit_sigs = {}
        for row in ranked:
            if row[5]:
                continue
            item_id = row[0]
            tokens = token_sets[item_id]
            digit_sig = frozenset(tok for tok in tokens if tok.isdigit())
            bucket_key = (row[1], digit_sig)
            digit_sigs[item_id] = (digit_sig, bucket_key)
            bucket_counts[bucket_key] = bucket_counts.get(bucket_key, 0) + 1

        multi_token_sets = [
            token_sets[row[0]]
            for row in ranked
            if not row[5] and bucket_counts[digit_sigs[row[0]][1]] > 1
        ]
        matcher = _NearDuplicateIndex(multi_token_sets) if multi_token_sets else None
        groups = []
        for row in ranked:
            if row[5]:
                # Scoped events are reconciled at ingestion only.
                groups.append([row])
                continue
            item_id = row[0]
            digit_sig, bucket_key = digit_sigs[item_id]
            if bucket_counts[bucket_key] == 1:
                groups.append([row])
                continue
            tokens = token_sets[item_id]
            matched_groups, prefix = matcher._matches_with_prefix(
                row[1], tokens, digit_sig=digit_sig
            )
            if matched_groups:
                groups[min(matched_groups)].append(row)
            else:
                group_idx = len(groups)
                groups.append([row])
                matcher.add(
                    row[1], tokens, group_idx, digit_sig=digit_sig, prefix=prefix
                )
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


def _ranked_pending_full_scan(
    db, reference_now, limit, *, include_expired=False, consolidate=True, exclude=None
):
    if reference_now is not None:
        stale_cutoff = reference_now - STALE_PENDING_SECONDS
        counts_sql = (
            "SELECT COALESCE(SUM(CASE WHEN status = 'expired' OR created_at < ? THEN 1 ELSE 0 END), 0) AS expired_total, "
            "COUNT(*) AS total_count "
            "FROM radar_items WHERE status IN ('needs_review', 'expired')"
        )
        counts_params = (stale_cutoff,)
    else:
        stale_cutoff = None
        counts_sql = (
            "SELECT COALESCE(SUM(CASE WHEN status = 'expired' THEN 1 ELSE 0 END), 0) AS expired_total, "
            "COUNT(*) AS total_count "
            "FROM radar_items WHERE status IN ('needs_review', 'expired')"
        )
        counts_params = ()

    if include_expired:
        visible_where = "status IN ('needs_review', 'expired')"
        visible_params = ()
    elif stale_cutoff is not None:
        visible_where = "status = 'needs_review' AND created_at >= ?"
        visible_params = (stale_cutoff,)
    else:
        visible_where = "status = 'needs_review'"
        visible_params = ()

    fetched = db.execute(
        f"""WITH counts AS ({counts_sql}),
                 visible AS (
                     SELECT id, kind, title, status, created_at, scope, intent
                     FROM radar_items
                     WHERE {visible_where}
                 ),
                 stats AS (
                     SELECT e.item_id,
                            COUNT(DISTINCT e.category || char(0) || e.source_id) AS source_count,
                            COUNT(DISTINCT e.category) AS category_count,
                            COUNT(*) AS evidence_count
                     FROM radar_evidence e
                     WHERE e.item_id IN (SELECT id FROM visible)
                     GROUP BY e.item_id
                 )
            SELECT c.expired_total, c.total_count,
                   v.id, v.kind, v.title, v.status, v.created_at, v.scope, v.intent,
                   COALESCE(s.source_count, 0),
                   COALESCE(s.category_count, 0),
                   COALESCE(s.evidence_count, 0)
            FROM counts c
            LEFT JOIN visible v ON 1=1
            LEFT JOIN stats s ON s.item_id = v.id""",
        (*counts_params, *visible_params),
    ).fetchall()

    expired_total, total_count = fetched[0][0], fetched[0][1]
    active_total = total_count - expired_total
    if fetched[0][2] is None:
        return [], active_total, expired_total

    visible = []
    evidence_stats = {}
    for entry in fetched:
        row = entry[2:9]
        visible.append(row)
        evidence_stats[row[0]] = (entry[9], entry[10], entry[11])

    heap = []
    token_counts = {}
    if consolidate:
        unscoped_rows = []
        for row in visible:
            if row[5]:
                sources, categories, count = evidence_stats.get(row[0], (0, 0, 0))
                score = _score(
                    row[1],
                    row[2],
                    sources,
                    categories,
                    count,
                    row[4],
                    reference_now,
                )
                heap.append(
                    (
                        _expired(row[4], row[3], reference_now),
                        -score,
                        -row[4],
                        row[0],
                        row,
                        None,
                        score,
                        [row],
                        True,
                    )
                )
            else:
                unscoped_rows.append(row)
        if unscoped_rows:
            individual_scores = {}
            unscoped_groups = _consolidate_rows(
                unscoped_rows,
                evidence_stats,
                reference_now,
                consolidate=True,
                token_counts=token_counts,
                scores=individual_scores,
            )
            for group in unscoped_groups:
                canonical = group[0]
                canonical_id = canonical[0]
                if len(group) > 1:
                    sum_sources = 0
                    sum_categories = 0
                    sum_count = 0
                    for member in group:
                        m_sources, m_categories, m_count = evidence_stats.get(
                            member[0], (0, 0, 0)
                        )
                        sum_sources += m_sources
                        sum_categories += m_categories
                        sum_count += m_count
                    upper_bound = _score(
                        canonical[1],
                        canonical[2],
                        sum_sources,
                        sum_categories,
                        sum_count,
                        canonical[4],
                        reference_now,
                        token_count=token_counts[canonical_id],
                    )
                    heap.append(
                        (
                            _expired(canonical[4], canonical[3], reference_now),
                            -upper_bound,
                            -canonical[4],
                            canonical_id,
                            canonical,
                            None,
                            upper_bound,
                            group,
                            False,
                        )
                    )
                else:
                    group_score = individual_scores[canonical_id]
                    heap.append(
                        (
                            _expired(canonical[4], canonical[3], reference_now),
                            -group_score,
                            -canonical[4],
                            canonical_id,
                            canonical,
                            None,
                            group_score,
                            group,
                            True,
                        )
                    )
    else:
        for row in visible:
            sources, categories, count = evidence_stats.get(row[0], (0, 0, 0))
            score = _score(
                row[1],
                row[2],
                sources,
                categories,
                count,
                row[4],
                reference_now,
            )
            heap.append(
                (
                    _expired(row[4], row[3], reference_now),
                    -score,
                    -row[4],
                    row[0],
                    row,
                    None,
                    score,
                    [row],
                    True,
                )
            )

    heapq.heapify(heap)
    page = []
    while len(page) < limit and heap:
        needed = limit - len(page)
        batch = []
        while len(batch) < needed and heap:
            entry = heapq.heappop(heap)
            (
                expired,
                _neg_score,
                neg_created,
                canonical_id,
                canonical,
                evidence,
                group_score,
                group,
                is_exact,
            ) = entry
            if not is_exact:
                member_ids = [member[0] for member in group]
                group_evidence = _evidence_by_items(db, member_ids)
                merged_evidence = _merge_evidence(group, group_evidence)
                sources, categories, count = _evidence_stats(merged_evidence)
                exact_score = _score(
                    canonical[1],
                    canonical[2],
                    sources,
                    categories,
                    count,
                    canonical[4],
                    reference_now,
                    token_count=token_counts[canonical_id],
                )
                heapq.heappush(
                    heap,
                    (
                        expired,
                        -exact_score,
                        neg_created,
                        canonical_id,
                        canonical,
                        merged_evidence,
                        exact_score,
                        group,
                        True,
                    ),
                )
                continue
            batch.append(entry)
        missing_ids = [entry[3] for entry in batch if entry[5] is None]
        hydrated = _evidence_by_items(db, missing_ids) if missing_ids else {}
        for _, _, _, canonical_id, canonical, evidence, group_score, group, _ in batch:
            item_evidence = (
                evidence if evidence is not None else hydrated.get(canonical_id, [])
            )
            item = _public_item(
                canonical,
                item_evidence,
                reference_now,
                score=group_score,
                duplicate_ids=[member[0] for member in group[1:]],
            )
            if exclude and exclude.get(canonical_id) == item["revision"]:
                continue
            page.append(item)
            if len(page) >= limit:
                break
    return page, active_total, expired_total


def _band_where_clause(status_val, min_created, max_created_excl):
    clauses = ["s.status = ?"]
    params = [status_val]
    if min_created is not None:
        clauses.append("s.created_at >= ?")
        params.append(min_created)
    if max_created_excl is not None:
        clauses.append("s.created_at < ?")
        params.append(max_created_excl)
    return " AND ".join(clauses), params


def _ranked_pending(db, reference_now, limit, *, include_expired=False, consolidate=True, exclude=None):
    """Return (page, active_total, expired_total) for pending suggestions.

    Expiry uses the current clock and also honours the materialized
    'expired' status written by scan sweeps. Rows are never deleted here.
    """
    if reference_now is not None:
        stale_cutoff = reference_now - STALE_PENDING_SECONDS
        counts_sql = (
            "SELECT COALESCE(SUM(CASE WHEN status = 'expired' OR created_at < ? THEN 1 ELSE 0 END), 0) AS expired_total, "
            "COUNT(*) AS total_count, "
            "EXISTS(SELECT 1 FROM radar_stats_dirty) AS has_dirty "
            "FROM radar_items WHERE status IN ('needs_review', 'expired')"
        )
        counts_params = (stale_cutoff,)
    else:
        stale_cutoff = None
        counts_sql = (
            "SELECT COALESCE(SUM(CASE WHEN status = 'expired' THEN 1 ELSE 0 END), 0) AS expired_total, "
            "COUNT(*) AS total_count, "
            "EXISTS(SELECT 1 FROM radar_stats_dirty) AS has_dirty "
            "FROM radar_items WHERE status IN ('needs_review', 'expired')"
        )
        counts_params = ()

    if limit <= 0:
        expired_total, total_count, _has_dirty = db.execute(
            counts_sql, counts_params
        ).fetchone()
        return [], total_count - expired_total, expired_total

    score_col = "rank_base_score" if consolidate else "base_score"
    if reference_now is not None:
        cutoff_1d = reference_now - 86400
        cutoff_7d = reference_now - 7 * 86400
        bands = [
            (0, "needs_review", False, 3.0, cutoff_1d, None),
            (1, "needs_review", False, 2.0, cutoff_7d, cutoff_1d),
            (2, "needs_review", False, 1.0, stale_cutoff, cutoff_7d),
        ]
        if include_expired:
            bands.extend(
                [
                    (3, "needs_review", True, 0.0, None, stale_cutoff),
                    (4, "expired", True, 3.0, cutoff_1d, None),
                    (5, "expired", True, 2.0, cutoff_7d, cutoff_1d),
                    (6, "expired", True, 1.0, stale_cutoff, cutoff_7d),
                    (7, "expired", True, 0.0, None, stale_cutoff),
                ]
            )
    else:
        bands = [(0, "needs_review", False, 0.0, None, None)]
        if include_expired:
            bands.append((1, "expired", True, 0.0, None, None))

    init_k = min(limit + (len(exclude) if exclude else 0), MAX_LIMIT)
    cte_parts = [f"counts AS ({counts_sql})"]
    query_params = list(counts_params)
    union_parts = []
    for band_idx, status_val, _exp, _bonus, min_c, max_c in bands:
        where_sql, wparams = _band_where_clause(status_val, min_c, max_c)
        cte_parts.append(
            f"""band_{band_idx} AS (
                SELECT {band_idx} AS band_id,
                       i.id, i.kind, i.title, i.status, i.created_at, i.scope, i.intent,
                       s.base_score, s.cluster_id, s.rank_base_score
                FROM radar_item_stats s
                JOIN radar_items i ON i.id = s.item_id
                WHERE {where_sql}
                ORDER BY s.{score_col} DESC, s.created_at DESC, s.item_id ASC
                LIMIT ?
            )"""
        )
        query_params.extend(wparams)
        query_params.append(init_k)
        union_parts.append(f"SELECT * FROM band_{band_idx}")

    cte_parts.append(f"candidates AS ({' UNION ALL '.join(union_parts)})")
    fetched = db.execute(
        f"""WITH {', '.join(cte_parts)}
            SELECT c.expired_total, c.total_count, c.has_dirty,
                   cand.band_id,
                   cand.id, cand.kind, cand.title, cand.status, cand.created_at, cand.scope, cand.intent,
                   cand.base_score, cand.cluster_id, cand.rank_base_score
            FROM counts c
            LEFT JOIN candidates cand ON 1=1""",
        query_params,
    ).fetchall()

    expired_total, total_count, has_dirty = fetched[0][0], fetched[0][1], fetched[0][2]
    if has_dirty:
        return _ranked_pending_full_scan(
            db,
            reference_now,
            limit,
            include_expired=include_expired,
            consolidate=consolidate,
            exclude=exclude,
        )

    active_total = total_count - expired_total
    if fetched[0][4] is None:
        return [], active_total, expired_total

    if include_expired:
        visible_where = "i.status IN ('needs_review', 'expired')"
        visible_params = ()
    elif stale_cutoff is not None:
        visible_where = "i.status = 'needs_review' AND i.created_at >= ?"
        visible_params = (stale_cutoff,)
    else:
        visible_where = "i.status = 'needs_review'"
        visible_params = ()

    band_meta = {b[0]: b for b in bands}
    band_counts = {b[0]: 0 for b in bands}
    band_last = {}
    heap = []
    expanded_clusters = set()

    def _push_band_row(band_idx, row_tuple):
        item_row = row_tuple[0:7]
        base_score = row_tuple[7]
        cluster_id = row_tuple[8]
        rank_base = row_tuple[9]
        _b, _st, exp_flag, bonus, _min_c, _max_c = band_meta[band_idx]
        if consolidate and cluster_id is not None:
            if cluster_id in expanded_clusters:
                return
            ub_score = round(rank_base + bonus, 2)
            heapq.heappush(
                heap,
                (exp_flag, -ub_score, -item_row[4], item_row[0], 0, cluster_id),
            )
        else:
            exact_score = round(base_score + bonus, 2)
            heapq.heappush(
                heap,
                (
                    exp_flag,
                    -exact_score,
                    -item_row[4],
                    item_row[0],
                    1,
                    (item_row, None, exact_score, ()),
                ),
            )

    for entry in fetched:
        band_idx = entry[3]
        if band_idx is None:
            continue
        band_counts[band_idx] += 1
        row_tuple = entry[4:14]
        sort_score = row_tuple[9] if consolidate else row_tuple[7]
        band_last[band_idx] = (sort_score, row_tuple[4], row_tuple[0])
        _push_band_row(band_idx, row_tuple)

    band_frontiers = {}
    band_cursors = {}
    for band_idx, count in band_counts.items():
        if count >= init_k:
            last_score, last_created, last_id = band_last[band_idx]
            _b, _st, exp_flag, bonus, _min_c, _max_c = band_meta[band_idx]
            band_cursors[band_idx] = (last_score, last_created, last_id)
            band_frontiers[band_idx] = (
                exp_flag,
                -round(last_score + bonus, 2),
                -last_created,
                last_id,
            )

    def _refill_band(band_idx):
        _b, status_val, exp_flag, bonus, min_c, max_c = band_meta[band_idx]
        last_score, last_created, last_id = band_cursors[band_idx]
        where_sql, wparams = _band_where_clause(status_val, min_c, max_c)
        refill_k = max(limit, 16)
        rows = db.execute(
            f"""SELECT i.id, i.kind, i.title, i.status, i.created_at, i.scope, i.intent,
                       s.base_score, s.cluster_id, s.rank_base_score
                FROM radar_item_stats s
                JOIN radar_items i ON i.id = s.item_id
                WHERE {where_sql}
                  AND s.{score_col} <= ?
                  AND (
                      s.{score_col} < ?
                      OR (s.{score_col} = ? AND s.created_at < ?)
                      OR (s.{score_col} = ? AND s.created_at = ? AND s.item_id > ?)
                  )
                ORDER BY s.{score_col} DESC, s.created_at DESC, s.item_id ASC
                LIMIT ?""",
            (
                *wparams,
                last_score,
                last_score,
                last_score,
                last_created,
                last_score,
                last_created,
                last_id,
                refill_k,
            ),
        ).fetchall()
        for row_tuple in rows:
            _push_band_row(band_idx, row_tuple)
        if len(rows) < refill_k:
            band_frontiers.pop(band_idx, None)
            band_cursors.pop(band_idx, None)
        else:
            last_row = rows[-1]
            new_score = last_row[9] if consolidate else last_row[7]
            band_cursors[band_idx] = (new_score, last_row[4], last_row[0])
            band_frontiers[band_idx] = (
                exp_flag,
                -round(new_score + bonus, 2),
                -last_row[4],
                last_row[0],
            )

    def _expand_cluster(cluster_id):
        member_rows = db.execute(
            f"""SELECT i.id, i.kind, i.title, i.status, i.created_at, i.scope, i.intent,
                       s.source_count, s.category_count, s.evidence_count, s.token_count
                FROM radar_item_stats s
                JOIN radar_items i ON i.id = s.item_id
                WHERE s.cluster_id = ? AND {visible_where}""",
            (cluster_id, *visible_params),
        ).fetchall()
        if not member_rows:
            return
        rows_only = [r[0:7] for r in member_rows]
        ev_stats = {r[0]: (r[7], r[8], r[9]) for r in member_rows}
        tok_counts = {r[0]: r[10] for r in member_rows}
        indiv_scores = {}
        groups = _consolidate_rows(
            rows_only,
            ev_stats,
            reference_now,
            consolidate=True,
            token_counts=tok_counts,
            scores=indiv_scores,
        )
        multi_member_ids = [
            m[0] for grp in groups if len(grp) > 1 for m in grp
        ]
        ev_by_item = (
            _evidence_by_items(db, multi_member_ids) if multi_member_ids else {}
        )
        for grp in groups:
            canonical = grp[0]
            canonical_id = canonical[0]
            exp_flag = _expired(canonical[4], canonical[3], reference_now)
            if len(grp) == 1:
                exact_score = indiv_scores[canonical_id]
                heapq.heappush(
                    heap,
                    (
                        exp_flag,
                        -exact_score,
                        -canonical[4],
                        canonical_id,
                        1,
                        (canonical, None, exact_score, ()),
                    ),
                )
            else:
                merged_ev = _merge_evidence(grp, ev_by_item)
                sources, categories, count = _evidence_stats(merged_ev)
                exact_score = _score(
                    canonical[1],
                    canonical[2],
                    sources,
                    categories,
                    count,
                    canonical[4],
                    reference_now,
                    token_count=tok_counts[canonical_id],
                )
                dup_ids = tuple(m[0] for m in grp[1:])
                heapq.heappush(
                    heap,
                    (
                        exp_flag,
                        -exact_score,
                        -canonical[4],
                        canonical_id,
                        1,
                        (canonical, merged_ev, exact_score, dup_ids),
                    ),
                )

    page = []
    while len(page) < limit:
        min_frontier = (
            min((fk, b) for b, fk in band_frontiers.items())
            if band_frontiers
            else None
        )
        while min_frontier is not None and (
            not heap or heap[0][:4] > min_frontier[0]
        ):
            _refill_band(min_frontier[1])
            min_frontier = (
                min((fk, b) for b, fk in band_frontiers.items())
                if band_frontiers
                else None
            )
        if not heap:
            break

        needed = limit - len(page)
        batch = []
        while len(batch) < needed and heap:
            if min_frontier is not None and heap[0][:4] > min_frontier[0]:
                break
            entry = heapq.heappop(heap)
            if entry[4] == 0:
                cluster_id = entry[5]
                if cluster_id in expanded_clusters:
                    continue
                expanded_clusters.add(cluster_id)
                _expand_cluster(cluster_id)
                if batch:
                    break
                # Re-check min_frontier on the outer loop before popping newly expanded entries.
                break
            batch.append(entry)

        if not batch:
            continue

        missing_ids = [entry[3] for entry in batch if entry[5][1] is None]
        hydrated = _evidence_by_items(db, missing_ids) if missing_ids else {}
        for entry in batch:
            canonical_id = entry[3]
            canonical, evidence, group_score, dup_ids = entry[5]
            item_evidence = (
                evidence if evidence is not None else hydrated.get(canonical_id, [])
            )
            item = _public_item(
                canonical,
                item_evidence,
                reference_now,
                score=group_score,
                duplicate_ids=dup_ids,
            )
            if exclude and exclude.get(canonical_id) == item["revision"]:
                continue
            page.append(item)
            if len(page) >= limit:
                break
    return page, active_total, expired_total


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


def migrate(path):
    """Migrate an existing Radar SQLite store to the current schema version."""
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(target)
    with closing(
        sqlite3.connect(
            target.resolve().as_uri() + "?mode=rw",
            uri=True,
            timeout=15,
            isolation_level=None,
        )
    ) as db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=NORMAL")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > _SCHEMA_VERSION:
            raise ValueError(f"unsupported radar schema version {version}")
        _ensure_schema(db, target)
        return db.execute("PRAGMA user_version").fetchone()[0]


def accepted_updates(path, ids):
    """Read accepted cards from a path or a caller-owned snapshot connection."""
    ids = list(dict.fromkeys(ids))
    if not ids:
        return {}
    borrowed = isinstance(path, sqlite3.Connection)
    with (nullcontext(path) if borrowed else closing(sqlite3.connect(path, timeout=15, isolation_level=None))) as db:
        if not borrowed:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA synchronous=NORMAL")
            _ensure_schema(db, path)
            db.execute("BEGIN")
            columns = "id,kind,title,status,created_at,scope,intent"
        else:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > _SCHEMA_VERSION:
                raise ValueError(f"unsupported radar schema version {version}")
            columns = (
                "id,kind,title,status,created_at,'','{}'"
                if version == 1
                else "id,kind,title,status,created_at,scope,intent"
            )
        rows = []
        for start in range(0, len(ids), _EVIDENCE_CHUNK_SIZE):
            chunk = ids[start:start + _EVIDENCE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            rows.extend(db.execute(
                f"""SELECT {columns} FROM radar_items
                    WHERE status='accepted' AND id IN ({placeholders})""", chunk
            ))
        evidence = _evidence_by_items(db, [row[0] for row in rows])
        return {row[0]: _public_item(row, evidence[row[0]], None) for row in rows}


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
                    "matches": "I/we will, shall, need to, or should do a recognized action, direct requests, or TODO/action item labels.",
                },
                {
                    "kind": "follow_up",
                    "matches": "follow up, circle back, check back, touch base, revisit, or remind me to.",
                },
            ],
        }

    with closing(sqlite3.connect(path, timeout=15, isolation_level=None)) as db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("PRAGMA foreign_keys=ON")
        _ensure_schema(db, path)
        if action == "review":
            return _run_review(db, actor, args, now, on_accept)
        db.execute("BEGIN" if action in _READ_ACTIONS else "BEGIN IMMEDIATE")
        try:
            result = _dispatch(db, actor, action, args, now, on_accept)
            db.execute("COMMIT")
            return result
        except BaseException:
            _rollback_quietly(db)
            raise


def _resolve_unscoped_review_group(db, row, reference_now):
    item_id = row[0]
    kind_rows = db.execute(
        """SELECT id,title FROM radar_items
           WHERE status IN ('needs_review','expired') AND scope='' AND kind=?""",
        (row[1],),
    ).fetchall()
    target_tokens = frozenset(_tokens(row[2]))
    target_len = len(target_tokens)
    component_ids = [item_id]
    if target_len < 4:
        for cand_id, cand_title in kind_rows:
            if cand_id != item_id and frozenset(_tokens(cand_title)) == target_tokens:
                component_ids.append(cand_id)
    else:
        target_digit_sig = frozenset(tok for tok in target_tokens if tok.isdigit())
        ascii_digits = tuple(tok for tok in target_digit_sig if tok.isascii())
        remaining = []
        for cand_id, cand_title in kind_rows:
            if cand_id == item_id:
                continue
            if ascii_digits and any(d not in cand_title for d in ascii_digits):
                continue
            cand_tokens = frozenset(_tokens(cand_title))
            cand_len = len(cand_tokens)
            if cand_len < 4:
                continue
            if frozenset(tok for tok in cand_tokens if tok.isdigit()) != target_digit_sig:
                continue
            remaining.append((cand_id, cand_tokens, cand_len))

        queue = deque([(target_tokens, target_len)])
        while queue and remaining:
            curr_tokens, curr_len = queue.popleft()
            min_len = curr_len * NEAR_DUPLICATE_SIMILARITY
            max_len = curr_len / NEAR_DUPLICATE_SIMILARITY
            next_remaining = []
            for cand in remaining:
                cand_id, cand_tokens, cand_len = cand
                if (
                    min_len <= cand_len <= max_len
                    and (cand_tokens <= curr_tokens or curr_tokens <= cand_tokens)
                    and _near_duplicate(curr_tokens, cand_tokens)
                ):
                    component_ids.append(cand_id)
                    queue.append((cand_tokens, cand_len))
                else:
                    next_remaining.append(cand)
            remaining = next_remaining

    if len(component_ids) == 1:
        group = [row]
    else:
        component = []
        for start in range(0, len(component_ids), _EVIDENCE_CHUNK_SIZE):
            chunk = component_ids[start : start + _EVIDENCE_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            component.extend(
                db.execute(
                    f"""SELECT id,kind,title,status,created_at,scope,intent
                        FROM radar_items
                        WHERE id IN ({placeholders})""",
                    chunk,
                ).fetchall()
            )
        evidence_stats = _evidence_stats_by_items(db, [r[0] for r in component])
        groups = _consolidate_rows(
            component, evidence_stats, reference_now, consolidate=True
        )
        matched = next(
            (group for group in groups if any(m[0] == item_id for m in group)),
            [row],
        )
        group = [row, *(m for m in matched if m[0] != item_id)]
    group_evidence = _evidence_by_items(db, [member[0] for member in group])
    return group, _merge_evidence(group, group_evidence)


def _run_review(db, actor, args, now, on_accept):
    item_id = _text(args.get("id"), "id", 64)
    decision = args.get("decision")
    if decision not in ("accept", "dismiss"):
        _fail("decision must be accept or dismiss")
    resolve_duplicates = args.get("resolve_duplicates", True)
    if type(resolve_duplicates) is not bool:
        _fail("resolve_duplicates must be a boolean")
    status = "accepted" if decision == "accept" else "dismissed"
    reference_now = now

    pending_sql = """SELECT id,kind,title,status,created_at,scope,intent FROM radar_items
                     WHERE id=? AND status IN ('needs_review','expired')"""

    # Find duplicates before taking the write lock. Scoped items are reconciled
    # at ingestion only, so they never need the lookup.
    prelock = None
    if resolve_duplicates:
        db.execute("BEGIN")
        try:
            row = db.execute(pending_sql, (item_id,)).fetchone()
            if row and not row[5]:
                version = db.execute("PRAGMA data_version").fetchone()[0]
                prelock = (version, *_resolve_unscoped_review_group(db, row, reference_now))
            db.execute("COMMIT")
        except BaseException:
            _rollback_quietly(db)
            raise

    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(pending_sql, (item_id,)).fetchone()
        if not row:
            _fail("unknown or already reviewed item")
        if not resolve_duplicates or row[5]:
            group = [row]
            merged_evidence = _evidence(db, item_id)
        elif prelock and db.execute("PRAGMA data_version").fetchone()[0] == prelock[0]:
            # Nothing was committed since the lookup, so it is still exact.
            _, group, merged_evidence = prelock
        else:
            group, merged_evidence = _resolve_unscoped_review_group(db, row, reference_now)

        duplicate_ids = [member[0] for member in group[1:]]
        candidate = _public_item(
            row, merged_evidence, reference_now, duplicate_ids=duplicate_ids
        )
        if "revision" in args and args["revision"] != candidate["revision"]:
            _fail("stale review revision")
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
        _sync_dirty_stats(db, item_ids=resolved_ids)
        row = db.execute(
            "SELECT id,kind,title,status,created_at,scope,intent FROM radar_items WHERE id=?",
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
        # Flush any externally-dirtied stats before the expiry sweep so swept
        # rows can update radar_item_stats.status in place without re-scoring.
        _sync_dirty_stats(db)
        # Materialize stale pending rows as expired. Nothing is deleted:
        # evidence stays and review by id still works for expired rows.
        expired_swept = db.execute(
            """UPDATE radar_items SET status='expired'
               WHERE status='needs_review' AND created_at < ?""",
            (now - STALE_PENDING_SECONDS,),
        ).rowcount
        if expired_swept:
            db.execute(
                """UPDATE radar_item_stats SET status='expired'
                   WHERE status='needs_review' AND created_at < ?""",
                (now - STALE_PENDING_SECONDS,),
            )
            db.execute("DELETE FROM radar_stats_dirty")
        extracted = added = evidence_added = consolidated = 0
        scan_matcher = None
        scan_created_at = None
        scan_evidence_counts = None
        scan_precomputed_tokens = {}
        scan_skip_cluster_match = set()

        def _ensure_scan_index():
            nonlocal scan_matcher, scan_created_at, scan_evidence_counts
            if scan_matcher is not None:
                return
            pending_rows = db.execute(
                """SELECT id,kind,title,created_at
                   FROM radar_items
                   WHERE status='needs_review' AND scope=''"""
            ).fetchall()
            scan_evidence_counts = _evidence_counts_by_items(
                db, [pending[0] for pending in pending_rows]
            )
            scan_created_at = {}
            precomputed = []
            for cand_id, cand_kind, cand_title, cand_created in pending_rows:
                toks = _tokens(cand_title)
                cand_tokens = frozenset(toks)
                scan_precomputed_tokens[cand_id] = (len(toks), cand_tokens)
                scan_created_at[cand_id] = cand_created
                precomputed.append((cand_id, cand_kind, cand_tokens))
            scan_matcher = _NearDuplicateIndex(
                cand_tokens for _id, _kind, cand_tokens in precomputed
            )
            for cand_id, cand_kind, cand_tokens in precomputed:
                scan_matcher.add(cand_kind, cand_tokens, cand_id)

        for raw in sources:
            source = _source(raw)
            category, source_id, source_title, text, url = source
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
            if raw.get("historical"):
                continue
            if category == "code" and raw.get("source_type", raw.get("type")) != "github_discussion":
                continue
            if category == "emails" and re.search(r"(?i)(?:no[._-]?reply|mailer-daemon)@", _metadata(raw, "sender")):
                continue
            if "source_revision" in raw:
                version = raw["source_revision"]
                if type(version) is not int or not 0 <= version < 2**63:
                    _fail("source_revision must be a nonnegative integer")
                if not db.execute(
                    """INSERT INTO radar_versions VALUES(?,?,?)
                       ON CONFLICT(category,source_id) DO UPDATE SET revision=excluded.revision
                       WHERE revision < excluded.revision""",
                    (category, source_id, version),
                ).rowcount:
                    continue
            scope, context = _context(raw, category, source_id, now)
            candidates = list(_extract(text, category == "emails"))
            if category == "code" and re.search(r"(?im)^Status: closed$", text):
                candidates = [("completed", "Completed")]
            if not scope and any(kind in ("updated", "cancelled", "completed") for kind, _ in candidates):
                scope = json.dumps([category, "", "", source_id])
            if scope:
                counts = _scan_scoped(
                    db, actor, now, source, scope, context, candidates, subscription_id,
                    replacement="source_revision" in raw,
                )
                extracted += counts[0]
                added += counts[1]
                evidence_added += counts[2]
                continue
            for kind, sentence in candidates:
                if kind in ("cancelled", "completed", "updated"):
                    continue
                extracted += 1
                key = _key(kind, sentence)
                row = db.execute(
                    "SELECT id FROM radar_items WHERE dedup_key=?", (key,)
                ).fetchone()
                if row:
                    item_id = row[0]
                    scan_skip_cluster_match.add(item_id)
                else:
                    # Consolidate near duplicates into the best pending
                    # match instead of raising a second review card. The
                    # new wording is kept as evidence on the canonical row.
                    _ensure_scan_index()
                    toks = _tokens(sentence)
                    tokens = frozenset(toks)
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
                        scan_skip_cluster_match.add(item_id)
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
                        scan_precomputed_tokens[item_id] = (len(toks), tokens)
                        scan_skip_cluster_match.add(item_id)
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
        has_expired_unscoped = (
            db.execute(
                "SELECT 1 FROM radar_item_stats WHERE status='expired' AND scope='' LIMIT 1"
            ).fetchone()
            is not None
        )
        _sync_dirty_stats(
            db,
            precomputed_tokens=scan_precomputed_tokens,
            skip_cluster_match_ids=() if has_expired_unscoped else scan_skip_cluster_match,
        )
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
        exclude = args.get("exclude", {})
        if not isinstance(exclude, dict) or not all(isinstance(v, str) for v in exclude.values()):
            _fail("exclude must map ids to revisions")
        items, active, expired = _ranked_pending(
            db, reference_now, min(limit, DIGEST_LIMIT), exclude=exclude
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
        db.execute("DELETE FROM radar_versions WHERE category=? AND source_id=?", (category, source_id))
        evidence_count = db.execute(
            "DELETE FROM radar_evidence WHERE category=? AND source_id=?",
            (category, source_id),
        ).rowcount
        result_count = db.execute(
            "DELETE FROM radar_monitor_results WHERE category=? AND source_id=?",
            (category, source_id),
        ).rowcount
        # Do not leave a forgotten correction in the card's title or date.
        for item_id in ids:
            prior = db.execute(
                """SELECT snapshot FROM radar_evidence
                   WHERE item_id=? ORDER BY id DESC LIMIT 1""", (item_id,)
            ).fetchone()
            if prior and prior[0]:
                _apply_snapshot(db, item_id, *json.loads(prior[0]))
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
        _sync_dirty_stats(db)
        return {
            "forgotten_evidence": evidence_count,
            "forgotten_results": result_count,
            "forgotten_items": removed,
        }
