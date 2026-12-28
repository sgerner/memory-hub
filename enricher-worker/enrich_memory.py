import asyncio
from collections import Counter
import json
import logging
import os
import re
import signal
from datetime import datetime, timezone

import aiohttp
import requests

import connection as provider_connection
import reflection_worker
from connection import ProviderError

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

AGENTMEMORY_URL = os.getenv("AGENTMEMORY_URL", "http://agentmemory:3111")
AGENTMEMORY_TOKEN = os.getenv("AGENTMEMORY_TOKEN")
SETTINGS_PATH = "/app/config/settings.json"
STATUS_PATH = os.getenv("STATUS_PATH", "/app/status/enricher-worker.json")
WORKER_NAME = "enricher-worker"
ENRICH_CATEGORIES = [
    item.strip()
    for item in os.getenv("ENRICH_CATEGORIES", "emails,obsidian,documents,code").split(",")
    if item.strip()
]
ENRICH_EMAIL_STRATEGY = os.getenv("ENRICH_EMAIL_STRATEGY", "all").strip().lower()
ENRICH_EMAIL_MAX_CHARS = int(os.getenv("ENRICH_EMAIL_MAX_CHARS", "1500"))
ENRICH_EMAIL_REQUIRE_NO_ATTACHMENTS = os.getenv("ENRICH_EMAIL_REQUIRE_NO_ATTACHMENTS", "true").strip().lower() in {"1", "true", "yes", "on"}

BATCH_SIZE = 100
MAX_PENDING_SCAN_PAGES = max(1, int(os.getenv("ENRICH_MAX_PENDING_SCAN_PAGES", "20")))
SLEEP_INTERVAL = 10
# Gives the backend time to come up after a deployment.
REFLECTION_START_DELAY_SECONDS = 60
IDLE_BACKOFF_SCHEDULE = (10, 20, 45)
ENRICHMENT_VERSION = "2"
CATEGORY_LABELS = {
    "emails": "email message",
    "obsidian": "Obsidian note",
    "documents": "document",
    "code": "code file",
    "agent": "agent interaction",
}
EXCLUDED_METADATA_KEYS = {
    "id",
    "document",
    "embedding",
    "created_at",
    "updated_at",
    "needs_enrichment",
    "enrichment_version",
}
SOURCE_METADATA_PRIORITY = {
    "emails": ["subject", "from", "sender", "to", "cc", "bcc", "thread", "thread_id", "message_id", "date", "timestamp", "account", "folder", "label"],
    "documents": ["title", "name", "path", "file_path", "filepath", "filename", "source", "origin", "project", "author", "tags", "folder"],
    "obsidian": ["title", "name", "path", "vault", "note", "tags", "frontmatter", "project", "source"],
    "code": ["repository", "repo", "path", "file_path", "filename", "language", "symbol", "symbols", "module", "package", "branch", "project"],
    "agent": ["memory_kind", "created_by", "session_id", "conversation_id", "repo", "topic", "importance", "plugin", "hook_event"],
}
HEURISTIC_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "have", "your", "you", "are", "not", "but",
    "was", "were", "will", "can", "could", "should", "would", "there", "their", "about", "into", "over",
    "then", "than", "when", "what", "which", "where", "who", "why", "how", "has", "had", "been", "its",
    "our", "out", "use", "used", "using", "one", "two", "also", "any", "all", "more", "most", "some",
    "can", "may", "might", "need", "needs", "needto", "please", "thanks", "thank", "subject", "re", "fw",
    "fwd", "doc", "note", "email", "message", "file", "code", "project",
}

memory_session = requests.Session()
if AGENTMEMORY_TOKEN:
    memory_session.headers.update({"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"})


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def save_status(status):
    os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
    temp_path = f"{STATUS_PATH}.tmp"
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(status, handle)
    os.replace(temp_path, STATUS_PATH)


def load_json(path, fallback):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return fallback
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        logger.error("Could not load %s: %s", path, exc)
        return fallback


def load_settings():
    settings = {
        "batch_size": BATCH_SIZE,
        "sleep_interval": SLEEP_INTERVAL,
        "text_limit": 8000,
        "enrich_categories": ENRICH_CATEGORIES,
        "email_strategy": ENRICH_EMAIL_STRATEGY,
        "email_max_chars": ENRICH_EMAIL_MAX_CHARS,
        "email_require_no_attachments": ENRICH_EMAIL_REQUIRE_NO_ATTACHMENTS,
    }
    configured = load_json(SETTINGS_PATH, {})
    for key in ("sleep_interval", "text_limit"):
        if key in configured:
            settings[key] = int(configured[key])
    return settings


def iso_from_epoch(epoch_seconds: float) -> str:
    if epoch_seconds <= 0:
        return ""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat()


def save_cycle_status(settings, chosen, status, started_at=None, **fields):
    now = utc_now()
    save_status(
        {
            "service": WORKER_NAME,
            "status": status,
            "last_cycle_started_at": started_at or now,
            "last_cycle_finished_at": now,
            "primary_provider": provider_connection.describe(chosen) if chosen else "none",
            "email_strategy": settings["email_strategy"],
            "enrich_categories": settings["enrich_categories"],
            "batch_size": settings["batch_size"],
            **fields,
            "updated_at": now,
        }
    )


def normalize_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.replace("\x00", "").strip()
    return str(value).replace("\x00", "").strip()


def normalize_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return normalize_text(value).lower() in {"1", "true", "yes", "y", "on"}


def normalize_list(value, max_items: int = 8):
    if isinstance(value, list):
        items = [normalize_text(item) for item in value]
    elif isinstance(value, str):
        text = normalize_text(value)
        if not text:
            items = []
        else:
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, list):
                items = [normalize_text(item) for item in parsed]
            else:
                items = [part.strip() for part in re.split(r"[,\n;]+", text) if part.strip()]
    else:
        items = []

    seen = set()
    result = []
    for item in items:
        lowered = item.lower()
        if not item or lowered in seen:
            continue
        seen.add(lowered)
        result.append(item)
        if len(result) >= max_items:
            break
    return result


def display_name(key: str) -> str:
    return key.replace("_", " ").strip().title()


def normalize_metadata_value(value, max_length: int = 240) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        text = "; ".join(normalize_list(value, max_items=12))
    elif isinstance(value, dict):
        try:
            text = json.dumps(value, ensure_ascii=True, sort_keys=True)
        except Exception:
            text = normalize_text(value)
    else:
        text = normalize_text(value)
    return text[:max_length]


def split_sentences(text: str, max_sentences: int = 2, max_chars: int = 400) -> str:
    clean = normalize_text(text)
    if not clean:
        return ""
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", clean) if part.strip()]
    summary = " ".join(sentences[:max_sentences]).strip()
    if not summary:
        summary = clean[:max_chars].strip()
    return summary[:max_chars].strip()


def pick_metadata_value(metadata: dict, keys: list[str]) -> str:
    for key in keys:
        value = normalize_text(metadata.get(key))
        if value:
            return value
    return ""


def basename_without_extension(path: str) -> str:
    base = os.path.basename(normalize_text(path))
    if not base:
        return ""
    return os.path.splitext(base)[0]


def extract_keywords(text: str, limit: int = 6) -> list[str]:
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9#+_.-]{2,}", normalize_text(text).lower())
    counts = Counter(token for token in tokens if token not in HEURISTIC_STOPWORDS and not token.isdigit())
    return [word for word, _ in counts.most_common(limit)]


def extract_email_addresses(text: str) -> list[str]:
    return normalize_list(re.findall(r"[\w\.-]+@[\w\.-]+\.\w+", normalize_text(text)), max_items=12)


def parse_category_selection(value) -> list[str]:
    if isinstance(value, list):
        return [normalize_text(item) for item in value if normalize_text(item)]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return ["emails", "obsidian", "documents", "code"]


def email_matches_strategy(text: str, source_metadata: dict, settings: dict) -> bool:
    strategy = normalize_text(settings.get("email_strategy", ENRICH_EMAIL_STRATEGY)).lower()
    max_chars = int(settings.get("email_max_chars", ENRICH_EMAIL_MAX_CHARS))
    require_no_attachments = bool(settings.get("email_require_no_attachments", ENRICH_EMAIL_REQUIRE_NO_ATTACHMENTS))
    body = normalize_text(strip_existing_enrichment(text))
    if not body:
        return False
    has_attachments = "attachments:" in body.lower() or "attachment content:" in body.lower()
    small_email = len(body) <= max_chars and (not require_no_attachments or not has_attachments)
    if strategy in {"all", ""}:
        return True
    if strategy == "small_only":
        return small_email
    if strategy == "large_only":
        return not small_email
    if strategy == "no_attachments":
        return not has_attachments
    if strategy == "off":
        return False
    return True


def extract_dates(text: str, metadata: dict) -> list[str]:
    dates = []
    for key in ("date", "datetime", "sent_at", "received_at", "created_at", "updated_at", "timestamp"):
        value = normalize_text(metadata.get(key))
        if value:
            dates.append(value)
    dates.extend(re.findall(r"\b\d{4}-\d{2}-\d{2}\b", normalize_text(text)))
    dates.extend(re.findall(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b", normalize_text(text)))
    return normalize_list(dates, max_items=8)


def extract_action_items(text: str) -> list[str]:
    items = []
    for line in normalize_text(text).splitlines():
        lowered = line.lower()
        if any(phrase in lowered for phrase in ("todo", "follow up", "please", "need to", "needs to", "action item", "can you", "should", "must")):
            cleaned = line.strip(" -*•\t")
            if cleaned:
                items.append(cleaned)
        if len(items) >= 5:
            break
    if not items and "?" in text:
        items.append("Review open questions")
    return normalize_list(items, max_items=5)


def extract_question_lines(text: str) -> list[str]:
    lines = []
    for line in normalize_text(text).splitlines():
        cleaned = line.strip(" -*•\t")
        if cleaned.endswith("?") or cleaned.lower().startswith(("why ", "what ", "how ", "when ", "where ", "who ")):
            lines.append(cleaned)
        if len(lines) >= 4:
            break
    return normalize_list(lines, max_items=4)


def guess_language_from_path(metadata: dict) -> str:
    path = pick_metadata_value(metadata, ["path", "file_path", "filename", "name"])
    if not path:
        return ""
    ext = os.path.splitext(path)[1].lower()
    return {
        ".py": "Python",
        ".js": "JavaScript",
        ".ts": "TypeScript",
        ".tsx": "TypeScript",
        ".jsx": "JavaScript",
        ".go": "Go",
        ".rs": "Rust",
        ".java": "Java",
        ".rb": "Ruby",
        ".sh": "Shell",
        ".md": "Markdown",
        ".json": "JSON",
        ".yaml": "YAML",
        ".yml": "YAML",
    }.get(ext, "")


def extract_symbols(text: str) -> list[str]:
    patterns = [
        r"(?m)^\s*def\s+([A-Za-z_][A-Za-z0-9_]*)",
        r"(?m)^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)",
        r"(?m)^\s*function\s+([A-Za-z_][A-Za-z0-9_]*)",
        r"(?m)^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)",
        r"(?m)^\s*interface\s+([A-Za-z_][A-Za-z0-9_]*)",
        r"(?m)^\s*type\s+([A-Za-z_][A-Za-z0-9_]*)",
    ]
    symbols = []
    source = normalize_text(text)
    for pattern in patterns:
        symbols.extend(re.findall(pattern, source))
        if len(symbols) >= 12:
            break
    return normalize_list(symbols, max_items=12)


def extract_dependencies(text: str) -> list[str]:
    source = normalize_text(text)
    deps = []
    deps.extend(re.findall(r"(?m)^\s*import\s+.*?\s+from\s+['\"]([^'\"]+)['\"]", source))
    deps.extend(re.findall(r"(?m)^\s*from\s+([A-Za-z0-9_.\-\/]+)\s+import\s+", source))
    deps.extend(re.findall(r"require\(['\"]([^'\"]+)['\"]\)", source))
    return normalize_list(deps, max_items=10)


def heuristic_enrichment(category: str, text: str, source_metadata: dict) -> dict:
    source_context = build_source_context(category, source_metadata, limit=12)
    combined_context = "\n".join(part for part in [normalize_text(text), source_context] if part)

    title = pick_metadata_value(source_metadata, ["subject", "title", "name", "filename"])
    if not title:
        title = basename_without_extension(pick_metadata_value(source_metadata, ["path", "file_path", "filename", "name"]))
    if not title and category == "agent":
        title = pick_metadata_value(source_metadata, ["memory_kind", "kind", "repo", "topic"]) or split_sentences(text, max_sentences=1, max_chars=120)
    summary = split_sentences(text, max_sentences=2, max_chars=500) or title
    topic_seed = " ".join(part for part in [title, summary, source_context, normalize_text(text)[:4000]] if part)
    topics = normalize_list(extract_keywords(topic_seed, limit=8) + normalize_list(source_metadata.get("tags"), max_items=8), max_items=8)
    people = normalize_list(
        [
            *normalize_list(source_metadata.get("people"), max_items=8),
            *normalize_list(source_metadata.get("sender"), max_items=4),
            *normalize_list(source_metadata.get("from"), max_items=4),
            *normalize_list(source_metadata.get("to"), max_items=8),
            *normalize_list(source_metadata.get("cc"), max_items=8),
            *normalize_list(source_metadata.get("bcc"), max_items=8),
            *extract_email_addresses(combined_context),
        ],
        max_items=12,
    )
    organizations = normalize_list(
        [
            *normalize_list(source_metadata.get("organizations"), max_items=8),
            *normalize_list(source_metadata.get("organization"), max_items=4),
            *normalize_list(source_metadata.get("company"), max_items=4),
            *normalize_list(source_metadata.get("repo"), max_items=4),
            *normalize_list(source_metadata.get("repository"), max_items=4),
        ],
        max_items=8,
    )
    dates = extract_dates(text, source_metadata)
    action_items = extract_action_items(text)
    importance = ""
    lowered = normalize_text(text).lower()
    if any(term in lowered for term in ("urgent", "asap", "critical", "blocking", "immediately")):
        importance = "high"
    elif action_items or "?" in text:
        importance = "medium"

    sender = pick_metadata_value(source_metadata, ["sender", "from", "author"])
    recipients = normalize_list(
        [
            *normalize_list(source_metadata.get("to"), max_items=8),
            *normalize_list(source_metadata.get("cc"), max_items=8),
            *normalize_list(source_metadata.get("bcc"), max_items=8),
        ],
        max_items=12,
    )
    reply_needed = category == "emails" and (bool(action_items) or "?" in text or any(term in lowered for term in ("please reply", "please respond", "let me know", "can you")))
    thread_focus = title or summary
    project = pick_metadata_value(source_metadata, ["project", "repo", "repository", "folder"])
    key_claims = extract_question_lines(text)[:3]
    open_questions = extract_question_lines(text)
    language = pick_metadata_value(source_metadata, ["language"]) or guess_language_from_path(source_metadata)
    symbols = normalize_list(source_metadata.get("symbols"), max_items=8) or extract_symbols(text)
    purpose = split_sentences(text, max_sentences=1, max_chars=250)
    dependencies = normalize_list(source_metadata.get("dependencies"), max_items=8) or extract_dependencies(text)

    if category == "code" and not project:
        project = pick_metadata_value(source_metadata, ["repository", "repo", "package", "module"])
    if category == "agent" and not project:
        project = pick_metadata_value(source_metadata, ["repo", "conversation_id", "plugin", "topic"])
    if category in {"documents", "obsidian"} and not key_claims:
        key_claims = extract_keywords(topic_seed, limit=3)
    if category == "agent" and not key_claims:
        key_claims = extract_keywords(topic_seed, limit=3)

    return {
        "title": title or summary[:120],
        "summary": summary,
        "topics": topics,
        "people": people,
        "organizations": organizations,
        "dates": dates,
        "action_items": action_items,
        "importance": importance,
        "sender": sender,
        "recipients": recipients,
        "reply_needed": reply_needed,
        "thread_focus": thread_focus,
        "project": project,
        "key_claims": key_claims,
        "open_questions": open_questions,
        "language": language,
        "symbols": symbols,
        "purpose": purpose,
        "dependencies": dependencies,
    }


def build_source_context(category: str, metadata: dict, limit: int = 8) -> str:
    if not metadata:
        return ""

    priority = SOURCE_METADATA_PRIORITY.get(category, [])
    ordered_keys = []
    for key in priority:
        if key in metadata and key not in ordered_keys:
            ordered_keys.append(key)

    for key in sorted(metadata.keys()):
        if key in ordered_keys or key in EXCLUDED_METADATA_KEYS or key.startswith("enrichment_"):
            continue
        ordered_keys.append(key)

    lines = []
    for key in ordered_keys:
        if len(lines) >= limit:
            break
        text = normalize_metadata_value(metadata.get(key))
        if text:
            lines.append(f"{display_name(key)}: {text}")
    return "\n".join(lines)


def strip_existing_enrichment(content: str) -> str:
    text = normalize_text(content)
    if not text:
        return ""

    if text.startswith("Enrichment:"):
        parts = text.split("\n\n", 1)
        if len(parts) == 2:
            return parts[1].strip()
        return ""

    summary_index = text.find("Summary:")
    if 0 <= summary_index < 2000:
        separator_index = text.find("\n\n", summary_index)
        if separator_index != -1:
            prefix = text[:summary_index]
            if "\n" in prefix or "Body:" in prefix or "Subject:" in prefix:
                return text[separator_index + 2 :].strip()

    return text


def build_structured_block(category: str, enrichment: dict, source_context: str = "") -> str:
    lines = ["Enrichment:", f"Category: {CATEGORY_LABELS.get(category, category)}"]
    if source_context:
        lines.append("Source context:")
        lines.extend([f"- {line}" for line in source_context.splitlines() if line.strip()])

    field_order = [
        ("title", "Title"),
        ("summary", "Summary"),
        ("topics", "Topics"),
        ("people", "People"),
        ("organizations", "Organizations"),
        ("dates", "Dates"),
        ("action_items", "Action items"),
        ("importance", "Importance"),
        ("sender", "Sender"),
        ("recipients", "Recipients"),
        ("reply_needed", "Reply needed"),
        ("thread_focus", "Thread focus"),
        ("project", "Project"),
        ("key_claims", "Key claims"),
        ("open_questions", "Open questions"),
        ("language", "Language"),
        ("symbols", "Symbols"),
        ("purpose", "Purpose"),
        ("dependencies", "Dependencies"),
    ]

    for key, label in field_order:
        value = enrichment.get(key)
        if isinstance(value, list):
            value_text = "; ".join(normalize_list(value, max_items=12))
        elif isinstance(value, bool):
            value_text = "yes" if value else "no"
        else:
            value_text = normalize_text(value)
        if value_text:
            lines.append(f"{label}: {value_text}")

    lines.append("")
    return "\n".join(lines) + "\n"


def build_enriched_content(category: str, original_content: str, enrichment: dict, source_context: str = "") -> str:
    body = strip_existing_enrichment(original_content)
    structured = build_structured_block(category, enrichment, source_context)
    if body:
        return f"{structured}{body}".strip()
    return structured.strip()


def build_embedding_text(category: str, original_content: str, enrichment: dict, source_context: str = "") -> str:
    body = strip_existing_enrichment(original_content)
    body_excerpt = normalize_text(body)[:6000]
    structured = build_structured_block(category, enrichment, source_context).strip()
    parts = [structured]
    if body_excerpt:
        parts.append("Body excerpt:")
        parts.append(body_excerpt)
    return "\n\n".join(part for part in parts if part).strip()


def flatten_metadata(category: str, enrichment: dict) -> dict:
    metadata = {
        "needs_enrichment": "False",
        "enrichment_version": ENRICHMENT_VERSION,
        "enrichment_source_type": CATEGORY_LABELS.get(category, category),
    }
    for key, value in enrichment.items():
        meta_key = f"enrichment_{key}"
        if isinstance(value, list):
            metadata[meta_key] = "; ".join(normalize_list(value, max_items=12))
        elif isinstance(value, bool):
            metadata[meta_key] = "true" if value else "false"
        else:
            text = normalize_text(value)
            if text:
                metadata[meta_key] = text
    return metadata


def extract_json_object(raw_text: str):
    text = normalize_text(raw_text)
    if not text:
        return None

    if text.startswith("```"):
        fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.DOTALL | re.IGNORECASE)
        if fence_match:
            text = fence_match.group(1).strip()

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]

    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def normalize_enrichment(raw_text: str, category: str):
    parsed = extract_json_object(raw_text)
    if parsed is None:
        return {
            "title": "",
            "summary": normalize_text(raw_text),
            "topics": [],
            "people": [],
            "organizations": [],
            "dates": [],
            "action_items": [],
            "importance": "",
            "sender": "",
            "recipients": [],
            "reply_needed": False,
            "thread_focus": "",
            "project": "",
            "key_claims": [],
            "open_questions": [],
            "language": "",
            "symbols": [],
            "purpose": "",
            "dependencies": [],
        }

    structured = {
        "title": normalize_text(parsed.get("title")),
        "summary": normalize_text(parsed.get("summary")),
        "topics": normalize_list(parsed.get("topics")),
        "people": normalize_list(parsed.get("people")),
        "organizations": normalize_list(parsed.get("organizations")),
        "dates": normalize_list(parsed.get("dates")),
        "action_items": normalize_list(parsed.get("action_items")),
        "importance": normalize_text(parsed.get("importance")).lower(),
        "sender": normalize_text(parsed.get("sender")),
        "recipients": normalize_list(parsed.get("recipients")),
        "reply_needed": normalize_bool(parsed.get("reply_needed")),
        "thread_focus": normalize_text(parsed.get("thread_focus")),
        "project": normalize_text(parsed.get("project")),
        "key_claims": normalize_list(parsed.get("key_claims")),
        "open_questions": normalize_list(parsed.get("open_questions")),
        "language": normalize_text(parsed.get("language")),
        "symbols": normalize_list(parsed.get("symbols")),
        "purpose": normalize_text(parsed.get("purpose")),
        "dependencies": normalize_list(parsed.get("dependencies")),
    }

    if not structured["summary"]:
        structured["summary"] = normalize_text(raw_text)
    if not structured["title"] and structured["summary"]:
        structured["title"] = structured["summary"].split(". ")[0][:120].strip()
    if structured["importance"] not in {"low", "medium", "high"}:
        structured["importance"] = ""

    # Use the category to bias a few obvious fields when the model omitted them.
    if category == "emails" and not structured["thread_focus"] and structured["title"]:
        structured["thread_focus"] = structured["title"]
    if category == "code" and not structured["project"] and structured["title"]:
        structured["project"] = structured["title"]

    return structured


def build_system_prompt(category):
    label = CATEGORY_LABELS.get(category, "record")
    return f"""You enrich a {label} for a personal memory hub.

Return ONLY valid JSON. No markdown fences. No explanation text.

Prefer compact, retrieval-friendly fields. Keep the summary to 2-3 sentences.
If a field is unknown, use an empty string, empty array, or false.
Use the source metadata when it helps identify titles, projects, people, paths, repositories, senders, recipients, or due dates.
Prefer canonical names and semantic labels over raw wording.

JSON keys:
  title: short canonical title or subject
  summary: concise semantic summary
  topics: array of short topic phrases
  people: array of people names
  organizations: array of organization names
  dates: array of date strings
  action_items: array of concrete follow-ups or commitments
  importance: low, medium, or high

Category-specific keys:
  emails: sender, recipients, reply_needed, thread_focus
  documents and obsidian notes: project, key_claims, open_questions
  code: language, symbols, project, purpose, dependencies
  agent interactions: project, language, symbols, purpose, key_claims, dependencies
"""


def build_user_prompt(category, text, text_limit, source_context=""):
    label = CATEGORY_LABELS.get(category, category)
    prompt = [f"Category: {label}"]
    if source_context:
        prompt.append(f"Source metadata:\n{source_context}")
    prompt.append(f"Source text:\n{normalize_text(text)[:text_limit]}")
    return "\n\n".join(prompt)


class WorkerRuntime:
    def __init__(self):
        self.session: aiohttp.ClientSession | None = None
        self.connector_limit: int | None = None
        self.pause = provider_connection.Pause()
        self.codex = provider_connection.Codex() if provider_connection.CODEX_HOME else None

    async def complete(self, system, user):
        """Send one prompt through the chosen provider."""
        chosen = provider_connection.load_connection()
        if not chosen:
            raise ProviderError("Choose a provider first")
        async with aiohttp.ClientSession() as session:
            return await provider_connection.complete(session, self.codex, chosen, system, user)

    async def test_connection(self):
        """Send one short note through the chosen provider, without saving anything."""
        text = await self.complete(
            build_system_prompt("agent"),
            build_user_prompt("agent", "Chose PostgreSQL over SQLite because several workers write at once.", 1000),
        )
        if extract_json_object(text) is None:
            raise ProviderError("The model replied, but not in the format enrichment needs. Try another model")
        self.pause.succeeded()

    async def reflect(self):
        await asyncio.sleep(REFLECTION_START_DELAY_SECONDS)
        await reflection_worker.worker_loop(self.complete)

    async def ensure_session(self, concurrency: int) -> aiohttp.ClientSession:
        required_limit = max(1, int(concurrency))
        if (
            self.session is None
            or self.session.closed
            or self.connector_limit != required_limit
        ):
            await self.close()
            connector = aiohttp.TCPConnector(limit=required_limit)
            self.session = aiohttp.ClientSession(connector=connector)
            self.connector_limit = required_limit
        return self.session

    async def close(self) -> None:
        session = self.session
        self.session = None
        self.connector_limit = None
        if session is not None and not session.closed:
            await session.close()

    async def shutdown(self) -> None:
        await self.close()
        if self.codex:
            await self.codex.close()


def _pending_document_max_chars(settings) -> int:
    text_limit = int(settings.get("text_limit", 8000))
    email_max = int(settings.get("email_max_chars", ENRICH_EMAIL_MAX_CHARS))
    # Preserve full prompt text_limit (default 8000), embedding excerpt (6000),
    # and existing enrichment prefix stripping (up to ~2000) with headroom.
    return min(500000, max(text_limit, email_max, 6000) + 4096)


def _idle_sleep_seconds(base_interval: int, idle_streak: int) -> int:
    base = max(0, int(base_interval))
    if base == 0 or idle_streak <= 1:
        return base
    if base == 10:
        return IDLE_BACKOFF_SCHEDULE[min(idle_streak - 1, len(IDLE_BACKOFF_SCHEDULE) - 1)]
    multipliers = (1.0, 2.0, 4.5)
    mult = multipliers[min(idle_streak - 1, len(multipliers) - 1)]
    return int(round(base * mult))


def _build_pending_memories_params(category, settings, page_size, before_id=None):
    params = {
        "limit": page_size,
        "needs_enrichment": "true",
        "include_inactive": "false",
        "document_max_chars": _pending_document_max_chars(settings),
    }
    if before_id is not None:
        params["before_id"] = before_id
    if category == "emails":
        params["email_strategy"] = normalize_text(
            settings.get("email_strategy", ENRICH_EMAIL_STRATEGY)
        ).lower()
        params["email_max_chars"] = int(
            settings.get("email_max_chars", ENRICH_EMAIL_MAX_CHARS)
        )
        params["email_require_no_attachments"] = (
            "true"
            if normalize_bool(
                settings.get(
                    "email_require_no_attachments",
                    ENRICH_EMAIL_REQUIRE_NO_ATTACHMENTS,
                )
            )
            else "false"
        )
    return params


def get_pending_memories(settings):
    try:
        pending = []
        categories = parse_category_selection(settings.get("enrich_categories", ENRICH_CATEGORIES))
        batch_target = max(1, int(settings["batch_size"]))
        page_size = max(1, min(250, batch_target))
        for category in categories:
            category_pending = []
            before_id = None
            # Keep paging with keyset cursor until we fill the batch with matching rows or exhaust the category.
            while len(category_pending) < batch_target:
                params = _build_pending_memories_params(category, settings, page_size, before_id)
                url = f"{AGENTMEMORY_URL}/memories/{category}"
                response = memory_session.get(url, params=params, timeout=15)
                if response.status_code != 200:
                    break
                memories = response.json().get("memories", [])
                if not memories:
                    break
                for item in memories:
                    content = item.get("document", item.get("content", ""))
                    metadata = item.get("metadata") or {}
                    if category == "emails" and not email_matches_strategy(content, metadata, settings):
                        continue
                    category_pending.append(
                        {
                            "id": item.get("id"),
                            "category": category,
                            "content": content,
                            "metadata": metadata,
                            "_may_be_truncated": (
                                isinstance(content, str)
                                and len(content) >= params["document_max_chars"]
                            ),
                        }
                    )
                    if len(category_pending) >= batch_target:
                        break
                if len(memories) < page_size:
                    break
                raw_last_id = memories[-1].get("id")
                try:
                    next_before_id = int(raw_last_id)
                except (TypeError, ValueError):
                    break
                if before_id is not None and next_before_id >= before_id:
                    break
                before_id = next_before_id
            pending.extend(category_pending)
        return pending
    except Exception as exc:
        logger.error("Failed to fetch pending memories: %s", exc)
        return []


async def _fetch_pending_memories_for_category(
    session,
    category,
    settings,
    batch_target,
    page_size,
    headers,
    should_skip=None,
    max_pages=None,
):
    category_pending = []
    before_id = None
    pages_fetched = 0
    page_limit = MAX_PENDING_SCAN_PAGES if max_pages is None else max(1, int(max_pages))
    timeout = aiohttp.ClientTimeout(total=15)
    # Keep paging with keyset cursor until we fill the batch with matching rows, exhaust the category,
    # or hit the per-cycle page scan cap.
    while len(category_pending) < batch_target and pages_fetched < page_limit:
        params = _build_pending_memories_params(category, settings, page_size, before_id)
        url = f"{AGENTMEMORY_URL}/memories/{category}"
        async with session.get(url, params=params, headers=headers, timeout=timeout) as response:
            if response.status != 200:
                break
            payload = await response.json()
        pages_fetched += 1
        memories = payload.get("memories", [])
        if not memories:
            break
        for item in memories:
            memory_id = item.get("id")
            if should_skip is not None and should_skip((category, memory_id)):
                continue
            content = item.get("document", item.get("content", ""))
            metadata = item.get("metadata") or {}
            if category == "emails" and not email_matches_strategy(content, metadata, settings):
                continue
            category_pending.append(
                {
                    "id": memory_id,
                    "category": category,
                    "content": content,
                    "metadata": metadata,
                    "_may_be_truncated": (
                        isinstance(content, str)
                        and len(content) >= params["document_max_chars"]
                    ),
                }
            )
            if len(category_pending) >= batch_target:
                break
        if len(memories) < page_size:
            break
        raw_last_id = memories[-1].get("id")
        try:
            next_before_id = int(raw_last_id)
        except (TypeError, ValueError):
            break
        if before_id is not None and next_before_id >= before_id:
            break
        before_id = next_before_id
    return category_pending


async def fetch_pending_memories(session, settings, should_skip=None):
    try:
        categories = parse_category_selection(settings.get("enrich_categories", ENRICH_CATEGORIES))
        if not categories:
            return []
        batch_target = max(1, int(settings["batch_size"]))
        page_size = max(1, min(250, batch_target))
        headers = {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"} if AGENTMEMORY_TOKEN else {}
        per_category = await asyncio.gather(
            *(
                _fetch_pending_memories_for_category(
                    session,
                    category,
                    settings,
                    batch_target,
                    page_size,
                    headers,
                    should_skip=should_skip,
                )
                for category in categories
            )
        )
        pending = []
        for category_pending in per_category:
            pending.extend(category_pending)
        return pending
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error("Failed to fetch pending memories: %s", exc)
        return []


async def enrich_with_connection(session, runtime, item, settings):
    chosen = runtime.pause.connection
    category = item["category"]
    record_key = (category, item["id"])
    if runtime.pause.active():
        return "RATE_LIMIT"
    try:
        text = await provider_connection.complete(
            session,
            runtime.codex,
            chosen,
            build_system_prompt(category),
            build_user_prompt(
                category, item["content"], settings["text_limit"], build_source_context(category, item.get("metadata") or {})
            ),
        )
    except ProviderError as exc:
        runtime.pause.failed(exc, record_key)
        if exc.record:
            logger.warning(
                "Enrichment through %s rejected %s/%s: %s",
                provider_connection.describe(chosen),
                category,
                item["id"],
                exc,
            )
            return "RECORD_ERROR"
        logger.warning("Enrichment through %s failed: %s", provider_connection.describe(chosen), exc)
        return "RATE_LIMIT"
    runtime.pause.succeeded()
    return normalize_enrichment(text, category)


async def _fetch_full_document(session, category, memory_id):
    headers = {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"} if AGENTMEMORY_TOKEN else {}
    timeout = aiohttp.ClientTimeout(total=30)
    url = f"{AGENTMEMORY_URL}/memories/{category}/{memory_id}"
    async with session.get(url, headers=headers, timeout=timeout) as response:
        if response.status != 200:
            return None
        payload = await response.json()
    memory = payload.get("memory") if isinstance(payload, dict) else None
    if not isinstance(memory, dict):
        return None
    return memory.get("document", memory.get("content"))


async def update_memory(
    session,
    memory_id,
    category,
    original_content,
    enrichment,
    source_metadata,
    *,
    may_be_truncated: bool = False,
):
    try:
        if may_be_truncated:
            full_content = await _fetch_full_document(session, category, memory_id)
            if not isinstance(full_content, str):
                logger.error("Could not fetch full document for truncated memory %s in %s", memory_id, category)
                return False
            original_content = full_content
        headers = {"Authorization": f"Bearer {AGENTMEMORY_TOKEN}"}
        source_context = build_source_context(category, source_metadata)
        new_content = build_enriched_content(category, original_content, enrichment, source_context)
        payload = {
            "id": str(memory_id),
            "category": category,
            "content": new_content,
            "metadata": flatten_metadata(category, enrichment),
            "embedding_text": build_embedding_text(category, original_content, enrichment, source_context),
        }

        timeout = aiohttp.ClientTimeout(total=300)
        async with session.post(f"{AGENTMEMORY_URL}/update", headers=headers, json=payload, timeout=timeout) as response:
            if response.status not in (200, 201):
                body = await response.text()
                logger.error(
                    "AgentMemory update failed for %s (status %s): %s",
                    memory_id,
                    response.status,
                    body[:500],
                )
                return False
            return True
    except Exception as exc:
        logger.error("Failed to update memory %s: %r", memory_id, exc)
        return False


async def process_item(session, semaphore, item, settings, runtime):
    async with semaphore:
        memory_id = item["id"]
        category = item["category"]

        enrichment = await enrich_with_connection(session, runtime, item, settings)
        if enrichment == "RATE_LIMIT":
            return "RATE_LIMIT"
        if enrichment == "RECORD_ERROR":
            return "RECORD_ERROR"
        if not enrichment:
            return "SKIPPED"

        success = await update_memory(
            session,
            memory_id,
            category,
            item["content"],
            enrichment,
            item.get("metadata") or {},
            may_be_truncated=bool(item.get("_may_be_truncated")),
        )
        if success:
            logger.info("Successfully enriched memory %s in %s", memory_id, category)
            return "SUCCESS"
        logger.error("Failed to save enrichment for %s", memory_id)
        return "FAILED"


async def _cancel_all(tasks):
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def enrich_batch(runtime: WorkerRuntime | None = None):
    owns_runtime = runtime is None
    if runtime is None:
        runtime = WorkerRuntime()

    try:
        settings = load_settings()
        chosen = provider_connection.load_connection()
        runtime.pause.use(chosen)
        if not chosen:
            save_cycle_status(settings, chosen, "waiting", items_processed=0, last_error="No enrichment provider is chosen.")
            return False
        if runtime.pause.active():
            save_cycle_status(
                settings,
                chosen,
                "deferred",
                items_processed=0,
                last_error=runtime.pause.error,
                paused_until=iso_from_epoch(runtime.pause.until),
            )
            return False
        concurrency = provider_connection.MAX_CONCURRENCY[chosen["type"]]
        session = await runtime.ensure_session(concurrency)
        # Pass runtime.pause.gave_up_on so cursor pagination advances past in-memory skipped rows
        # without mutating needs_enrichment in Postgres (see Pause.failed tradeoff note).
        pending = [
            item
            for item in await fetch_pending_memories(session, settings, should_skip=runtime.pause.gave_up_on)
            if not runtime.pause.gave_up_on((item["category"], item["id"]))
        ]

        if not pending:
            save_cycle_status(settings, chosen, "idle", last_success_at=utc_now(), items_processed=0, items_remaining=0)
            logger.info("No memories pending enrichment. Sleeping...")
            return False

        started_at = utc_now()
        semaphore = asyncio.Semaphore(concurrency)
        save_cycle_status(
            settings,
            chosen,
            "running",
            started_at,
            last_cycle_finished_at=None,
            items_total=len(pending),
            items_remaining=len(pending),
        )

        enriched_count = 0
        skipped_count = 0

        def progress():
            return {
                "items_processed": enriched_count,
                "items_remaining": max(0, len(pending) - enriched_count - skipped_count),
            }

        tasks = [
            asyncio.create_task(process_item(session, semaphore, item, settings, runtime))
            for item in pending
        ]

        try:
            for completed in asyncio.as_completed(tasks):
                result = await completed
                if result == "SUCCESS":
                    enriched_count += 1
                elif result in ("SKIPPED", "RECORD_ERROR"):
                    skipped_count += 1
                elif result == "RATE_LIMIT":
                    logger.warning("Provider unavailable. Ending batch early.")
                    await _cancel_all(tasks)
                    save_cycle_status(settings, chosen, "deferred", started_at, last_error=runtime.pause.error, **progress())
                    return False
        except asyncio.CancelledError:
            await _cancel_all(tasks)
            raise
        except Exception as exc:
            logger.error("Batch error: %s", exc)
            await _cancel_all(tasks)
            save_cycle_status(settings, chosen, "error", started_at, last_error=str(exc), **progress())
            return True

        save_cycle_status(settings, chosen, "idle", started_at, last_success_at=utc_now(), **progress())
        return True
    finally:
        if owns_runtime:
            await runtime.close()


async def run_worker(max_cycles: int | None = None):
    runtime = WorkerRuntime()
    loop = asyncio.get_running_loop()
    current_task = asyncio.current_task()
    registered_signals = []

    def _request_shutdown():
        if current_task is not None and not current_task.done():
            current_task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _request_shutdown)
            registered_signals.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    background = []
    if runtime.codex:
        background.append(asyncio.create_task(provider_connection.Control(runtime.codex, runtime.test_connection).run()))
    if max_cycles is None:
        background.append(asyncio.create_task(runtime.reflect()))

    cycles = 0
    idle_streak = 0
    try:
        while max_cycles is None or cycles < max_cycles:
            cycles += 1
            try:
                processed = await enrich_batch(runtime)
                if processed:
                    idle_streak = 0
                else:
                    idle_streak += 1
                    if max_cycles is None or cycles < max_cycles:
                        await asyncio.sleep(_idle_sleep_seconds(load_settings()["sleep_interval"], idle_streak))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                idle_streak += 1
                logger.error("Cycle error: %s", exc)
                save_cycle_status(load_settings(), provider_connection.load_connection(), "error", last_error=str(exc))
                if max_cycles is None or cycles < max_cycles:
                    await asyncio.sleep(_idle_sleep_seconds(load_settings()["sleep_interval"], idle_streak))
    except asyncio.CancelledError:
        logger.info("Worker shutdown requested. Closing resources cleanly.")
    finally:
        for sig in registered_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        await _cancel_all(background)
        await runtime.shutdown()


def main():
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
