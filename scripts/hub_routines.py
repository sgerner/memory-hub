"""Host-only, read-only discovery of recurring mail handoffs."""

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
import hmac
from itertools import islice
import json
import re
from typing import NamedTuple

ROW_LIMIT = 25000
REPLAY = timedelta(days=30)
HISTORY = timedelta(days=60)
FORWARD = re.compile(r"^(?:fw|fwd)\s*:\s*", re.I)
DOCUMENT = re.compile(r"\b(?:invoice|receipt|statement|bill|document|pdf)s?\b", re.I)
FARIN = re.compile(r"[^@]+-accounting@farin\.app")
SENT = {"sent", "sent mail", "sent items", "sent messages"}
EXCLUDED = {"draft", "drafts", "spam", "junk", "junk email", "trash", "deleted items"}
INTAKE = ("posted", "pending", "intake", "failed", "unknown", "missing")


def _token(key, *parts):
    if not isinstance(key, bytes) or not key:
        raise ValueError("a private HMAC key is required")
    payload = json.dumps(parts, separators=(",", ":")).encode()
    return hmac.digest(key, payload, "sha256").hex()[:32]


def destination_id(key, recipient):
    """Map a bare, normalized destination across approved accounts."""
    return _token(key, "destination", recipient.strip().casefold())


def mailbox_id(key, account):
    return _token(key, "mailbox", account)


def _time(value):
    if isinstance(value, datetime):
        dt = value
    elif re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]+)?", str(value)):
        return datetime.fromtimestamp(float(value), timezone.utc)
    else:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _address(value):
    addresses = getaddresses([value or ""])
    if len(addresses) == 1:
        address = addresses[0][1].casefold()
        if re.fullmatch(r"[^@\s<>]+@[^@\s<>]+", address):
            return address
    return ""


class Mail(NamedTuple):
    id: int
    account: str
    date: datetime
    observed: datetime
    sender: str
    mid: str
    subject: str
    sent: bool
    destination: str
    parent: str


def _parse(row, own):
    date = _time(row["date"])
    observed = max(date, _time(row["created_at"]))
    folder = re.split(r"[./]", row["folder"].strip().casefold())[-1]
    if not folder or folder in EXCLUDED or row.get("lifecycle_status") not in (None, "", "active"):
        return None
    sender = _address(row["sender"])
    # Gmail's canonical All Mail folder holds both inbound and outgoing messages.
    sent = folder in SENT or (folder == "all mail" and sender == own.strip().casefold())
    mid = (row.get("message_id") or "").strip().strip("<>")
    if not sender or not re.fullmatch(r"[^\s<>]+", mid) or type(row["id"]) is not int or row["id"] <= 0:
        raise ValueError("invalid mail identity")
    references = (row.get("references_ids") or "").split()
    parent = row.get("in_reply_to") or (references[-1] if references else "")
    return Mail(row["id"], row["account"], date, observed, sender, mid,
                " ".join((row.get("subject") or "").casefold().split()), sent,
                _address(row.get("receiver")) if sent else "", parent.strip().strip("<>"))


def _match(messages, mailboxes, coverage):
    originals, subjects, links = {}, defaultdict(list), defaultdict(list)
    last_sent, uncertain = {}, set()
    seen = set()
    for mail in sorted(messages, key=lambda m: (m.observed, m.date, m.sent, m.id)):
        account = mail.account
        identity = (account, mail.mid)
        own = mailboxes[account].strip().casefold()
        if mail.sent != (mail.sender == own) or identity in seen:
            continue
        seen.add(identity)
        if not mail.sent:
            originals[identity] = mail
            subjects[account, mail.subject].append(mail)
            continue
        last_sent[account] = max(last_sent.get(account, mail.date), mail.date)
        if not FORWARD.match(mail.subject):
            continue
        coverage["forwards"] += 1
        subject = FORWARD.sub("", mail.subject, count=1)
        if mail.parent:
            original = originals.get((account, mail.parent))
        elif subject:
            # A reused subject cannot identify which original was forwarded.
            candidates = subjects[account, subject]
            original = candidates[0] if len(candidates) == 1 else None
        else:
            original = None
        if not original or original.date > mail.date or not mail.destination:
            coverage["ambiguous"] += 1
            uncertain.add((account, subject))
            continue
        if mail.destination == own:
            continue
        links[original, mail.destination].append(mail)
        coverage["matched"] += 1
    coverage.update(sent_mailboxes=len(last_sent), originals=len(originals))
    return list(originals.values()), links, last_sent, uncertain


def _proposals(key, links, sender_id):
    groups = defaultdict(list)
    for (original, dest), sent in links.items():
        groups[original.account, dest, original.sender].append((original, sent))
    recurring = defaultdict(list)
    for (account, dest, sender), pairs in groups.items():
        if len({m.date.date() for m, _ in pairs}) >= 2:
            recurring[account, dest].extend(pairs)

    proposals = {}
    for (account, dest), pairs in sorted(recurring.items()):
        sample, last = max(((m, f) for m, sent in pairs for f in sent), key=lambda pair: pair[1].date)
        template = "mail_handoff"
        if FARIN.fullmatch(dest):
            template = "farin_accounting"
        elif any(DOCUMENT.search(m.subject) for m, _ in pairs):
            template = "document_handoff"
        proposals[account, dest] = dict(
            routine_id=_token(key, "routine", account, dest), template=template,
            mailbox_id=mailbox_id(key, account), destination_id=destination_id(key, dest),
            sender_ids=sorted({sender_id(account, m.sender) for m, _ in pairs}),
            days=len({m.date.date() for m, _ in pairs}), originals=len(pairs),
            last_seen=last.date.date().isoformat(), sample_source_id=sample.id,
            last_forward_source_id=last.id,
        )
    return proposals


def _intakes(links, proposals, proposal_senders, routes, lookup, start, sender_id):
    """Keep cleartext IDs local to the explicitly mapped company lookup."""
    by_company = defaultdict(list)
    if lookup:
        for (m, dest), sent in links.items():
            route = (m.account, dest)
            if (m.date >= start and route in proposals and FARIN.fullmatch(dest)
                    and routes.get(route)
                    and sender_id(m.account, m.sender) in proposal_senders[route]):
                by_company[routes[route]].extend(f.mid for f in sent)
    states = {}
    for company, ids in by_company.items():
        try:
            result = lookup(company, ids)
        except Exception:
            # Connector failures must never become negative evidence.
            continue
        if isinstance(result, dict):
            for mid in ids:
                status = result.get(mid)
                if status in INTAKE:
                    states[company, mid] = status
    return states


def _replay(originals, links, proposals, proposal_senders, states, key, routes, now, grace, last_sent, uncertain, coverage, sender_id):
    scores = {str(k): dict(originals=0, forwarded=0, predicted=0, hits=0, misses=0,
                           unknowns=0, unconfirmed=0, grace=0) for k in (1, 2, 3)}
    actual, events = defaultdict(set), []
    for (m, dest), sent in links.items():
        actual[m].add(dest)
        events.append((min(f.observed for f in sent), m, dest))
    pending = deque(sorted(events))
    # Only the latest eligible original per day matters for the rolling lower bound.
    history = defaultdict(lambda: defaultdict(dict))
    partial = coverage["truncated"] or coverage["skipped"]
    reviews = []
    for m in sorted(originals, key=lambda item: (item.date, item.id)):
        if m.date < now - REPLAY:
            continue
        while pending and pending[0][0] < m.date:
            _, old, dest = pending.popleft()
            days = history[old.account, old.sender][dest]
            day = old.date.date()
            days[day] = max(old.date, days.get(day, old.date))
        cutoff = m.date - HISTORY
        prior = {dest: sum(date >= cutoff for date in days.values())
                 for dest, days in history[m.account, m.sender].items()}
        incomplete = (partial or (m.account, m.subject) in uncertain
                      or last_sent.get(m.account, m.date) <= m.date)
        absence = "grace" if now - m.observed < grace else "unknown" if incomplete else "unforwarded"
        for threshold, score in scores.items():
            predicted = {dest for dest, days in prior.items() if days >= int(threshold)}
            hit = bool(predicted & actual[m])
            score["originals"] += 1
            score["forwarded"] += bool(actual[m])
            score["predicted"] += bool(predicted)
            score["hits"] += hit
            score["misses"] += bool(actual[m]) and not hit
            if predicted and not hit:
                field = {"grace": "grace", "unknown": "unknowns", "unforwarded": "unconfirmed"}[absence]
                score[field] += 1

        if len(reviews) == ROW_LIMIT and coverage["truncated"]:
            continue
        dests = sorted(actual[m] | {d for d, days in prior.items() if days >= 2})
        if not dests:
            continue
        sender = sender_id(m.account, m.sender)
        original_id = None
        for dest in dests:
            route = (m.account, dest)
            proposal = proposals.get(route)
            if not proposal or sender not in proposal_senders[route]:
                continue
            if len(reviews) == ROW_LIMIT:
                coverage["truncated"] = True
                break
            if original_id is None:
                original_id = _token(key, "original", m.account, m.mid)
            sent = links.get((m, dest), [])
            intake = min((states.get((routes.get(route), f.mid), "unknown") for f in sent),
                         key=INTAKE.index, default="unknown")
            status = ("observed" if intake == "unknown" else intake) if sent else absence
            reviews.append(dict(
                routine_id=proposal["routine_id"], template=proposal["template"],
                original_id=original_id, sender_id=sender,
                source_id=m.id, forward_source_ids=[f.id for f in sent],
                forward_ids=[_token(key, "forward", m.account, f.mid) for f in sent],
                date=m.date.date().isoformat(), status=status, observed_forward=bool(sent),
                intake_status=intake, prior_days=prior.get(dest, 0),
            ))
    return reviews, scores


def analyze(rows, *, key: bytes, mailboxes: dict[str, str], routes: dict[tuple[str, str], str],
            lookup=None, now=None, grace_hours=24):
    """Analyze a bounded snapshot of mail header dictionaries, without persistence."""
    now = _time(now or datetime.now(timezone.utc))
    grace = timedelta(hours=grace_hours)
    if grace < timedelta(0):
        raise ValueError("grace_hours must be nonnegative")
    if not isinstance(key, bytes) or not key:
        raise ValueError("a private HMAC key is required")
    coverage = dict(rows=0, mailboxes=len(mailboxes), forwards=0, matched=0,
                    ambiguous=0, skipped=0, truncated=False)
    messages = []
    for row in islice(rows, ROW_LIMIT + 1):
        if coverage["rows"] == ROW_LIMIT:
            coverage["truncated"] = True
            break
        coverage["rows"] += 1
        try:
            if row.get("account") not in mailboxes:
                continue
            mail = _parse(row, mailboxes[row["account"]])
            if mail and now - HISTORY - REPLAY <= mail.date and mail.observed <= now:
                messages.append(mail)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            coverage["skipped"] += 1

    sender_cache = {}

    def sender_id(account, sender):
        cache_key = (account, sender)
        token = sender_cache.get(cache_key)
        if token is None:
            token = _token(key, "sender", account, sender)
            sender_cache[cache_key] = token
        return token

    originals, links, last_sent, uncertain = _match(messages, mailboxes, coverage)
    proposals = _proposals(key, links, sender_id)
    proposal_senders = {
        route: set(proposal["sender_ids"])
        for route, proposal in proposals.items()
    }
    states = _intakes(links, proposals, proposal_senders, routes, lookup, now - REPLAY, sender_id)
    reviews, scores = _replay(originals, links, proposals, proposal_senders, states, key, routes,
                              now, grace, last_sent, uncertain, coverage, sender_id)
    return dict(proposals=list(proposals.values()), reviews=reviews, replay=scores, coverage=coverage)


def discover(sql, *, key: bytes, mailboxes: dict[str, str], routes: dict[tuple[str, str], str],
             lookup=None, now=None, grace_hours=24):
    """Read active approved mail headers via hub-pump.sql (JSON lines)."""
    now = _time(now or datetime.now(timezone.utc))
    lines = []
    if mailboxes:
        # psql reads from stdin. Only interpolate hex, never identifiers or escapes.
        accounts = ",".join(f"convert_from(decode('{a.encode().hex()}','hex'),'UTF8')" for a in mailboxes)
        # INTERNALDATE is ISO text with an offset. Recheck exact UTC bounds in Python.
        start = (now - HISTORY - REPLAY - timedelta(days=1)).date()
        end = (now + timedelta(days=2)).date()
        lines = sql(f"""
            SELECT row_to_json(headers) FROM (
                SELECT id, account, folder, sender, receiver, subject, message_id,
                       in_reply_to, references_ids, date, created_at
                FROM memory_emails
                WHERE account IN ({accounts})
                  AND coalesce(lifecycle_status, 'active') = 'active'
                  AND date >= '{start}' AND date < '{end}'
                ORDER BY date DESC, id DESC LIMIT {ROW_LIMIT + 1}
            ) AS headers
        """)
    return analyze(map(json.loads, lines), key=key, mailboxes=mailboxes, routes=routes,
                   lookup=lookup, now=now, grace_hours=grace_hours)
