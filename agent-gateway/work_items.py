"""Durable SQLite work items: commitments, decisions, handoffs and objectives.

Trusted, shared workspace: the ``actor`` argument is audit attribution only;
every actor sees the same items in the same database.

Entry point::

    run(db, actor, action, args) -> dict

Actions: ``list``, ``get``, ``create``, ``update``, ``history``.
All client errors raise ``ValueError``.
"""

import copy
import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

__all__ = ["run"]

# ---------------------------------------------------------------------------
# Bounds
# ---------------------------------------------------------------------------
MAX_ACTOR_LEN = 120
MAX_DB_LEN = 4096
MAX_ID_LEN = 128
MAX_TITLE_LEN = 500
MAX_DESCRIPTION_LEN = 5000
MAX_OWNER_LEN = 120
MAX_NEXT_STEP_LEN = 1000
MAX_DUE_LEN = 64
MAX_EVIDENCE_ITEMS = 50
MAX_EVIDENCE_LEN = 1000
MAX_TAGS = 20
MAX_TAG_LEN = 100
MAX_METADATA_KEYS = 20
MAX_METADATA_VALUE_LEN = 500
MAX_IDEMPOTENCY_KEY_LEN = 200
MAX_LIMIT = 100
MAX_OFFSET = 10_000
MAX_PAGE = 1000
MAX_SEARCH_LEN = 500
MAX_ARGS_JSON = 200_000

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_METADATA_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
_EVIDENCE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$"
)
_ANY_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_BAD_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

CANONICAL_FIELDS = (
    "kind",
    "title",
    "description",
    "status",
    "owner",
    "due_date",
    "next_step",
    "evidence_pointers",
    "tags",
    "metadata",
    "priority",
)

_KIND_ALIASES = {
    "commitment": "commitment",
    "commitments": "commitment",
    "decision": "decision",
    "decisions": "decision",
    "handoff": "handoff",
    "handoffs": "handoff",
    "handover": "handoff",
    "handovers": "handoff",
    "objective": "objective",
    "objectives": "objective",
    "task": "task",
    "tasks": "task",
}

_ALLOWED_STATUSES = {
    "open", "pending", "todo", "backlog", "active",
    "in_progress", "in_review", "review", "blocked", "on_hold",
    "done", "completed", "complete", "closed",
    "cancelled", "canceled", "archived",
    "proposed", "accepted", "decided", "rejected",
    "handed_off",
}
_DONE_STATUSES = ("done", "completed", "complete", "closed")
_CANCELLED_STATUSES = ("cancelled", "canceled")
_TERMINAL_STATUSES = _DONE_STATUSES + _CANCELLED_STATUSES + ("archived",)
_BRIEF_TERMINAL_STATUSES = _TERMINAL_STATUSES + ("accepted", "decided", "rejected")
_BRIEF_TERMINAL_STATUSES_SQL = ", ".join(f"'{s}'" for s in _BRIEF_TERMINAL_STATUSES)

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS work_items (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL,
    owner TEXT NOT NULL,
    due_date TEXT,
    next_step TEXT,
    evidence_json TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    priority_json TEXT NOT NULL,
    version INTEGER NOT NULL,
    created_by TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    idempotency_key TEXT
);
CREATE INDEX IF NOT EXISTS idx_work_items_kind ON work_items(kind);
CREATE INDEX IF NOT EXISTS idx_work_items_status ON work_items(status);
CREATE INDEX IF NOT EXISTS idx_work_items_owner ON work_items(owner);
CREATE INDEX IF NOT EXISTS idx_work_items_due ON work_items(due_date);
CREATE INDEX IF NOT EXISTS idx_work_items_updated_at ON work_items(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_work_items_brief_unresolved
    ON work_items(owner)
    WHERE status NOT IN ({_BRIEF_TERMINAL_STATUSES_SQL});
CREATE TABLE IF NOT EXISTS work_item_history (
    item_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    changed_fields_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (item_id, version)
);
CREATE INDEX IF NOT EXISTS idx_work_item_history_created_at
    ON work_item_history(created_at);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    item_id TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_idempotency_keys_created_at
    ON idempotency_keys(created_at);
"""
_SCHEMA_VERSION = 3
_SCHEMA_STATEMENTS = tuple(
    stmt.strip() for stmt in _SCHEMA.split(";") if stmt.strip()
)
_INIT_LOCK = threading.Lock()
_INITIALIZED = set()
_PRUNE_LOCK = threading.Lock()
_PRUNE_STATE = {}
_PRUNE_EVERY_WRITES = 200
_PRUNE_EVERY_SECONDS = 300.0
_IDEMPOTENCY_RETENTION_DAYS = 30


def _fail(message):
    raise ValueError(message)


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _next_day(iso_day):
    if iso_day == "9999-12-31":
        return "9999-12-32"
    return (date.fromisoformat(iso_day) + timedelta(days=1)).isoformat()


def _canonical_json(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


def _fingerprint(payload):
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _values_equal(left, right):
    try:
        return _canonical_json(left) == _canonical_json(right)
    except (TypeError, ValueError):
        return left == right


# ---------------------------------------------------------------------------
# Field validation / normalisation
# ---------------------------------------------------------------------------

def _validate_text(value, field, max_len, *, allow_newline=False):
    if not isinstance(value, str):
        _fail(f"{field} must be a string")
    text = value.strip()
    if not text:
        _fail(f"{field} must not be empty")
    if len(text) > max_len:
        _fail(f"{field} must be at most {max_len} characters")
    if (_BAD_CONTROL_RE if allow_newline else _ANY_CONTROL_RE).search(text):
        _fail(f"{field} contains control characters")
    return text


def _normalize_kind(value):
    if not isinstance(value, str):
        _fail("kind must be a string")
    key = re.sub(r"[\s-]+", "_", value.strip().lower())
    if key not in _KIND_ALIASES:
        _fail(
            "kind must be one of: commitment, decision, handoff, objective"
        )
    return _KIND_ALIASES[key]


def _normalize_status(value):
    if not isinstance(value, str):
        _fail("status must be a string")
    status = re.sub(r"[\s-]+", "_", value.strip().lower())
    status = re.sub(r"_+", "_", status)
    if status not in _ALLOWED_STATUSES:
        _fail(f"invalid status: {value!r}")
    return status


def _normalize_due_date(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if not isinstance(value, str):
        _fail("due_date must be an ISO date or datetime string")
    text = value.strip()
    if len(text) > MAX_DUE_LEN:
        _fail("due_date is too long")
    if _DATE_RE.fullmatch(text):
        try:
            date.fromisoformat(text)
        except ValueError:
            _fail(f"invalid due_date: {value!r}")
        return text
    if _DATETIME_RE.fullmatch(text):
        candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            datetime.fromisoformat(candidate)
        except ValueError:
            _fail(f"invalid due_date: {value!r}")
        return text
    _fail(f"invalid due_date: {value!r}")


def _normalize_title(value):
    return _validate_text(value, "title", MAX_TITLE_LEN)


def _normalize_description(value):
    if not isinstance(value, str):
        _fail("description must be a string")
    if len(value) > MAX_DESCRIPTION_LEN:
        _fail(f"description must be at most {MAX_DESCRIPTION_LEN} characters")
    if _BAD_CONTROL_RE.search(value) or "\x00" in value:
        _fail("description contains control characters")
    return value.strip()


def _normalize_owner(value):
    return _validate_text(value, "owner", MAX_OWNER_LEN)


def _normalize_next_step(value):
    if isinstance(value, (list, tuple)):
        if len(value) > 20:
            _fail("next_step must have at most 20 items")
        parts = []
        for item in value:
            parts.append(_validate_text(item, "next_step", MAX_NEXT_STEP_LEN // 2))
        joined = "; ".join(parts)
        return joined or None
    if not isinstance(value, str):
        _fail("next_step must be a string")
    text = value.strip()
    if not text:
        return None
    if len(text) > MAX_NEXT_STEP_LEN:
        _fail(f"next_step must be at most {MAX_NEXT_STEP_LEN} characters")
    if _ANY_CONTROL_RE.search(text):
        _fail("next_step contains control characters")
    return text


def _normalize_scalar(value, field):
    if value is None or isinstance(value, bool):
        return value
    if type(value) is int:
        if len(str(value)) > 19:
            _fail(f"{field} integer value is too large")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail(f"{field} must be finite")
        return value
    if isinstance(value, str):
        if len(value) > MAX_METADATA_VALUE_LEN:
            _fail(f"{field} value is too long")
        if "\x00" in value:
            _fail(f"{field} contains control characters")
        return value
    _fail(f"{field} must be a scalar value")


def _normalize_evidence_item(value):
    if isinstance(value, bool):
        _fail("evidence pointer must be a string or object")
    if type(value) is int:
        text = str(value)
        if len(text) > MAX_EVIDENCE_LEN:
            _fail("evidence pointer is too long")
        return text
    if isinstance(value, (str, os.PathLike)):
        text = str(value).strip()
        if not text:
            _fail("evidence pointer must not be empty")
        if len(text) > MAX_EVIDENCE_LEN:
            _fail(f"evidence pointer must be at most {MAX_EVIDENCE_LEN} characters")
        if _ANY_CONTROL_RE.search(text):
            _fail("evidence pointer contains control characters")
        return text
    if isinstance(value, dict):
        if not value:
            _fail("evidence pointer object must not be empty")
        if len(value) > 20:
            _fail("evidence pointer object has too many keys")
        result = {}
        for key, item in value.items():
            if not isinstance(key, str) or not _EVIDENCE_KEY_RE.fullmatch(key):
                _fail(f"invalid evidence pointer key: {key!r}")
            if isinstance(item, (list, tuple)):
                if len(item) > 20:
                    _fail("evidence pointer value list is too long")
                result[key] = [_normalize_scalar(v, "evidence") for v in item]
            else:
                result[key] = _normalize_scalar(item, "evidence")
        if len(_canonical_json(result)) > 2000:
            _fail("evidence pointer is too large")
        return result
    _fail("evidence pointer must be a string or object")


def _normalize_evidence(value):
    if value is None:
        return []
    if isinstance(value, (str, int, dict, os.PathLike)) and not isinstance(value, bool):
        return [_normalize_evidence_item(value)]
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_EVIDENCE_ITEMS:
            _fail(f"evidence must have at most {MAX_EVIDENCE_ITEMS} items")
        return [_normalize_evidence_item(item) for item in value]
    _fail("evidence must be a string, object, or list of pointers")


def _normalize_tags(value):
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        return [_validate_text(text, "tag", MAX_TAG_LEN)]
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_TAGS:
            _fail(f"tags must have at most {MAX_TAGS} items")
        return [_validate_text(item, "tag", MAX_TAG_LEN) for item in value]
    _fail("tags must be a string or list of strings")


def _normalize_metadata(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail("metadata must be an object")
    if len(value) > MAX_METADATA_KEYS:
        _fail(f"metadata must have at most {MAX_METADATA_KEYS} keys")
    result = {}
    for key, item in value.items():
        if not isinstance(key, str) or not _METADATA_KEY_RE.fullmatch(key):
            _fail(f"invalid metadata key: {key!r}")
        if isinstance(item, (list, tuple)):
            if len(item) > 20:
                _fail("metadata list value is too long")
            result[key] = [_normalize_scalar(v, "metadata") for v in item]
        else:
            result[key] = _normalize_scalar(item, "metadata")
    if len(_canonical_json(result)) > 5000:
        _fail("metadata is too large")
    return result


def _normalize_priority(value):
    if value is None:
        return None
    if type(value) is int:
        if not 1 <= value <= 5:
            _fail("priority must be between 1 and 5")
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"low", "medium", "high", "critical", "urgent"}:
            return text
        if text in {"1", "2", "3", "4", "5"}:
            return int(text)
        _fail("invalid priority")
    _fail("priority must be an integer 1-5 or a string")


def _validate_id(value):
    if not isinstance(value, str):
        _fail("id must be a string")
    text = value.strip()
    if not _ID_RE.fullmatch(text) or len(text) > MAX_ID_LEN:
        _fail("id must be 1-128 characters using letters, digits, hyphens, and underscores")
    return text


def _validate_idempotency_key(value):
    if value is None:
        return None
    if not isinstance(value, str):
        _fail("idempotency_key must be a string")
    text = value.strip()
    if not text:
        _fail("idempotency_key must not be empty")
    if len(text) > MAX_IDEMPOTENCY_KEY_LEN or _ANY_CONTROL_RE.search(text):
        _fail("idempotency_key is invalid")
    return text


def _validate_expected_version(value):
    if type(value) is not int:
        _fail("expected_version must be an integer")
    if not 1 <= value <= 1_000_000_000:
        _fail("expected_version must be at least 1")
    return value


# ---------------------------------------------------------------------------
# Argument extraction (aliases, unknown-key rejection)
# ---------------------------------------------------------------------------

_FIELD_ALIASES = {
    "kind": ["kind", "type", "item_type", "work_type", "work_kind", "category"],
    "title": ["title", "name", "summary", "subject", "headline", "item_title"],
    "description": [
        "description", "details", "detail", "body", "content",
        "notes", "note", "text", "decision",
    ],
    "status": ["status", "state", "lifecycle_status"],
    "owner": ["owner", "assignee", "assigned_to", "responsible", "owner_name", "owner_id"],
    "due_date": ["due_date", "dueDate", "due", "deadline", "due_on", "due_at", "due_by"],
    "next_step": ["next_step", "nextStep", "next_action", "next", "next_steps"],
    "evidence_pointers": [
        "evidence_pointers", "evidencePointers", "evidence", "evidence_refs",
        "evidence_references", "evidence_links", "evidence_link", "references",
        "reference", "refs", "links", "link", "sources", "source_refs",
        "citations", "pointers", "pointer",
    ],
    "tags": ["tags", "tag", "labels", "label"],
    "metadata": ["metadata", "meta"],
    "priority": ["priority"],
}

_SPECIAL_ALIASES = {
    "id": ["id", "item_id", "work_item_id", "work_id", "itemId", "workItemId"],
    "expected_version": [
        "expected_version", "expectedVersion", "version", "expected_revision",
        "base_version", "if_match", "revision",
    ],
    "idempotency_key": [
        "idempotency_key", "idempotencyKey", "idempotent_key",
        "client_mutation_id", "mutation_id", "request_id", "requestId",
    ],
    "limit": ["limit", "page_size", "per_page", "max_results"],
    "offset": ["offset", "skip"],
    "page": ["page"],
    "search": ["search", "query", "q", "text_search", "keyword", "search_term"],
    "overdue": ["overdue", "is_overdue"],
    "due_exact": ["due_date", "due", "deadline"],
    "due_before": ["due_before", "before", "deadline_before"],
    "due_on_or_before": ["due_on_or_before", "on_or_before", "before_or_on"],
    "due_after": ["due_after", "after", "deadline_after"],
    "due_on_or_after": ["due_on_or_after", "on_or_after", "after_or_on"],
    "sort": ["sort", "order_by", "sort_by", "ordering"],
}


def _lookup_forms(key):
    return (key, key.lower(), key.lower().replace("_", ""))


def _build_lookup(alias_map):
    lookup = {}
    for canonical, names in alias_map.items():
        for name in names:
            for form in _lookup_forms(name):
                lookup[form] = canonical
    return lookup


_FIELD_LOOKUP = _build_lookup(_FIELD_ALIASES)
_SPECIAL_LOOKUP = _build_lookup(_SPECIAL_ALIASES)
_IGNORED_LOOKUP = set()
for _name in ("actor", "source_agent", "sourceAgent"):
    _IGNORED_LOOKUP.update(_lookup_forms(_name))


def _extract(args, allowed_fields, allowed_specials):
    fields = {}
    specials = {}

    def assign(target, name, key, value):
        if name in target and not _values_equal(target[name], value):
            _fail(f"conflicting values for argument: {key!r}")
        target[name] = value

    for key, value in args.items():
        if not isinstance(key, str):
            _fail("argument names must be strings")
        forms = _lookup_forms(key)
        canonical = next((_FIELD_LOOKUP.get(f) for f in forms if f in _FIELD_LOOKUP), None)
        special = next((_SPECIAL_LOOKUP.get(f) for f in forms if f in _SPECIAL_LOOKUP), None)
        if canonical is not None and canonical in allowed_fields:
            assign(fields, canonical, key, value)
        elif special is not None and special in allowed_specials:
            assign(specials, special, key, value)
        elif any(f in _IGNORED_LOOKUP for f in forms):
            if value is not None and not isinstance(value, str):
                _fail(f"{key} must be a string")
        else:
            _fail(f"unknown argument: {key!r}")
    return fields, specials


def _parse_pagination(specials, default_limit):
    limit = default_limit
    if "limit" in specials and specials["limit"] is not None:
        raw = specials["limit"]
        if type(raw) is not int or not 1 <= raw <= MAX_LIMIT:
            _fail(f"limit must be an integer between 1 and {MAX_LIMIT}")
        limit = raw
    offset = 0
    if "offset" in specials and specials["offset"] is not None:
        raw = specials["offset"]
        if type(raw) is not int or not 0 <= raw <= MAX_OFFSET:
            _fail("offset must be a non-negative integer")
        offset = raw
    if "page" in specials and specials["page"] is not None:
        raw = specials["page"]
        if type(raw) is not int or not 1 <= raw <= MAX_PAGE:
            _fail("page must be a positive integer")
        computed = (raw - 1) * limit
        if computed > MAX_OFFSET:
            _fail("page is too large")
        if "offset" in specials and specials["offset"] is not None and offset != computed:
            _fail("page and offset disagree")
        offset = computed
    return limit, offset


def _requested_id(specials):
    if "id" not in specials or specials["id"] is None:
        _fail("id is required")
    return _validate_id(specials["id"])


def _requested_version(specials):
    if "expected_version" not in specials or specials["expected_version"] is None:
        return None
    return _validate_expected_version(specials["expected_version"])


def _requested_idempotency_key(specials):
    if "idempotency_key" not in specials:
        return None
    return _validate_idempotency_key(specials["idempotency_key"])


# ---------------------------------------------------------------------------
# Create / update payload normalisation
# ---------------------------------------------------------------------------

def _normalize_create(fields, specials, actor):
    if "kind" not in fields or fields["kind"] is None:
        _fail("kind is required")
    kind = _normalize_kind(fields["kind"])

    description = ""
    if "description" in fields and fields["description"] is not None:
        description = _normalize_description(fields["description"])

    title = None
    if "title" in fields and fields["title"] is not None:
        raw_title = fields["title"]
        if isinstance(raw_title, str) and not raw_title.strip() and description:
            title = None
        else:
            title = _normalize_title(raw_title)
    if title is None:
        if description:
            first = next((ln.strip() for ln in description.splitlines() if ln.strip()), "")
            title = first[:MAX_TITLE_LEN]
            if not title:
                _fail("title is required")
        else:
            _fail("title is required")

    status = "open"
    if "status" in fields and fields["status"] is not None:
        status = _normalize_status(fields["status"])

    owner = actor
    if "owner" in fields and fields["owner"] is not None:
        owner = _normalize_owner(fields["owner"])

    due_date = None
    if "due_date" in fields and fields["due_date"] is not None:
        raw_due = fields["due_date"]
        if not (isinstance(raw_due, str) and not raw_due.strip()):
            due_date = _normalize_due_date(raw_due)

    next_step = None
    if "next_step" in fields and fields["next_step"] is not None:
        next_step = _normalize_next_step(fields["next_step"])

    evidence = _normalize_evidence(fields.get("evidence_pointers"))
    tags = _normalize_tags(fields.get("tags"))
    metadata = _normalize_metadata(fields.get("metadata"))
    priority = _normalize_priority(fields.get("priority"))

    client_id = None
    if "id" in specials and specials["id"] is not None:
        client_id = _validate_id(specials["id"])

    canonical = {
        "kind": kind,
        "title": title,
        "description": description,
        "status": status,
        "owner": owner,
        "due_date": due_date,
        "next_step": next_step,
        "evidence_pointers": evidence,
        "tags": tags,
        "metadata": metadata,
        "priority": priority,
    }
    return canonical, client_id, _requested_idempotency_key(specials)


def _normalize_update(fields, specials):
    if not fields:
        _fail("no fields to update")
    changes = {}
    for field, raw in fields.items():
        if field == "kind":
            if raw is None:
                _fail("kind must not be null")
            changes[field] = _normalize_kind(raw)
        elif field == "title":
            if raw is None:
                _fail("title must not be null")
            changes[field] = _normalize_title(raw)
        elif field == "description":
            changes[field] = "" if raw is None else _normalize_description(raw)
        elif field == "status":
            if raw is None:
                _fail("status must not be null")
            changes[field] = _normalize_status(raw)
        elif field == "owner":
            if raw is None:
                _fail("owner must not be null")
            changes[field] = _normalize_owner(raw)
        elif field == "due_date":
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                changes[field] = None
            else:
                changes[field] = _normalize_due_date(raw)
        elif field == "next_step":
            if raw is None:
                changes[field] = None
            else:
                changes[field] = _normalize_next_step(raw)
        elif field == "evidence_pointers":
            changes[field] = _normalize_evidence(raw)
        elif field == "tags":
            changes[field] = _normalize_tags(raw)
        elif field == "metadata":
            # None clears metadata; a dict is merged into existing metadata.
            changes[field] = None if raw is None else _normalize_metadata(raw)
        elif field == "priority":
            changes[field] = _normalize_priority(raw)
    expected_version = _requested_version(specials)
    return changes, expected_version, _requested_idempotency_key(specials)


# ---------------------------------------------------------------------------
# Item representation
# ---------------------------------------------------------------------------

_SUMMARY_COLUMNS = (
    "id",
    "version",
    "title",
    "owner",
    "status",
    "kind",
    "due_date",
    "next_step",
    "updated_at",
)
_SUMMARY_COLUMNS_SQL = ", ".join(_SUMMARY_COLUMNS)
_HISTORY_SUMMARY_SELECT = (
    "item_id AS id, version, actor, changed_fields_json,"
    " json_extract(snapshot_json, '$.title') AS title,"
    " json_extract(snapshot_json, '$.owner') AS owner,"
    " json_extract(snapshot_json, '$.status') AS status,"
    " json_extract(snapshot_json, '$.kind') AS kind,"
    " json_extract(snapshot_json, '$.due_date') AS due_date,"
    " json_extract(snapshot_json, '$.next_step') AS next_step,"
    " json_extract(snapshot_json, '$.updated_at') AS updated_at"
)


def _clone_evidence(evidence):
    if not evidence:
        return []
    out = []
    for entry in evidence:
        if isinstance(entry, dict):
            out.append(
                {
                    k: (
                        list(v)
                        if isinstance(v, list)
                        else copy.deepcopy(v) if isinstance(v, dict) else v
                    )
                    for k, v in entry.items()
                }
            )
        elif isinstance(entry, list):
            out.append(copy.deepcopy(entry))
        else:
            out.append(entry)
    return out


def _make_base(
    item_id,
    canonical,
    version,
    created_by,
    updated_by,
    created_at,
    updated_at,
    *,
    expand=True,
):
    evidence = canonical["evidence_pointers"]
    due = canonical["due_date"]
    nxt = canonical["next_step"]
    owner = canonical["owner"]
    kind = canonical["kind"]
    if not expand:
        return {
            "id": item_id,
            "kind": kind,
            "title": canonical["title"],
            "description": canonical["description"],
            "status": canonical["status"],
            "owner": owner,
            "due_date": due,
            "next_step": nxt,
            "evidence_pointers": evidence,
            "tags": canonical["tags"],
            "metadata": canonical["metadata"],
            "priority": canonical["priority"],
            "version": version,
            "created_by": created_by,
            "updated_by": updated_by,
            "created_at": created_at,
            "updated_at": updated_at,
        }
    return {
        "id": item_id,
        "kind": kind,
        "type": kind,
        "title": canonical["title"],
        "description": canonical["description"],
        "status": canonical["status"],
        "owner": owner,
        "assignee": owner,
        "due_date": due,
        "due": due,
        "deadline": due,
        "next_step": nxt,
        "next_action": nxt,
        "evidence_pointers": _clone_evidence(evidence),
        "evidence": _clone_evidence(evidence),
        "evidence_refs": _clone_evidence(evidence),
        "tags": list(canonical["tags"]),
        "metadata": dict(canonical["metadata"]),
        "priority": canonical["priority"],
        "version": version,
        "created_by": created_by,
        "updated_by": updated_by,
        "created_at": created_at,
        "updated_at": updated_at,
    }


def _canonical_record(item):
    return {
        "id": item["id"],
        "kind": item["kind"],
        "title": item["title"],
        "description": item["description"],
        "status": item["status"],
        "owner": item["owner"],
        "due_date": item["due_date"],
        "next_step": item["next_step"],
        "evidence_pointers": item["evidence_pointers"],
        "tags": item["tags"],
        "metadata": item["metadata"],
        "priority": item["priority"],
        "version": item["version"],
        "created_by": item["created_by"],
        "updated_by": item["updated_by"],
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
    }


def _expand_item(raw):
    if not isinstance(raw, dict) or "kind" not in raw:
        return copy.deepcopy(raw)
    evidence = raw.get("evidence_pointers")
    if evidence is None:
        evidence = raw.get("evidence", raw.get("evidence_refs", []))
    return _make_base(
        raw["id"],
        {
            "kind": raw["kind"],
            "title": raw["title"],
            "description": raw.get("description", ""),
            "status": raw["status"],
            "owner": raw["owner"],
            "due_date": raw.get("due_date"),
            "next_step": raw.get("next_step"),
            "evidence_pointers": evidence,
            "tags": list(raw.get("tags", [])),
            "metadata": dict(raw.get("metadata", {})),
            "priority": raw.get("priority"),
        },
        raw["version"],
        raw["created_by"],
        raw["updated_by"],
        raw["created_at"],
        raw["updated_at"],
    )


def _wrap(item, *, expand=True):
    if not expand:
        return item
    return {**copy.deepcopy(item), "item": copy.deepcopy(item)}


def _canonical_from_base(item):
    return {
        "kind": item["kind"],
        "title": item["title"],
        "description": item["description"],
        "status": item["status"],
        "owner": item["owner"],
        "due_date": item["due_date"],
        "next_step": item["next_step"],
        "evidence_pointers": copy.deepcopy(item["evidence_pointers"]),
        "tags": list(item["tags"]),
        "metadata": dict(item["metadata"]),
        "priority": item["priority"],
    }


def _changed_fields(old_canonical, new_canonical):
    if old_canonical is None:
        return list(CANONICAL_FIELDS)
    return [f for f in CANONICAL_FIELDS if old_canonical.get(f) != new_canonical.get(f)]


def _row_to_item(row, *, expand=True):
    canonical = {
        "kind": row["kind"],
        "title": row["title"],
        "description": row["description"],
        "status": row["status"],
        "owner": row["owner"],
        "due_date": row["due_date"],
        "next_step": row["next_step"],
        "evidence_pointers": json.loads(row["evidence_json"]),
        "tags": json.loads(row["tags_json"]),
        "metadata": json.loads(row["metadata_json"]),
        "priority": json.loads(row["priority_json"]),
    }
    return _make_base(
        row["id"], canonical, row["version"], row["created_by"],
        row["updated_by"], row["created_at"], row["updated_at"],
        expand=expand,
    )


# ---------------------------------------------------------------------------
# Database helpers
# ---------------------------------------------------------------------------

def _validated_db_path(db):
    if isinstance(db, os.PathLike):
        db = os.fspath(db)
    if not isinstance(db, str):
        _fail("db must be a string path")
    if not db.strip():
        _fail("db must not be empty")
    if len(db) > MAX_DB_LEN or "\x00" in db:
        _fail("db path is invalid")
    return db


def _file_key(path: Path):
    try:
        st = os.stat(path)
        return (os.path.realpath(path), st.st_dev, st.st_ino)
    except OSError:
        return None


def _should_prune_idempotency(file_key):
    if file_key is None:
        return True
    now = time.monotonic()
    with _PRUNE_LOCK:
        state = _PRUNE_STATE.get(file_key)
        if state is None:
            _PRUNE_STATE[file_key] = [0, now]
            return True
        writes = state[0] + 1
        if writes >= _PRUNE_EVERY_WRITES or (now - state[1]) >= _PRUNE_EVERY_SECONDS:
            state[0] = 0
            state[1] = now
            return True
        state[0] = writes
        return False


def _prune_idempotency_keys(conn, file_key):
    if not _should_prune_idempotency(file_key):
        return
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=_IDEMPOTENCY_RETENTION_DAYS)
    ).isoformat()
    conn.execute("DELETE FROM idempotency_keys WHERE created_at < ?", (cutoff,))


def _ensure_initialized(conn, path: Path):
    key = _file_key(path)
    if key is not None:
        with _INIT_LOCK:
            if key in _INITIALIZED:
                return
    with _INIT_LOCK:
        key = _file_key(path)
        if key is not None and key in _INITIALIZED:
            return
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        if conn.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if conn.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
                    for stmt in _SCHEMA_STATEMENTS:
                        conn.execute(stmt)
                    conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                conn.execute("COMMIT")
            except BaseException:
                _rollback_quietly(conn)
                raise
        else:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_idempotency_keys_created_at"
                " ON idempotency_keys(created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_work_items_updated_at"
                " ON work_items(updated_at DESC)"
            )
        key = _file_key(path)
        if key is not None:
            _INITIALIZED.add(key)


def _connect(db):
    db = _validated_db_path(db)
    conn = None
    try:
        if db == ":memory:":
            path = None
            conn = sqlite3.connect(":memory:", timeout=5.0, isolation_level=None)
        else:
            path = Path(db).expanduser()
            if path.exists() and path.is_dir():
                _fail("db path must be a file, not a directory")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ValueError(f"invalid database path: {exc}") from exc
            conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        if path is None:
            conn.executescript(_SCHEMA)
        else:
            _ensure_initialized(conn, path)
    except ValueError:
        if conn is not None:
            conn.close()
        raise
    except (sqlite3.Error, OSError) as exc:
        if conn is not None:
            conn.close()
        raise ValueError(f"invalid database: {exc}") from exc
    return conn


def _begin(conn, immediate=True):
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")


def _rollback_quietly(conn):
    try:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass


def _fetch_item(conn, item_id, *, expand=True):
    row = conn.execute("SELECT * FROM work_items WHERE id = ?", (item_id,)).fetchone()
    return _row_to_item(row, expand=expand) if row is not None else None


def _fetch_history(conn, item_id, version, *, expand=True):
    row = conn.execute(
        "SELECT * FROM work_item_history WHERE item_id = ? AND version = ?",
        (item_id, version),
    ).fetchone()
    if row is None:
        return None
    raw = json.loads(row["snapshot_json"])
    return {
        "actor": row["actor"],
        "action": row["action"],
        "snapshot": _expand_item(raw) if expand else raw,
        "changed_fields": json.loads(row["changed_fields_json"]),
        "created_at": row["created_at"],
    }


def _fetch_idempotency(conn, key):
    row = conn.execute(
        "SELECT * FROM idempotency_keys WHERE key = ?", (key,)
    ).fetchone()
    return row


def _check_idempotency(row, action, fingerprint, *, expand=True):
    """Return stored result item on replay, raise on key reuse, else None."""
    if row is None:
        return None
    if row["action"] != action or row["fingerprint"] != fingerprint:
        _fail("idempotency_key was already used with a different payload")
    raw = json.loads(row["result_json"])
    return _expand_item(raw) if expand else raw


def _store_idempotency(conn, key, actor, action, fingerprint, item, now, file_key=None):
    if key is None:
        return
    _prune_idempotency_keys(conn, file_key)
    conn.execute(
        "INSERT INTO idempotency_keys"
        " (key, actor, action, fingerprint, item_id, result_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (key, actor, action, fingerprint, item["id"],
         json.dumps(_canonical_record(item), ensure_ascii=False, sort_keys=True), now),
    )


def _insert_history(conn, item, actor, action, changed_fields, now):
    conn.execute(
        "INSERT INTO work_item_history"
        " (item_id, version, actor, action, snapshot_json, changed_fields_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (item["id"], item["version"], actor, action,
         json.dumps(_canonical_record(item), ensure_ascii=False, sort_keys=True),
         json.dumps(changed_fields, ensure_ascii=False), now),
    )


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------

def _do_create(conn, actor, canonical, client_id, idem_key, *, file_key=None, expand=True):
    fingerprint = _fingerprint(
        {"action": "create", "id": client_id, "fields": canonical}
    )
    _begin(conn)
    try:
        if idem_key is not None:
            stored = _check_idempotency(
                _fetch_idempotency(conn, idem_key), "create", fingerprint, expand=expand
            )
            if stored is not None:
                conn.execute("COMMIT")
                return _wrap(stored, expand=expand)

        if client_id is not None:
            existing = _fetch_item(conn, client_id, expand=expand)
            if existing is not None:
                if _canonical_from_base(existing) != canonical:
                    _fail("work item id already exists with a different payload")
                first = _fetch_history(conn, client_id, 1, expand=expand)
                result_item = first["snapshot"] if first else existing
                now = _utc_now()
                _store_idempotency(
                    conn, idem_key, actor, "create", fingerprint, result_item, now, file_key
                )
                conn.execute("COMMIT")
                return _wrap(result_item, expand=expand)

        item_id = client_id or str(uuid.uuid4())
        attempts = 0
        while (
            client_id is None
            and conn.execute("SELECT 1 FROM work_items WHERE id = ?", (item_id,)).fetchone()
            is not None
        ):
            attempts += 1
            if attempts > 5:
                _fail("could not allocate a work item id")
            item_id = str(uuid.uuid4())

        now = _utc_now()
        item = _make_base(item_id, canonical, 1, actor, actor, now, now, expand=expand)
        conn.execute(
            "INSERT INTO work_items"
            " (id, kind, title, description, status, owner, due_date, next_step,"
            "  evidence_json, tags_json, metadata_json, priority_json, version,"
            "  created_by, updated_by, created_at, updated_at, idempotency_key)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item_id, canonical["kind"], canonical["title"],
                canonical["description"], canonical["status"], canonical["owner"],
                canonical["due_date"], canonical["next_step"],
                json.dumps(canonical["evidence_pointers"], ensure_ascii=False),
                json.dumps(canonical["tags"], ensure_ascii=False),
                json.dumps(canonical["metadata"], ensure_ascii=False),
                json.dumps(canonical["priority"]),
                1, actor, actor, now, now, idem_key,
            ),
        )
        _insert_history(conn, item, actor, "create", list(CANONICAL_FIELDS), now)
        _store_idempotency(conn, idem_key, actor, "create", fingerprint, item, now, file_key)
        conn.execute("COMMIT")
        return _wrap(item, expand=expand)
    except BaseException:
        _rollback_quietly(conn)
        raise


def _do_update(conn, actor, item_id, changes, expected_version, idem_key, *, file_key=None, expand=True):
    fingerprint = _fingerprint(
        {
            "action": "update",
            "id": item_id,
            "expected_version": expected_version,
            "changes": changes,
        }
    )
    _begin(conn)
    try:
        if idem_key is not None:
            stored = _check_idempotency(
                _fetch_idempotency(conn, idem_key), "update", fingerprint, expand=expand
            )
            if stored is not None:
                conn.execute("COMMIT")
                return _wrap(stored, expand=expand)

        current = _fetch_item(conn, item_id, expand=False)
        if current is None:
            _fail("work item not found")
        if expected_version is not None and expected_version != current["version"]:
            _fail(
                f"version conflict: expected version {expected_version}, "
                f"current version is {current['version']}"
            )

        old_canonical = _canonical_from_base(current)
        new_canonical = copy.deepcopy(old_canonical)
        for field, value in changes.items():
            if field == "metadata":
                if value is None:
                    new_canonical[field] = {}
                else:
                    merged = dict(old_canonical["metadata"])
                    merged.update(value)
                    new_canonical[field] = merged
            else:
                new_canonical[field] = copy.deepcopy(value)

        now = _utc_now()
        new_version = current["version"] + 1
        item = _make_base(
            item_id, new_canonical, new_version,
            current["created_by"], actor, current["created_at"], now,
            expand=expand,
        )
        cursor = conn.execute(
            "UPDATE work_items SET kind = ?, title = ?, description = ?,"
            " status = ?, owner = ?, due_date = ?, next_step = ?,"
            " evidence_json = ?, tags_json = ?, metadata_json = ?,"
            " priority_json = ?, version = ?, updated_by = ?, updated_at = ?"
            " WHERE id = ? AND version = ?",
            (
                new_canonical["kind"], new_canonical["title"],
                new_canonical["description"], new_canonical["status"],
                new_canonical["owner"], new_canonical["due_date"],
                new_canonical["next_step"],
                json.dumps(new_canonical["evidence_pointers"], ensure_ascii=False),
                json.dumps(new_canonical["tags"], ensure_ascii=False),
                json.dumps(new_canonical["metadata"], ensure_ascii=False),
                json.dumps(new_canonical["priority"]),
                new_version, actor, now, item_id, current["version"],
            ),
        )
        if cursor.rowcount != 1:
            _fail("version conflict")
        changed = _changed_fields(old_canonical, new_canonical)
        _insert_history(conn, item, actor, "update", changed, now)
        _store_idempotency(conn, idem_key, actor, "update", fingerprint, item, now, file_key)
        conn.execute("COMMIT")
        return _wrap(item, expand=expand)
    except BaseException:
        _rollback_quietly(conn)
        raise


def _do_get(conn, item_id, requested_version, *, expand=True):
    if requested_version is not None:
        exists = conn.execute(
            "SELECT 1 FROM work_items WHERE id = ?", (item_id,)
        ).fetchone()
        if exists is None:
            _fail("work item not found")
        entry = _fetch_history(conn, item_id, requested_version, expand=expand)
        if entry is None:
            _fail("version not found")
        return _wrap(entry["snapshot"], expand=expand)
    item = _fetch_item(conn, item_id, expand=expand)
    if item is None:
        _fail("work item not found")
    return _wrap(item, expand=expand)


def _parse_sort(raw):
    if raw is None:
        return "created_at", False
    if not isinstance(raw, str):
        _fail("sort must be a string")
    text = raw.strip().lower()
    if len(text) > 60:
        _fail("sort is invalid")
    descending = False
    if text.startswith("-"):
        descending = True
        text = text[1:]
    elif text.endswith("_desc"):
        descending = True
        text = text[: -len("_desc")]
    elif text.endswith("_asc"):
        text = text[: -len("_asc")]
    aliases = {
        "created": "created_at",
        "updated": "updated_at",
        "due": "due_date",
        "deadline": "due_date",
    }
    text = aliases.get(text, text)
    if text in {"created_at", "updated_at", "due_date", "title", "owner", "status", "kind", "id"}:
        return text, descending
    _fail(f"invalid sort: {raw!r}")


def _do_list(conn, fields, specials, *, expand=True):
    limit, offset = _parse_pagination(specials, 50)

    conditions = []
    params = []

    if fields.get("kind") is not None:
        conditions.append("kind = ?")
        params.append(_normalize_kind(fields["kind"]))

    if fields.get("status") is not None:
        status = _normalize_status(fields["status"])
        if status in _DONE_STATUSES:
            placeholders = ", ".join("?" for _ in _DONE_STATUSES)
            conditions.append(f"status IN ({placeholders})")
            params.extend(_DONE_STATUSES)
        elif status in _CANCELLED_STATUSES:
            placeholders = ", ".join("?" for _ in _CANCELLED_STATUSES)
            conditions.append(f"status IN ({placeholders})")
            params.extend(_CANCELLED_STATUSES)
        else:
            conditions.append("status = ?")
            params.append(status)

    if fields.get("owner") is not None:
        conditions.append("owner = ?")
        params.append(_normalize_owner(fields["owner"]))

    search = specials.get("search")
    has_search = False
    if search is not None:
        if not isinstance(search, str):
            _fail("search must be a string")
        term = search.strip()
        if len(term) > MAX_SEARCH_LEN:
            _fail("search is too long")
        if term:
            has_search = True
            escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            conditions.append(
                "(title LIKE ? ESCAPE '\\' OR description LIKE ? ESCAPE '\\'"
                " OR next_step LIKE ? ESCAPE '\\' OR owner LIKE ? ESCAPE '\\'"
                " OR id LIKE ? ESCAPE '\\')"
            )
            params.extend([pattern] * 5)

    overdue = specials.get("overdue")
    if overdue is not None:
        if type(overdue) is not bool:
            _fail("overdue must be a boolean")
        if overdue:
            today = date.today().isoformat()
            placeholders = ", ".join("?" for _ in _TERMINAL_STATUSES)
            conditions.append(
                f"due_date IS NOT NULL AND due_date < ?"
                f" AND status NOT IN ({placeholders})"
            )
            params.append(today)
            params.extend(_TERMINAL_STATUSES)

    def _due_date_param(key):
        raw = specials.get(key)
        if raw is None:
            return None
        normalized = _normalize_due_date(raw)
        return normalized[:10]

    exact = _due_date_param("due_exact")
    if exact is not None:
        conditions.append("due_date >= ? AND due_date < ?")
        params.extend((exact, _next_day(exact)))
    before = _due_date_param("due_before")
    if before is not None:
        conditions.append("due_date < ?")
        params.append(before)
    on_before = _due_date_param("due_on_or_before")
    if on_before is not None:
        conditions.append("due_date < ?")
        params.append(_next_day(on_before))
    after = _due_date_param("due_after")
    if after is not None:
        conditions.append("due_date >= ?")
        params.append(_next_day(after))
    on_after = _due_date_param("due_on_or_after")
    if on_after is not None:
        conditions.append("due_date >= ?")
        params.append(on_after)

    sort_col, descending = _parse_sort(specials.get("sort"))

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    select_cols = "*" if expand else _SUMMARY_COLUMNS_SQL

    direction = "DESC" if descending else "ASC"
    if sort_col == "created_at":
        order = "rowid ASC" if not descending else "rowid DESC"
    else:
        # When searching, unary + keeps SQLite from walking the whole sort
        # index to find a few matching rows.
        column = f"+{sort_col}" if has_search else sort_col
        order = f"{column} {direction} NULLS LAST, rowid ASC"

    if has_search:
        rows = conn.execute(
            f"SELECT {select_cols}, COUNT(*) OVER () AS _total"
            f" FROM work_items {where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        if rows:
            total = rows[0]["_total"]
        elif offset > 0:
            total = conn.execute(
                f"SELECT COUNT(*) FROM work_items {where}", params
            ).fetchone()[0]
        else:
            total = 0
    else:
        total = conn.execute(
            f"SELECT COUNT(*) FROM work_items {where}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT {select_cols} FROM work_items {where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()

    if expand:
        items = [_row_to_item(row) for row in rows]
    else:
        items = [{col: row[col] for col in _SUMMARY_COLUMNS} for row in rows]
    return {
        "items": items,
        "work_items": items,
        "results": items,
        "total": total,
        "count": len(items),
        "returned": len(items),
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
    }


def _history_summary_entry(row):
    return {
        "id": row["id"],
        "version": row["version"],
        "title": row["title"],
        "owner": row["owner"],
        "status": row["status"],
        "kind": row["kind"],
        "due_date": row["due_date"],
        "next_step": row["next_step"],
        "updated_at": row["updated_at"],
        "actor": row["actor"],
        "changed_fields": json.loads(row["changed_fields_json"]),
    }


def _history_entry(row, *, expand=True):
    raw = json.loads(row["snapshot_json"])
    snapshot = _expand_item(raw) if expand else raw
    changed = json.loads(row["changed_fields_json"])
    entry = copy.deepcopy(snapshot)
    entry["actor"] = row["actor"]
    entry["action"] = row["action"]
    entry["timestamp"] = row["created_at"]
    entry["changed_at"] = row["created_at"]
    entry["recorded_at"] = row["created_at"]
    entry["at"] = row["created_at"]
    entry["changed_fields"] = list(changed)
    entry["fields"] = list(changed)
    if expand:
        entry["snapshot"] = copy.deepcopy(snapshot)
        entry["item"] = copy.deepcopy(snapshot)
    return entry


def _do_history(conn, item_id, requested_version, specials, *, expand=True):
    if not expand:
        exists = conn.execute(
            "SELECT 1 FROM work_items WHERE id = ?", (item_id,)
        ).fetchone()
        if exists is None:
            _fail("work item not found")
        limit, offset = _parse_pagination(specials, 100)
        if requested_version is not None:
            row = conn.execute(
                f"SELECT {_HISTORY_SUMMARY_SELECT}"
                " FROM work_item_history WHERE item_id = ? AND version = ?",
                (item_id, requested_version),
            ).fetchone()
            if row is None:
                _fail("version not found")
            entries = [_history_summary_entry(row)]
            total = 1
        else:
            rows = conn.execute(
                f"SELECT {_HISTORY_SUMMARY_SELECT}, COUNT(*) OVER () AS _total"
                " FROM work_item_history WHERE item_id = ?"
                " ORDER BY version ASC LIMIT ? OFFSET ?",
                (item_id, limit, offset),
            ).fetchall()
            if rows:
                total = rows[0]["_total"]
            elif offset > 0:
                total = conn.execute(
                    "SELECT COUNT(*) FROM work_item_history WHERE item_id = ?",
                    (item_id,),
                ).fetchone()[0]
            else:
                total = 0
            entries = [_history_summary_entry(row) for row in rows]
        return {
            "id": item_id,
            "item": None,
            "history": entries,
            "versions": entries,
            "entries": entries,
            "items": entries,
            "total": total,
            "count": len(entries),
            "limit": limit,
            "offset": offset,
        }

    item = _fetch_item(conn, item_id)
    if item is None:
        _fail("work item not found")
    limit, offset = _parse_pagination(specials, 100)

    if requested_version is not None:
        row = conn.execute(
            "SELECT * FROM work_item_history WHERE item_id = ? AND version = ?",
            (item_id, requested_version),
        ).fetchone()
        if row is None:
            _fail("version not found")
        entries = [_history_entry(row, expand=expand)]
        total = 1
        return {
            "id": item_id,
            "item": copy.deepcopy(item) if expand else item,
            "history": entries,
            "versions": entries,
            "entries": entries,
            "items": entries,
            "total": total,
            "count": len(entries),
            "limit": limit,
            "offset": offset,
        }

    total = conn.execute(
        "SELECT COUNT(*) FROM work_item_history WHERE item_id = ?", (item_id,)
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT * FROM work_item_history WHERE item_id = ?"
        " ORDER BY version ASC LIMIT ? OFFSET ?",
        (item_id, limit, offset),
    ).fetchall()
    entries = [_history_entry(row, expand=expand) for row in rows]
    return {
        "id": item_id,
        "item": copy.deepcopy(item) if expand else item,
        "history": entries,
        "versions": entries,
        "entries": entries,
        "items": entries,
        "total": total,
        "count": len(entries),
        "limit": limit,
        "offset": offset,
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _run_internal(db: str, actor: str, action: str, args: dict, *, expand: bool = True) -> dict:
    db = _validated_db_path(db)

    if not isinstance(actor, str) or not actor.strip():
        _fail("actor must be a non-empty string")
    actor = actor.strip()
    if len(actor) > MAX_ACTOR_LEN or _ANY_CONTROL_RE.search(actor):
        _fail("actor is invalid")

    if not isinstance(action, str):
        _fail("action must be a string")
    action_name = action.strip().lower()
    if action_name not in {"list", "get", "create", "update", "history"}:
        _fail(f"unknown action: {action!r}")

    if not isinstance(args, dict):
        _fail("args must be an object")
    try:
        if len(_canonical_json(args)) > MAX_ARGS_JSON:
            _fail("args are too large")
    except ValueError:
        raise
    except (TypeError, OverflowError):
        _fail("args must contain JSON-compatible values")

    # Pure validation / normalisation first, so bad input never touches the DB.
    if action_name == "create":
        fields, specials = _extract(args, set(CANONICAL_FIELDS), {"id", "idempotency_key"})
        canonical, client_id, idem_key = _normalize_create(fields, specials, actor)
        parsed = (canonical, client_id, idem_key)
    elif action_name == "update":
        fields, specials = _extract(
            args, set(CANONICAL_FIELDS), {"id", "expected_version", "idempotency_key"}
        )
        item_id = _requested_id(specials)
        changes, expected_version, idem_key = _normalize_update(fields, specials)
        parsed = (item_id, changes, expected_version, idem_key)
    elif action_name == "get":
        _fields, specials = _extract(args, set(), {"id", "expected_version"})
        parsed = (_requested_id(specials), _requested_version(specials))
    elif action_name == "history":
        _fields, specials = _extract(
            args, set(), {"id", "expected_version", "limit", "offset", "page"}
        )
        parsed = (
            _requested_id(specials),
            _requested_version(specials),
            specials,
        )
    else:  # list
        list_fields, specials = _extract(
            args,
            {"kind", "status", "owner"},
            {
                "limit", "offset", "page", "search", "overdue", "due_exact",
                "due_before", "due_on_or_before", "due_after", "due_on_or_after",
                "sort",
            },
        )
        # Validate filter values before opening the database.
        if list_fields.get("kind") is not None:
            _normalize_kind(list_fields["kind"])
        if list_fields.get("status") is not None:
            _normalize_status(list_fields["status"])
        if list_fields.get("owner") is not None:
            _normalize_owner(list_fields["owner"])
        _parse_pagination(specials, 50)
        _parse_sort(specials.get("sort"))
        if specials.get("search") is not None and not isinstance(specials["search"], str):
            _fail("search must be a string")
        if specials.get("overdue") is not None and type(specials["overdue"]) is not bool:
            _fail("overdue must be a boolean")
        for key in ("due_exact", "due_before", "due_on_or_before", "due_after", "due_on_or_after"):
            if specials.get(key) is not None:
                _normalize_due_date(specials[key])
        parsed = (list_fields, specials)

    file_key = None if db == ":memory:" else _file_key(Path(db).expanduser())
    conn = _connect(db)
    if file_key is None and db != ":memory:":
        file_key = _file_key(Path(db).expanduser())
    try:
        try:
            if action_name == "create":
                return _do_create(conn, actor, *parsed, file_key=file_key, expand=expand)
            if action_name == "update":
                return _do_update(conn, actor, *parsed, file_key=file_key, expand=expand)
            if action_name == "get":
                return _do_get(conn, *parsed, expand=expand)
            if action_name == "history":
                return _do_history(conn, *parsed, expand=expand)
            return _do_list(conn, *parsed, expand=expand)
        except sqlite3.Error as exc:
            raise ValueError(f"database error: {exc}") from exc
    finally:
        conn.close()


def run(db: str, actor: str, action: str, args: dict) -> dict:
    return _run_internal(db, actor, action, args, expand=True)


def for_agent(db, actor, action, args):
    """Expose one compact representation per record, with mandatory write guards."""
    if action == "brief":
        return brief(db, args)
    if action in ("create", "update") and not args.get("idempotency_key"):
        raise ValueError("idempotency_key required")
    if action == "update" and type(args.get("expected_version")) is not int:
        raise ValueError("expected_version required")
    if action in ("history", "list"):
        args = {"limit": 10, **args}
        if type(args["limit"]) is not int or not 1 <= args["limit"] <= 25:
            raise ValueError("limit must be 1–25")
    result = _run_internal(db, actor, action, args, expand=False)
    if action in ("history", "list"):
        key = "history" if action == "history" else "items"
        fields = ("id", "version", "title", "owner", "status", "kind", "due_date",
                  "next_step", "updated_at", "actor", "changed_fields")
        return {key: [{k: row[k] for k in fields if row.get(k)} for row in result[key]],
                "total": result["total"], "offset": result["offset"], "has_more": result["offset"] + len(result[key]) < result["total"]}
    fields = (*CANONICAL_FIELDS, "id", "version", "created_by", "updated_by", "created_at", "updated_at")
    return {k: result[k] for k in fields if result.get(k) not in (None, "", [], {})}


def brief(db, args):
    """A bounded view of unresolved work without reading source material."""
    limit = args.get("limit", 8)
    if type(limit) is not int or not 1 <= limit <= 20 or set(args) - {"limit", "owner"}:
        raise ValueError("Expected optional owner and limit 1-20")
    owner = _normalize_owner(args["owner"]) if "owner" in args else None
    today = datetime.now(timezone.utc).date().isoformat()
    where = f"status NOT IN ({_BRIEF_TERMINAL_STATUSES_SQL})"
    params = []
    if owner is not None:
        where += " AND owner = ?"
        params.append(owner)
    params.extend((_next_day(today), limit))
    conn = _connect(db)
    try:
        rows = conn.execute(f"""
            SELECT id, title, kind, version, owner, due_date, status, next_step,
                   count(*) OVER () AS total
            FROM work_items
            WHERE {where}
            ORDER BY CASE WHEN due_date < ? THEN 0
                          WHEN status='blocked' THEN 1
                          WHEN due_date IS NOT NULL THEN 2 ELSE 3 END,
                     due_date, updated_at DESC, id
            LIMIT ?""", params).fetchall()
        return {"as_of_utc":today, "unresolved": rows[0]["total"] if rows else 0,
                "items":[{k: row[k] for k in row.keys() if k != "total" and row[k]} for row in rows]}
    finally:
        conn.close()
