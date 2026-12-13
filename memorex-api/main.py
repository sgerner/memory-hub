import os
import time
import json
import logging
import traceback
import re
import math
import threading
import hashlib
import hmac
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeoutError
from fastapi import FastAPI, Header, HTTPException, Depends
from pydantic import BaseModel, field_validator, model_validator
import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
from contextlib import contextmanager
import requests
try:
    import redis
except ImportError:
    redis = None

# Configuration
POSTGRES_DB = os.getenv("POSTGRES_DB", "agentmemory")
POSTGRES_USER = os.getenv("POSTGRES_USER", "admin")
POSTGRES_PASSWORD = os.environ["POSTGRES_PASSWORD"]
POSTGRES_HOST = os.getenv("POSTGRES_HOST", "memory-db")
POSTGRES_PORT = os.getenv("POSTGRES_PORT", "5432")

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://ollama:11434")
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "qwen3-embedding:4b")
VERCEL_API_KEY = os.getenv("VERCEL_API_KEY", "")
EMBEDDING_DIMS = int(os.getenv("EMBEDDING_DIMS", "2560"))
HNSW_EF_SEARCH = int(os.getenv("VECTOR_INDEX_EF_SEARCH", "100"))
SEARCH_VECTOR_WEIGHT = float(os.getenv("SEARCH_VECTOR_WEIGHT", "0.72"))
SEARCH_TEXT_WEIGHT = float(os.getenv("SEARCH_TEXT_WEIGHT", "0.28"))
SEARCH_LEXICAL_MULTIPLIER = int(os.getenv("SEARCH_LEXICAL_MULTIPLIER", "4"))
SEARCH_LEXICAL_TIMEOUT_MS = int(os.getenv("SEARCH_LEXICAL_TIMEOUT_MS", "400"))
SEARCH_LEXICAL_MAX_CHARS = int(os.getenv("SEARCH_LEXICAL_MAX_CHARS", "50000"))
EMBED_CACHE_TTL_SECONDS = int(os.getenv("EMBED_CACHE_TTL_SECONDS", "3600"))
EMBED_CACHE_MAX_ITEMS = int(os.getenv("EMBED_CACHE_MAX_ITEMS", "512"))
SEARCH_TOTAL_BUDGET_MS = int(os.getenv("SEARCH_TOTAL_BUDGET_MS", "1100"))
SEARCH_RESULT_CACHE_TTL_SECONDS = int(os.getenv("SEARCH_RESULT_CACHE_TTL_SECONDS", "30"))
SEARCH_RESULT_CACHE_MAX_ITEMS = int(os.getenv("SEARCH_RESULT_CACHE_MAX_ITEMS", "256"))
EPHEMERAL_RECALL_DAYS = max(0, int(os.getenv("EPHEMERAL_RECALL_DAYS", "7")))
SEARCH_DOCUMENT_MAX_CHARS = int(os.getenv("SEARCH_DOCUMENT_MAX_CHARS", "12000"))
REDIS_URL = os.getenv("REDIS_URL", "").strip()
RERANKER_ENABLED = os.getenv("RERANKER_ENABLED", "true").lower() in {"1", "true", "yes"}
LEXICAL_INDEX_CATEGORIES = {
    item.strip()
    for item in os.getenv("LEXICAL_INDEX_CATEGORIES", "agent,emails,obsidian,documents,code").split(",")
    if item.strip()
}
LEXICAL_STOP_WORDS = {
    "about",
    "after",
    "and",
    "are",
    "but",
    "can",
    "did",
    "for",
    "from",
    "how",
    "into",
    "not",
    "our",
    "the",
    "then",
    "this",
    "was",
    "what",
    "when",
    "where",
    "with",
}
AUTH_TOKEN = os.environ["AGENTMEMORY_TOKEN"].strip()
ALLOWED_CATEGORIES = {
    item.strip()
    for item in os.getenv("MEMORY_CATEGORIES", "agent,emails,obsidian,documents,code").split(",")
    if item.strip()
}
SAFE_CATEGORY = re.compile(r"^[a-z][a-z0-9_]{0,62}$", re.ASCII)
SAFE_METADATA_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,62}$", re.ASCII)
SAFE_METADATA_KEY = SAFE_METADATA_KEY_PATTERN
MAX_METADATA_KEYS_PER_REQUEST = int(os.getenv("MAX_METADATA_KEYS_PER_REQUEST", "32"))
MAX_TABLE_COLUMNS = int(os.getenv("MAX_TABLE_COLUMNS", "256"))
MAX_CUSTOM_COLUMNS_PER_TABLE = int(os.getenv("MAX_CUSTOM_COLUMNS_PER_TABLE", "240"))
INTERNAL_METADATA_KEYS = [
    "embedding_source_text",
    "embedding_status",
    "embedding_queued_at",
    "embedding_started_at",
    "embedding_finished_at",
    "embedding_available_at",
    "embedding_attempts",
    "embedding_error",
]
RESERVED_METADATA_COLUMNS = frozenset(
    {"id", "document", "embedding", "created_at", "updated_at", *INTERNAL_METADATA_KEYS}
)
SYSTEM_TABLE_COLUMNS = RESERVED_METADATA_COLUMNS
LIFECYCLE_METADATA_COLUMNS = frozenset(
    {
        "lifecycle_status",
        "memory_kind",
        "importance",
        "confidence",
        "retention",
        "recorded_at",
        "last_recalled_at",
        "created_by",
        "modified_by",
        "supersedes_id",
        "supersedes_category",
        "superseded_by_category",
        "superseded_by_id",
        "archive_reason",
        "forget_reason",
        "restore_reason",
        "archived_at",
        "forgotten_at",
        "restored_at",
        "modified_at",
        "related_to",
    }
)
POSTGRES_RESERVED_KEYWORDS = frozenset(
    {
        "all",
        "analyse",
        "analyze",
        "and",
        "any",
        "array",
        "as",
        "asc",
        "asymmetric",
        "authorization",
        "binary",
        "both",
        "case",
        "cast",
        "check",
        "collate",
        "collation",
        "column",
        "concurrently",
        "constraint",
        "create",
        "cross",
        "current_catalog",
        "current_date",
        "current_role",
        "current_schema",
        "current_time",
        "current_timestamp",
        "current_user",
        "default",
        "deferrable",
        "desc",
        "distinct",
        "do",
        "else",
        "end",
        "except",
        "false",
        "fetch",
        "for",
        "foreign",
        "freeze",
        "from",
        "full",
        "grant",
        "group",
        "having",
        "ilike",
        "in",
        "initially",
        "inner",
        "intersect",
        "into",
        "is",
        "isnull",
        "join",
        "lateral",
        "leading",
        "left",
        "like",
        "limit",
        "localtime",
        "localtimestamp",
        "natural",
        "not",
        "notnull",
        "null",
        "offset",
        "on",
        "only",
        "or",
        "order",
        "outer",
        "overlaps",
        "placing",
        "primary",
        "references",
        "returning",
        "right",
        "select",
        "session_user",
        "similar",
        "some",
        "symmetric",
        "system_user",
        "table",
        "tablesample",
        "then",
        "to",
        "trailing",
        "true",
        "union",
        "unique",
        "user",
        "using",
        "variadic",
        "verbose",
        "when",
        "where",
        "window",
        "with",
    }
)
ALLOWED_FILTER_OPERATORS = ("=", "!=", ">", ">=", "<", "<=", "in", "contains")
DISALLOWED_FILTER_KEYS = {"id", "document", "embedding", *INTERNAL_METADATA_KEYS}

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = FastAPI(title="Memorex Core API")

EMBED_CHUNK_SIZE = int(os.getenv("EMBED_CHUNK_SIZE", "1500"))
EMBED_CHUNK_OVERLAP = int(os.getenv("EMBED_CHUNK_OVERLAP", "150"))
EMBED_RETRY_MIN_CHUNK = int(os.getenv("EMBED_RETRY_MIN_CHUNK", "256"))
OLLAMA_EMBED_TIMEOUT = int(os.getenv("OLLAMA_EMBED_TIMEOUT", "120"))
embedding_cache_lock = threading.Lock()
embedding_cache: dict[str, tuple[float, List[float]]] = {}
search_cache_lock = threading.Lock()
search_cache: dict[str, tuple[float, Dict[str, Any]]] = {}
schema_cache_lock = threading.Lock()
schema_cache: dict[str, tuple[set[str], bool]] = {}
search_generation = 0
redis_client = redis.Redis.from_url(REDIS_URL, decode_responses=True) if redis and REDIS_URL else None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

try:
    if not RERANKER_ENABLED:
        raise RuntimeError("Cross-encoder disabled")
    from sentence_transformers import CrossEncoder
    reranker_model = CrossEncoder('cross-encoder/ms-marco-MiniLM-L-6-v2', max_length=512)
except Exception as e:
    logger.warning(f"Failed to load cross-encoder: {e}")
    reranker_model = None

def rerank_candidates(
    query_text: str,
    candidates: list[Dict[str, Any]],
    limit: int,
    explain: bool = False,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> list[Dict[str, Any]]:
    reranker_applied = False
    if reranker_model and candidates:
        pairs = [(query_text, str(cand.get("document", ""))) for cand in candidates]
        try:
            scores = [float(score) for score in reranker_model.predict(pairs)]
            for cand, score in zip(candidates, scores):
                cand["cross_encoder_score"] = score
                if explain:
                    cand_explanation = cand.setdefault("explanation", {})
                    cand_explanation["cross_encoder_score"] = score
                    cand_explanation["ranked_by"] = "cross_encoder"
            candidates.sort(key=lambda item: item.get("cross_encoder_score", -9999), reverse=True)
            reranker_applied = True
        except Exception as e:
            logger.error(f"Error during reranking: {e}")

    if diagnostics is not None:
        diagnostics["reranker_applied"] = reranker_applied

    sliced = candidates[:limit]
    if explain and not reranker_applied:
        for cand in sliced:
            if isinstance(cand.get("explanation"), dict):
                cand["explanation"]["cross_encoder_score"] = None
                cand["explanation"]["ranked_by"] = "hybrid"
    return sliced


def ensure_vector_indexes():
    try:
        with get_db_connection() as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
                cur.execute("CREATE EXTENSION IF NOT EXISTS pg_prewarm")
                for category in sorted(ALLOWED_CATEGORIES):
                    table_name = table_for(category)
                    cur.execute("SELECT to_regclass(%s)", (f"public.{table_name}",))
                    if not cur.fetchone()["to_regclass"]:
                        continue

                    existing_cols = existing_columns(cur, table_name)

                    if category == "emails" and {"account", "folder", "uid"}.issubset(existing_cols):
                        email_index_name = f"{table_name}_account_folder_uid_idx"
                        cur.execute("SELECT to_regclass(%s)", (f"public.{email_index_name}",))
                        if not cur.fetchone()["to_regclass"]:
                            logger.info("Creating email lookup index %s on %s", email_index_name, table_name)
                            cur.execute(f"CREATE INDEX CONCURRENTLY {email_index_name} ON {table_name} (account, folder, uid)")
                            logger.info("Email lookup index ready: %s", email_index_name)

                    if category == "emails" and {"account", "message_id"}.issubset(existing_cols):
                        email_msg_index_name = f"{table_name}_account_message_id_idx"
                        cur.execute("SELECT to_regclass(%s)", (f"public.{email_msg_index_name}",))
                        if not cur.fetchone()["to_regclass"]:
                            logger.info("Creating email message_id lookup index %s on %s", email_msg_index_name, table_name)
                            cur.execute(f"CREATE INDEX CONCURRENTLY {email_msg_index_name} ON {table_name} (account, message_id)")
                            logger.info("Email message_id lookup index ready: %s", email_msg_index_name)

                    operational_indexes: list[tuple[str, str]] = []
                    if "embedding_status" in existing_cols:
                        operational_indexes.append(
                            (
                                f"{table_name}_embedding_status_available_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (lower(embedding_status), embedding_available_at, id)",
                            )
                        )
                    if "embedding" in existing_cols:
                        operational_indexes.append(
                            (
                                f"{table_name}_embedding_missing_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (id) WHERE embedding IS NULL",
                            )
                        )
                    if "needs_enrichment" in existing_cols:
                        operational_indexes.append(
                            (
                                f"{table_name}_needs_enrichment_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (LOWER(needs_enrichment), id DESC)",
                            )
                        )
                    if "lifecycle_status" in existing_cols:
                        operational_indexes.append(
                            (
                                f"{table_name}_lifecycle_status_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (lifecycle_status, id DESC)",
                            )
                        )

                    for index_name, create_sql in operational_indexes:
                        cur.execute("SELECT to_regclass(%s)", (f"public.{index_name}",))
                        if not cur.fetchone()["to_regclass"]:
                            logger.info("Creating operational index %s on %s", index_name, table_name)
                            cur.execute(create_sql.format(name=index_name))
                            logger.info("Operational index ready: %s", index_name)

                    index_name = f"{table_name}_embedding_halfvec_hnsw_idx"
                    cur.execute("SELECT to_regclass(%s)", (f"public.{index_name}",))
                    if not cur.fetchone()["to_regclass"]:
                        logger.info("Creating vector index %s on %s", index_name, table_name)
                        cur.execute(
                            f"CREATE INDEX CONCURRENTLY {index_name} ON {table_name} USING hnsw ((embedding::halfvec({EMBEDDING_DIMS})) halfvec_cosine_ops) WITH (m=32, ef_construction=128)"
                        )
                        logger.info("Vector index ready: %s", index_name)

                    # Prewarm the vector index
                    try:
                        cur.execute("SELECT pg_prewarm(%s)", (index_name,))
                        logger.info("Prewarmed vector index: %s", index_name)
                    except Exception as pwe:
                        logger.warning("Failed to prewarm index %s: %s", index_name, pwe)

                    if category not in LEXICAL_INDEX_CATEGORIES:
                        continue
                    lexical_index_name = f"{table_name}_document_50k_simple_tsv_idx"
                    cur.execute(
                        """
                        SELECT i.indisvalid AND i.indisready AS ready
                        FROM pg_index i
                        JOIN pg_class c ON c.oid = i.indexrelid
                        WHERE c.relname = %s
                        """,
                        (lexical_index_name,),
                    )
                    lexical_status = cur.fetchone()
                    if lexical_status and not lexical_status["ready"]:
                        logger.info("Dropping invalid lexical index %s on %s", lexical_index_name, table_name)
                        cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {lexical_index_name}")
                        lexical_status = None
                    if not lexical_status:
                        logger.info("Creating lexical index %s on %s", lexical_index_name, table_name)
                        cur.execute(
                            f"CREATE INDEX CONCURRENTLY {lexical_index_name} ON {table_name} USING gin (to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS})))"
                        )
                        logger.info("Lexical index ready: %s", lexical_index_name)
    except Exception as exc:
        logger.error("Vector index bootstrap failed: %s", exc)


db_pool = None
search_executor_lock = threading.Lock()
search_executor: Optional[ThreadPoolExecutor] = None


def _search_executor_workers() -> int:
    return max(len(ALLOWED_CATEGORIES), max(2, os.cpu_count() or 4))


def get_search_executor() -> ThreadPoolExecutor:
    global search_executor
    if search_executor is None:
        with search_executor_lock:
            if search_executor is None:
                search_executor = ThreadPoolExecutor(
                    max_workers=_search_executor_workers(),
                    thread_name_prefix="memorex-search",
                )
    return search_executor


@app.on_event("startup")
async def bootstrap_background_tasks():
    global db_pool
    db_pool = ThreadedConnectionPool(
        1, 50,
        dbname=POSTGRES_DB,
        user=POSTGRES_USER,
        password=POSTGRES_PASSWORD,
        host=POSTGRES_HOST,
        port=POSTGRES_PORT,
        cursor_factory=RealDictCursor
    )
    get_search_executor()
    threading.Thread(target=ensure_vector_indexes, daemon=True).start()

@app.on_event("shutdown")
async def shutdown_db_pool():
    global search_executor
    if db_pool:
        db_pool.closeall()
    with search_executor_lock:
        if search_executor is not None:
            search_executor.shutdown(wait=False, cancel_futures=True)
            search_executor = None

@contextmanager
def get_db_connection():
    conn = db_pool.getconn()
    conn.autocommit = False
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db_pool.putconn(conn)

def split_embedding_text(text: str, chunk_size: int = EMBED_CHUNK_SIZE, overlap: int = EMBED_CHUNK_OVERLAP) -> List[str]:
    cleaned = str(text).replace('\x00', '').strip()
    if not cleaned:
        return []
    if len(cleaned) <= chunk_size:
        return [cleaned]

    chunks: List[str] = []
    start = 0
    text_length = len(cleaned)
    while start < text_length:
        end = min(text_length, start + chunk_size)
        if end < text_length:
            break_point = -1
            for separator in ("\n\n", "\n", " "):
                candidate = cleaned.rfind(separator, start, end)
                if candidate > break_point:
                    break_point = candidate
            if break_point > start + chunk_size // 2:
                end = break_point

        chunk = cleaned[start:end].strip()
        if chunk:
            chunks.append(chunk)

        if end >= text_length:
            break
        start = max(0, end - overlap)
        if start >= text_length:
            break

    return chunks or [cleaned[:chunk_size]]


def average_embeddings(vectors: List[List[float]]) -> List[float]:
    usable = [vector for vector in vectors if vector]
    if not usable:
        return []
    if len(usable) == 1:
        return usable[0]

    width = len(usable[0])
    totals = [0.0] * width
    count = 0
    for vector in usable:
        if len(vector) != width:
            continue
        for index, value in enumerate(vector):
            totals[index] += float(value)
        count += 1

    if count == 0:
        return []

    averaged = [value / count for value in totals]
    norm = math.sqrt(sum(value * value for value in averaged))
    if norm > 0:
        averaged = [value / norm for value in averaged]
    return averaged


def request_embedding_chunk(text: str, chunk_size: int = EMBED_CHUNK_SIZE) -> List[float]:
    if VERCEL_API_KEY:
        try:
            vercel_resp = requests.post(
                "https://ai-gateway.vercel.sh/v1/embeddings",
                headers={"Authorization": f"Bearer {VERCEL_API_KEY}", "Content-Type": "application/json"},
                json={"input": text, "model": "alibaba/qwen3-embedding-4b"},
                timeout=OLLAMA_EMBED_TIMEOUT
            )
            if vercel_resp.status_code == 200:
                data = vercel_resp.json()
                if "data" in data and len(data["data"]) > 0:
                    return data["data"][0]["embedding"]
            else:
                logger.warning("Vercel Gateway failed (HTTP %s): %s. Falling back to local Ollama.", vercel_resp.status_code, vercel_resp.text)
        except Exception as e:
            logger.warning("Vercel Gateway error: %s. Falling back to local Ollama.", e)

    try:
        response = requests.post(
            f"{OLLAMA_HOST}/api/embeddings",
            json={"model": DEFAULT_MODEL, "prompt": text, "keep_alive": -1},
            timeout=OLLAMA_EMBED_TIMEOUT,
        )
        if response.status_code == 200:
            return response.json().get("embedding", [])

        body = response.text
        if "context length" in body.lower() and chunk_size > EMBED_RETRY_MIN_CHUNK:
            smaller_chunk = max(EMBED_RETRY_MIN_CHUNK, chunk_size // 2)
            sub_vectors = [request_embedding_chunk(chunk, smaller_chunk) for chunk in split_embedding_text(text, smaller_chunk, max(EMBED_CHUNK_OVERLAP // 2, 50))]
            return average_embeddings(sub_vectors)

        logger.error("Ollama error %s: %s", response.status_code, body)
        return []
    except Exception as exc:
        logger.error("Ollama embedding error: %s", exc)
        return []


def get_embedding(text: str) -> List[float]:
    chunks = split_embedding_text(text)
    if not chunks:
        return []
    vectors = [request_embedding_chunk(chunk) for chunk in chunks]
    return average_embeddings(vectors)

def get_cached_embedding(text: str) -> List[float]:
    key = str(text).replace("\x00", "").strip().lower()
    now = time.time()
    with embedding_cache_lock:
        cached = embedding_cache.get(key)
        if cached and now - cached[0] <= EMBED_CACHE_TTL_SECONDS:
            return cached[1]

    embedding = get_embedding(text)
    if not embedding:
        return []

    with embedding_cache_lock:
        if len(embedding_cache) >= EMBED_CACHE_MAX_ITEMS:
            oldest_key = min(embedding_cache, key=lambda item: embedding_cache[item][0])
            embedding_cache.pop(oldest_key, None)
        embedding_cache[key] = (now, embedding)
    return embedding

def verify_token(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid token")
    token = authorization.removeprefix("Bearer ")
    if not token or not hmac.compare_digest(token.encode("utf-8"), AUTH_TOKEN.encode("utf-8")):
        raise HTTPException(status_code=403, detail="Unauthorized")
    return token

def _validate_metadata_key(key: str) -> str:
    if not isinstance(key, str) or not SAFE_METADATA_KEY.fullmatch(key):
        raise ValueError(
            f"Invalid metadata key {key!r}: must match ^[a-z][a-z0-9_]{{0,62}}$"
        )
    if key in RESERVED_METADATA_COLUMNS:
        raise ValueError(f"Metadata key {key!r} is reserved")
    if key in POSTGRES_RESERVED_KEYWORDS:
        raise ValueError(f"Metadata key {key!r} is a reserved SQL keyword")
    return key


def _validate_metadata_dict(metadata: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if metadata is None:
        return None
    if len(metadata) > MAX_METADATA_KEYS_PER_REQUEST:
        raise ValueError(
            f"Too many metadata keys: {len(metadata)} exceeds maximum of {MAX_METADATA_KEYS_PER_REQUEST}"
        )
    for key in metadata.keys():
        _validate_metadata_key(key)
    return metadata


class MemoryCreate(BaseModel):
    content: str
    category: str
    metadata: Optional[Dict[str, Any]] = None
    embedding_text: Optional[str] = None
    related_to: Optional[List[str]] = None

    @field_validator("metadata")
    @classmethod
    def validate_metadata(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return _validate_metadata_dict(value)

def validate_filter_key(key: str) -> str:
    if not isinstance(key, str):
        raise ValueError("Metadata filter key must be a string")
    cleaned = key.lower()
    if not cleaned or not SAFE_METADATA_KEY_PATTERN.fullmatch(cleaned):
        raise ValueError(f"Invalid metadata filter key: {key!r}")
    if cleaned in DISALLOWED_FILTER_KEYS:
        raise ValueError(f"Disallowed metadata filter key: {cleaned}")
    if cleaned in POSTGRES_RESERVED_KEYWORDS:
        raise ValueError(f"Metadata filter key {cleaned!r} is a reserved SQL keyword")
    return cleaned

def validate_filter_operator(op: str) -> str:
    if not isinstance(op, str):
        raise ValueError("Filter operator must be a string")
    normalized = op.strip().lower()
    if normalized not in ALLOWED_FILTER_OPERATORS:
        raise ValueError(
            f"Unsupported filter operator: {op!r}. Allowed operators: {', '.join(ALLOWED_FILTER_OPERATORS)}"
        )
    return normalized

def normalize_in_values(value: Any) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        items: list[str] = []
        for item in value:
            if item is None or not isinstance(item, (str, int, float, bool)):
                raise ValueError("Filter operator 'in' values must be non-null scalars")
            text = item.strip() if isinstance(item, str) else str(item)
            if text:
                items.append(text)
        if not items:
            raise ValueError("Filter operator 'in' requires at least one non-empty value")
        return items
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
        if not items:
            raise ValueError("Filter operator 'in' requires at least one non-empty value")
        return items
    raise ValueError("Filter operator 'in' requires a non-empty list of scalars or comma-separated string")

def validate_search_metadata(metadata: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if metadata is None:
        return None
    normalized: Dict[str, Any] = {}
    for key, value in metadata.items():
        safe_key = validate_filter_key(key)
        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise ValueError(f"Metadata filter value must be scalar: {key}")
        normalized[safe_key] = value
    return normalized

class FilterCriteria(BaseModel):
    key: str
    op: str
    value: Any

    @field_validator("key")
    @classmethod
    def key_is_valid(cls, value: str) -> str:
        return validate_filter_key(value)

    @field_validator("op")
    @classmethod
    def op_is_valid(cls, value: str) -> str:
        return validate_filter_operator(value)

    @model_validator(mode="after")
    def value_is_valid(self) -> "FilterCriteria":
        if self.op == "in":
            self.value = normalize_in_values(self.value)
        elif self.op in ("=", "!="):
            if self.value is not None and not isinstance(self.value, (str, int, float, bool)):
                raise ValueError(f"Filter operator '{self.op}' requires a scalar or null value")
        else:
            if self.value is None or not isinstance(self.value, (str, int, float, bool)):
                raise ValueError(f"Filter operator '{self.op}' requires a non-null scalar value")
        return self

class SearchQuery(BaseModel):
    query: str
    category: str
    limit: Optional[int] = 10
    metadata: Optional[Dict[str, Any]] = None
    ef_search: Optional[int] = None
    filters: Optional[List[FilterCriteria]] = None
    recency_decay: Optional[float] = None
    include_inactive: bool = True
    project: Optional[str] = None
    explain: bool = False

    @field_validator("metadata")
    @classmethod
    def metadata_is_valid(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return validate_search_metadata(value)

class MultiSearchQuery(BaseModel):
    query: str
    categories: Optional[List[str]] = None
    limit: Optional[int] = 10
    metadata: Optional[Dict[str, Any]] = None
    ef_search: Optional[int] = None
    filters: Optional[List[FilterCriteria]] = None
    recency_decay: Optional[float] = None
    include_inactive: bool = True
    project: Optional[str] = None
    explain: bool = False

    @field_validator("metadata")
    @classmethod
    def metadata_is_valid(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return validate_search_metadata(value)

class MemoryUpdate(BaseModel):
    id: str
    category: str
    content: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    embedding_text: Optional[str] = None
    related_to: Optional[List[str]] = None

    @field_validator("metadata")
    @classmethod
    def validate_metadata(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return _validate_metadata_dict(value)

class MemorySupersede(BaseModel):
    previous_category: str
    previous_id: str
    content: str
    category: str
    metadata: Optional[Dict[str, Any]] = None
    previous_metadata: Optional[Dict[str, Any]] = None
    embedding_text: Optional[str] = None
    related_to: Optional[List[str]] = None

    @field_validator("metadata", "previous_metadata")
    @classmethod
    def validate_metadata(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return _validate_metadata_dict(value)

class MemoryDelete(BaseModel):
    id: str
    category: str

class EmailDelete(BaseModel):
    account: str
    uidvalidity: Optional[str] = None
    folder: Optional[str] = None
    uid: Optional[str] = None
    message_id: Optional[str] = None
    subject: Optional[str] = None
    sender: Optional[str] = None
    receiver: Optional[str] = None
    date: Optional[str] = None
    reason: Optional[str] = None

def table_for(category: str) -> str:
    if not SAFE_CATEGORY.fullmatch(category) or category not in ALLOWED_CATEGORIES:
        raise HTTPException(status_code=422, detail=f"Category is not enabled: {category}")
    return f"memory_{category}"


def parse_memory_id(memory_id: Any) -> int:
    if isinstance(memory_id, bool):
        raise HTTPException(status_code=404, detail="Memory not found")
    try:
        parsed = int(str(memory_id).strip())
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="Memory not found")
    if parsed < -2147483648 or parsed > 2147483647:
        raise HTTPException(status_code=404, detail="Memory not found")
    return parsed

def existing_columns(cur, table_name: str) -> set[str]:
    with schema_cache_lock:
        cached = schema_cache.get(table_name)
    if cached:
        return cached[0]
    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table_name,))
    columns = {row["column_name"] for row in cur.fetchall()}
    with schema_cache_lock:
        schema_cache[table_name] = (columns, False)
    return columns


def existing_tables_columns(cur, table_names: List[str]) -> dict[str, set[str]]:
    resolved: dict[str, set[str]] = {}
    uncached: list[str] = []
    seen: set[str] = set()
    with schema_cache_lock:
        for table_name in table_names:
            if table_name in seen:
                continue
            seen.add(table_name)
            cached = schema_cache.get(table_name)
            if cached is not None:
                resolved[table_name] = cached[0]
            else:
                uncached.append(table_name)

    if not uncached:
        return resolved

    cur.execute(
        """
        SELECT c.relname AS table_name, a.attname AS column_name
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_attribute a
          ON a.attrelid = c.oid
         AND a.attnum > 0
         AND NOT a.attisdropped
        WHERE n.nspname = 'public'
          AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
          AND c.relname = ANY(%s)
        """,
        (uncached,),
    )
    fetched: dict[str, set[str]] = {}
    for row in cur.fetchall():
        tname = row["table_name"]
        cols = fetched.setdefault(tname, set())
        col_name = row.get("column_name")
        if col_name:
            cols.add(col_name)

    if fetched:
        with schema_cache_lock:
            for tname, cols in fetched.items():
                existing = schema_cache.get(tname)
                has_lexical_idx = existing[1] if existing else False
                schema_cache[tname] = (cols, has_lexical_idx)
        resolved.update(fetched)

    return resolved


def build_queue_status_query(
    category_tables: List[tuple[str, str]],
    tables_columns: dict[str, set[str]],
) -> tuple[Optional[str], list[str]]:
    branches: list[str] = []
    params: list[str] = []
    for category, table_name in category_tables:
        if table_name not in tables_columns:
            continue
        existing_cols = tables_columns[table_name]

        if "embedding" in existing_cols:
            embedding_conditions = ["embedding IS NULL"]
            if "embedding_status" in existing_cols:
                embedding_conditions[0] = "(embedding IS NULL AND COALESCE(LOWER(embedding_status), 'pending') != 'failed')"
                embedding_conditions.append(
                    "(LOWER(embedding_status) IN ('pending', 'retry', 'processing') OR embedding_status IS NULL)"
                )
            embedding_expr = f"(SELECT COUNT(*) FROM {table_name} WHERE {' OR '.join(embedding_conditions)})"
        else:
            embedding_expr = "0"

        if "needs_enrichment" in existing_cols:
            enrichment_expr = (
                f"(SELECT COUNT(*) FROM {table_name} "
                f"WHERE LOWER(needs_enrichment) IN ('true', '1', 'yes'))"
            )
        else:
            enrichment_expr = "0"

        branches.append(
            f"SELECT %s AS category, {embedding_expr} AS embedding_pending, {enrichment_expr} AS enrichment_pending"
        )
        params.append(category)

    if not branches:
        return None, []
    return " UNION ALL ".join(branches), params

def table_search_metadata(cur, table_name: str) -> tuple[set[str], bool]:
    with schema_cache_lock:
        cached = schema_cache.get(table_name)
    if cached and cached[1]:
        return cached
    cur.execute("SELECT to_regclass(%s) AS table_ref", (table_name,))
    if not cur.fetchone()["table_ref"]:
        return set(), False
    columns = existing_columns(cur, table_name)
    cur.execute(
        """SELECT i.indisvalid AND i.indisready AS ready
           FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
           WHERE c.relname = %s""",
        (f"{table_name}_document_50k_simple_tsv_idx",),
    )
    row = cur.fetchone()
    value = (columns, bool(row and row["ready"]))
    with schema_cache_lock:
        schema_cache[table_name] = value
    return value

def metadata_projection_for_columns(columns: set[str], alias: str = "t") -> sql.Composable:
    excluded = {"id", "document", "embedding", *INTERNAL_METADATA_KEYS}
    included = sorted(column for column in columns if column not in excluded)
    if not included:
        return sql.SQL("'{}'::jsonb AS metadata")
    alias_id = sql.Identifier(alias)
    pairs = sql.SQL(", ").join(
        sql.SQL("({}, to_jsonb({}.{}))").format(
            sql.Literal(column), alias_id, sql.Identifier(column)
        )
        for column in included
    )
    return sql.SQL(
        "coalesce((SELECT jsonb_object_agg(item.key, item.value) "
        "FROM (VALUES {}) AS item(key, value) "
        "WHERE item.value <> 'null'::jsonb), '{{}}'::jsonb) AS metadata"
    ).format(pairs)

def invalidate_search_cache():
    global search_generation
    with search_cache_lock:
        search_generation += 1
        search_cache.clear()

def search_cache_key(data: MultiSearchQuery, categories: list[str], limit: int) -> str:
    payload = json.dumps(
        [search_generation, EPHEMERAL_RECALL_DAYS, data.model_dump(mode="json") if hasattr(data, "model_dump") else data.dict(), categories, limit],
        sort_keys=True,
        separators=(",", ":"),
    )
    return "memorex:search:" + hashlib.sha256(payload.encode()).hexdigest()

def get_cached_search(key: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    with search_cache_lock:
        cached = search_cache.get(key)
        if cached and now - cached[0] <= SEARCH_RESULT_CACHE_TTL_SECONDS:
            return cached[1]
    if redis_client:
        try:
            value = redis_client.get(key)
            return json.loads(value) if value else None
        except Exception as exc:
            logger.warning("Redis cache read failed: %s", exc)
    return None

def put_cached_search(key: str, value: Dict[str, Any]):
    with search_cache_lock:
        if len(search_cache) >= SEARCH_RESULT_CACHE_MAX_ITEMS:
            oldest = min(search_cache, key=lambda item: search_cache[item][0])
            search_cache.pop(oldest, None)
        search_cache[key] = (time.time(), value)
    if redis_client:
        try:
            redis_client.setex(key, SEARCH_RESULT_CACHE_TTL_SECONDS, json.dumps(value))
        except Exception as exc:
            logger.warning("Redis cache write failed: %s", exc)

def safe_metadata_key(key: str) -> str:
    try:
        return _validate_metadata_key(key)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

def active_lifecycle_clause(existing_cols: set[str], include_inactive: bool, alias: str = "t") -> Optional[str]:
    if include_inactive or "lifecycle_status" not in existing_cols:
        return None
    return f"({alias}.lifecycle_status IS NULL OR {alias}.lifecycle_status = 'active')"

def active_lifecycle_clause_sql(existing_cols: set[str], include_inactive: bool, alias: str = "t") -> Optional[sql.Composable]:
    if include_inactive or "lifecycle_status" not in existing_cols:
        return None
    alias_id = sql.Identifier(alias)
    return sql.SQL("({alias}.lifecycle_status IS NULL OR {alias}.lifecycle_status = 'active')").format(
        alias=alias_id
    )

def build_metadata_where(metadata: Optional[Dict[str, Any]], filters: Optional[List[FilterCriteria]], existing_cols: set[str], alias: str = "t", include_inactive: bool = True, project: Optional[str] = None) -> tuple[sql.Composable, list[Any]]:
    where_clauses: list[sql.Composable] = []
    where_vals: list[Any] = []
    unsatisfiable = False
    alias_id = sql.Identifier(alias)
    if project is not None:
        # Prefer explicit scope over inferred enrichment. Never drop a filter
        # simply because this category has no matching metadata columns.
        fields = [
            sql.SQL("NULLIF(btrim({}.{}), '')").format(alias_id, sql.Identifier(key))
            for key in ("project", "repo", "repository", "enrichment_project")
            if key in existing_cols
        ]
        if not fields:
            unsatisfiable = True
        else:
            scope = sql.SQL("lower(coalesce({}))").format(sql.SQL(", ").join(fields))
            if "/" not in project:
                scope = sql.SQL("regexp_replace({}, '^.*/', '')").format(scope)
            where_clauses.append(sql.SQL("{} = lower(%s)").format(scope))
            where_vals.append(project)
    if metadata:
        for key, value in metadata.items():
            safe_key = validate_filter_key(key)
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ValueError(f"Metadata filter value must be scalar: {key}")
            if safe_key not in existing_cols:
                unsatisfiable = True
                continue
            col_ref = sql.SQL("{}.{}").format(alias_id, sql.Identifier(safe_key))
            if value is None:
                where_clauses.append(sql.SQL("{} IS NULL").format(col_ref))
            else:
                where_clauses.append(sql.SQL("{} = %s").format(col_ref))
                where_vals.append(str(value))

    if filters:
        for f in filters:
            safe_key = validate_filter_key(f.key)
            op = validate_filter_operator(f.op)
            col_ref = sql.SQL("{}.{}").format(alias_id, sql.Identifier(safe_key))
            if op == "in":
                in_vals = normalize_in_values(f.value)
                if safe_key not in existing_cols:
                    unsatisfiable = True
                    continue
                where_clauses.append(sql.SQL("{} = ANY(%s)").format(col_ref))
                where_vals.append(in_vals)
            elif op == "!=":
                if f.value is not None and not isinstance(f.value, (str, int, float, bool)):
                    raise ValueError("Filter operator '!=' requires a scalar or null value")
                if safe_key not in existing_cols:
                    if f.value is None:
                        unsatisfiable = True
                    continue
                where_clauses.append(sql.SQL("{} IS DISTINCT FROM %s").format(col_ref))
                where_vals.append(None if f.value is None else str(f.value))
            elif op == "contains":
                if f.value is None or not isinstance(f.value, (str, int, float, bool)):
                    raise ValueError("Filter operator 'contains' requires a non-null scalar value")
                if safe_key not in existing_cols:
                    unsatisfiable = True
                    continue
                where_clauses.append(sql.SQL("{} ILIKE %s").format(col_ref))
                where_vals.append(f"%{f.value}%")
            elif op == "=":
                if f.value is not None and not isinstance(f.value, (str, int, float, bool)):
                    raise ValueError("Filter operator '=' requires a scalar or null value")
                if safe_key not in existing_cols:
                    unsatisfiable = True
                    continue
                if f.value is None:
                    where_clauses.append(sql.SQL("{} IS NULL").format(col_ref))
                else:
                    where_clauses.append(sql.SQL("{} = %s").format(col_ref))
                    where_vals.append(str(f.value))
            else:
                if f.value is None or not isinstance(f.value, (str, int, float, bool)):
                    raise ValueError(f"Filter operator '{op}' requires a non-null scalar value")
                if safe_key not in existing_cols:
                    unsatisfiable = True
                    continue
                where_clauses.append(sql.SQL("{} {} %s").format(col_ref, sql.SQL(op)))
                where_vals.append(str(f.value))

    if unsatisfiable:
        return (sql.SQL("WHERE FALSE"), [])
    if not include_inactive and EPHEMERAL_RECALL_DAYS and {"retention", "created_at"} <= existing_cols:
        # The backend writes Unix seconds as text. Preserve undated legacy rows.
        where_clauses.append(
            sql.SQL(
                "({alias}.retention IS DISTINCT FROM 'ephemeral' OR CASE "
                "WHEN {alias}.created_at ~ '^[0-9]{{1,12}}([.][0-9]+)?$' "
                "THEN {alias}.created_at::double precision >= extract(epoch from now()) - %s "
                "ELSE TRUE END)"
            ).format(alias=alias_id)
        )
        where_vals.append(EPHEMERAL_RECALL_DAYS * 86400)
    lifecycle_clause = active_lifecycle_clause_sql(existing_cols, include_inactive, alias=alias)
    if lifecycle_clause is not None:
        where_clauses.append(lifecycle_clause)
    if where_clauses:
        return (sql.SQL("WHERE ") + sql.SQL(" AND ").join(where_clauses), where_vals)
    return (sql.SQL(""), [])

def build_lexical_tsquery(query_text: str) -> str:
    terms: list[str] = []
    seen: set[str] = set()
    for raw_term in re.findall(r"[A-Za-z0-9]+", query_text.lower()):
        if len(raw_term) < 3 or raw_term in LEXICAL_STOP_WORDS or raw_term in seen:
            continue
        seen.add(raw_term)
        terms.append(raw_term)
        if len(terms) >= 12:
            break
    return " | ".join(f"{term}:*" for term in terms)

def vector_score(distance: Any) -> float:
    try:
        value = float(distance)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(1.0, 1.0 - (value / 1.5)))

def text_score(rank: Any, max_rank: float) -> float:
    try:
        value = float(rank)
    except (TypeError, ValueError):
        return 0.0
    if max_rank <= 0:
        return 0.0
    return max(0.0, min(1.0, value / max_rank))

def combine_candidates(
    category: str,
    rows: list[Dict[str, Any]],
    limit: int,
    recency_decay: Optional[float] = None,
    explain: bool = False,
) -> list[Dict[str, Any]]:
    max_rank = max((float(row.get("lexical_rank") or 0) for row in rows), default=0.0)
    by_id: dict[str, Dict[str, Any]] = {}
    for row in rows:
        row_category = row.get("category") or category
        memory_id = f"{row_category}:{row['id']}"
        current = by_id.get(memory_id)
        if current is None:
            current = {
                "id": row["id"],
                "distance": row.get("distance"),
                "lexical_rank": float(row.get("lexical_rank") or 0),
                "category": row_category,
                "created_at": row.get("created_at"),
            }
            by_id[memory_id] = current
            continue
        if row.get("distance") is not None and (
            current.get("distance") is None or float(row["distance"]) < float(current["distance"])
        ):
            current["distance"] = row["distance"]
        current["lexical_rank"] = max(float(current.get("lexical_rank") or 0), float(row.get("lexical_rank") or 0))

    results = []
    now_ts = time.time()
    for row in by_id.values():
        v_score = vector_score(row.get("distance"))
        t_score = text_score(row.get("lexical_rank"), max_rank)
        score = (SEARCH_VECTOR_WEIGHT * v_score) + (SEARCH_TEXT_WEIGHT * t_score)
        recency_multiplier = 1.0
        if recency_decay and recency_decay > 0:
            created_at_str = row.get("created_at")
            if created_at_str:
                try:
                    if "T" in str(created_at_str):
                        dt = datetime.fromisoformat(str(created_at_str).replace("Z", "+00:00"))
                        created_ts = dt.timestamp()
                    else:
                        created_ts = float(created_at_str)
                    age_days = (now_ts - created_ts) / 86400.0
                    if age_days > 0:
                        decay_multiplier = math.pow(0.5, age_days / recency_decay)
                        recency_multiplier = decay_multiplier
                        score = score * decay_multiplier
                except Exception:
                    pass
        row["score"] = score
        if explain:
            has_vector = row.get("distance") is not None
            has_lexical = float(row.get("lexical_rank") or 0) > 0 or not has_vector
            if has_vector and has_lexical:
                matched_via = "hybrid"
            elif has_lexical:
                matched_via = "lexical"
            else:
                matched_via = "vector"
            row["explanation"] = {
                "matched_via": matched_via,
                "vector_score": v_score,
                "text_score": t_score,
                "recency_multiplier": recency_multiplier,
                "hybrid_score": score,
                "cross_encoder_score": None,
                "ranked_by": "hybrid",
            }
        results.append(row)

    results.sort(key=lambda item: (-float(item.get("score") or 0), float(item["distance"]) if item.get("distance") is not None else math.inf, -float(item.get("lexical_rank") or 0)))
    return results[:limit]

def search_category(
    cur,
    category: str,
    query_text: str,
    emb_str: str,
    limit: int,
    metadata: Optional[Dict[str, Any]],
    filters: Optional[List[FilterCriteria]] = None,
    recency_decay: Optional[float] = None,
    include_inactive: bool = True,
    project: Optional[str] = None,
    base_limit: Optional[int] = None,
    explain: bool = False,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> list[Dict[str, Any]]:
    lexical_timed_out = False
    table_name = table_for(category)
    existing_cols, lexical_ready = table_search_metadata(cur, table_name)
    try:
        where_sql, where_vals = build_metadata_where(
            metadata, filters, existing_cols, include_inactive=include_inactive, project=project
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not existing_cols or where_sql == sql.SQL("WHERE FALSE"):
        return []

    table_id = sql.Identifier(table_name)
    has_where = where_sql != sql.SQL("")
    vector_conditions = [sql.SQL("t.embedding IS NOT NULL")]
    if "embedding_status" in existing_cols:
        vector_conditions.append(
            sql.SQL("COALESCE(LOWER(t.embedding_status), '') NOT IN ('pending', 'retry', 'processing')")
        )
    vector_cond_sql = sql.SQL(" AND ").join(vector_conditions)
    vector_where_sql = (
        sql.SQL("{} AND {}").format(where_sql, vector_cond_sql)
        if has_where
        else sql.SQL("WHERE {}").format(vector_cond_sql)
    )
    effective_base = base_limit or limit
    vector_limit = max(effective_base * 2, limit, 20)
    lexical_limit = max(effective_base * SEARCH_LEXICAL_MULTIPLIER, limit, 20)

    vector_query = sql.SQL("""
        SELECT id, created_at,
               embedding::halfvec({dims}) <=> CAST(%s AS halfvec({dims})) AS distance,
               0.0::double precision AS lexical_rank
        FROM {table} t
        {where_clause}
        ORDER BY embedding::halfvec({dims}) <=> CAST(%s AS halfvec({dims})) ASC
        LIMIT %s
    """).format(
        dims=sql.Literal(EMBEDDING_DIMS),
        table=table_id,
        where_clause=vector_where_sql,
    )
    cur.execute(vector_query, [emb_str] + where_vals + [emb_str, vector_limit])
    rows = list(cur.fetchall())

    if not lexical_ready:
        if diagnostics is not None:
            diagnostics["lexical_timed_out"] = False
        return combine_candidates(category, rows, limit, recency_decay, explain=explain)

    lexical_tsquery = build_lexical_tsquery(query_text)
    if not lexical_tsquery:
        if diagnostics is not None:
            diagnostics["lexical_timed_out"] = False
        return combine_candidates(category, rows, limit, recency_decay, explain=explain)

    lexical_query = sql.SQL("""
        SELECT id, created_at,
               NULL::double precision AS distance,
               ts_rank_cd(to_tsvector('simple', left(coalesce(document, ''), {max_chars})), to_tsquery('simple', %s)) AS lexical_rank
        FROM {table} t
        {where_clause}
        {connector} to_tsquery('simple', %s) @@ to_tsvector('simple', left(coalesce(document, ''), {max_chars}))
        ORDER BY lexical_rank DESC
        LIMIT %s
    """).format(
        max_chars=sql.Literal(SEARCH_LEXICAL_MAX_CHARS),
        table=table_id,
        where_clause=where_sql,
        connector=sql.SQL("AND") if has_where else sql.SQL("WHERE"),
    )
    cur.execute("SAVEPOINT lexical_search")
    try:
        cur.execute(f"SET LOCAL statement_timeout = {SEARCH_LEXICAL_TIMEOUT_MS}")
        cur.execute(lexical_query, [lexical_tsquery] + where_vals + [lexical_tsquery, lexical_limit])
        rows.extend(cur.fetchall())
        cur.execute("SET LOCAL statement_timeout = 0")
        cur.execute("RELEASE SAVEPOINT lexical_search")
    except psycopg2.errors.QueryCanceled:
        lexical_timed_out = True
        cur.execute("ROLLBACK TO SAVEPOINT lexical_search")
        cur.execute("RELEASE SAVEPOINT lexical_search")
        logger.warning("Lexical search timed out for category=%s", category)
    if diagnostics is not None:
        diagnostics["lexical_timed_out"] = lexical_timed_out
    return combine_candidates(category, rows, limit, recency_decay, explain=explain)

def hydrate_candidates(candidates: list[Dict[str, Any]], cur=None) -> list[Dict[str, Any]]:
    if not candidates:
        return []
    by_category: dict[str, list[Any]] = {}
    for candidate in candidates:
        by_category.setdefault(candidate["category"], []).append(candidate["id"])
    hydrated: dict[tuple[str, str], Dict[str, Any]] = {}

    def _hydrate_with_cursor(active_cur):
        for category, ids in by_category.items():
            table_name = table_for(category)
            columns, _ = table_search_metadata(active_cur, table_name)
            active_cur.execute(
                sql.SQL("SELECT id, left(document, %s) AS document, {} FROM {} t WHERE id = ANY(%s)").format(
                    metadata_projection_for_columns(columns, "t"),
                    sql.Identifier(table_name),
                ),
                (SEARCH_DOCUMENT_MAX_CHARS, ids),
            )
            for row in active_cur.fetchall():
                hydrated[(category, str(row["id"]))] = row

    if cur is not None:
        _hydrate_with_cursor(cur)
    else:
        with get_db_connection() as conn:
            with conn.cursor() as active_cur:
                _hydrate_with_cursor(active_cur)
    results = []
    for candidate in candidates:
        row = hydrated.get((candidate["category"], str(candidate["id"])))
        if row:
            candidate.pop("created_at", None)
            candidate["document"] = row["document"]
            candidate["metadata"] = row["metadata"]
            results.append(candidate)
    return results

def search_category_parallel(
    category: str,
    query_text: str,
    emb_str: str,
    limit: int,
    metadata: Optional[Dict[str, Any]],
    filters: Optional[List[FilterCriteria]] = None,
    recency_decay: Optional[float] = None,
    ef_search: Optional[int] = None,
    include_inactive: bool = True,
    project: Optional[str] = None,
    base_limit: Optional[int] = None,
    explain: bool = False,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> list[Dict[str, Any]]:
    started_at = time.time()
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SET statement_timeout = {SEARCH_TOTAL_BUDGET_MS}")
            if ef_search is not None:
                cur.execute(f"SET hnsw.ef_search = {ef_search}")
            results = search_category(
                cur,
                category,
                query_text,
                emb_str,
                limit,
                metadata,
                filters,
                recency_decay,
                include_inactive=include_inactive,
                project=project, base_limit=base_limit,
                explain=explain,
                diagnostics=diagnostics,
            )
    logger.info("Search category %s completed in %.2f ms", category, (time.time() - started_at) * 1000)
    return results


BASE_TABLE_COLUMNS = frozenset({"id", "document", "embedding", "created_at", "updated_at"})
CONTROL_COLUMNS = {
    "embedding_source_text": "TEXT",
    "embedding_status": "TEXT",
    "embedding_queued_at": "TEXT",
    "embedding_started_at": "TEXT",
    "embedding_finished_at": "TEXT",
    "embedding_available_at": "TEXT",
    "embedding_attempts": "INTEGER DEFAULT 0",
    "embedding_error": "TEXT",
}


def _invalidate_schema_cache(table_name: str):
    with schema_cache_lock:
        schema_cache.pop(table_name, None)


def _ensure_table(conn, category: str, metadata: Dict[str, Any]):
    table_name = table_for(category)
    table_id = sql.Identifier(table_name)
    validated_keys = [safe_metadata_key(key) for key in (metadata or {}).keys()]
    required_cols = set(BASE_TABLE_COLUMNS) | set(CONTROL_COLUMNS.keys()) | set(validated_keys)

    with schema_cache_lock:
        cached = schema_cache.get(table_name)
    if cached and required_cols.issubset(cached[0]):
        return

    with conn.cursor() as cur:
        # Create table if not exists
        cur.execute(
            sql.SQL("""
                CREATE TABLE IF NOT EXISTS {} (
                    id SERIAL PRIMARY KEY,
                    document TEXT NOT NULL,
                    embedding vector({}),
                    created_at TEXT,
                    updated_at TEXT
                )
            """).format(table_id, sql.Literal(EMBEDDING_DIMS))
        )

        # Check existing columns
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table_name,))
        existing_cols = {row['column_name'] for row in cur.fetchall()}

        for column_name, column_type in CONTROL_COLUMNS.items():
            if column_name not in existing_cols:
                cur.execute(
                    sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} {}").format(
                        table_id, sql.Identifier(column_name), sql.SQL(column_type)
                    )
                )
                existing_cols.add(column_name)

        # Fail closed before executing any dynamic ALTER TABLE if column caps would be exceeded.
        # Known lifecycle/link columns are exempted from the custom column cap so lifecycle
        # operations (e.g., supersede/archive/restore) never fail on wide active tables.
        new_keys = list(dict.fromkeys(k for k in validated_keys if k not in existing_cols))
        new_custom_keys = [k for k in new_keys if k not in LIFECYCLE_METADATA_COLUMNS]
        if new_custom_keys:
            existing_custom_cols = existing_cols - SYSTEM_TABLE_COLUMNS - LIFECYCLE_METADATA_COLUMNS
            projected_total = len(existing_cols) + len(new_keys)
            projected_custom = len(existing_custom_cols) + len(new_custom_keys)
            if projected_total > MAX_TABLE_COLUMNS or projected_custom > MAX_CUSTOM_COLUMNS_PER_TABLE:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Metadata column limit exceeded for category {category!r}: "
                        f"adding {len(new_custom_keys)} custom column(s) would reach "
                        f"{projected_total} total / {projected_custom} custom columns "
                        f"(limits: {MAX_TABLE_COLUMNS} total, {MAX_CUSTOM_COLUMNS_PER_TABLE} custom)"
                    ),
                )

        # Add missing columns
        for safe_key in new_keys:
            cur.execute(
                sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} TEXT").format(
                    table_id, sql.Identifier(safe_key)
                )
            )
            existing_cols.add(safe_key)
    conn.commit()
    with schema_cache_lock:
        prior = schema_cache.get(table_name)
        prior_cols = prior[0] if prior else set()
        lexical_ready = prior[1] if prior else False
        schema_cache[table_name] = (set(prior_cols) | set(existing_cols), lexical_ready)

def sanitize(val):
    if val is None: return None
    if isinstance(val, str):
        return val.replace('\x00', '')
    return val

def normalize_message_id(value: Optional[str]) -> Optional[str]:
    message_id = sanitize(value)
    if not message_id:
        return None
    message_id = message_id.strip()
    if message_id.startswith("<") and message_id.endswith(">") and len(message_id) > 2:
        message_id = message_id[1:-1].strip()
    return message_id or None

def resolve_embedding_source(content: Optional[str], embedding_text: Optional[str]) -> Optional[str]:
    if embedding_text is not None:
        return sanitize(embedding_text)
    if content is not None:
        return sanitize(content)
    return None


def email_identity(metadata: Dict[str, Any]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    account = sanitize(metadata.get("account")) if metadata else None
    folder = sanitize(metadata.get("folder")) if metadata else None
    uid = sanitize(metadata.get("uid")) if metadata else None
    return account, folder, uid

def email_message_id(metadata: Dict[str, Any]) -> Optional[str]:
    if not metadata:
        return None
    return normalize_message_id(metadata.get("message_id"))

@app.post("/remember")
def remember(data: MemoryCreate, token: str = Depends(verify_token)):
    try:
        clean_content = sanitize(data.content)
        embedding_source = resolve_embedding_source(data.content, data.embedding_text)
        if not embedding_source:
            raise Exception("No embedding source provided.")
        embedding_source_override = sanitize(data.embedding_text) if data.embedding_text is not None else None
        if embedding_source_override == clean_content:
            embedding_source_override = None
        now_str = str(time.time())
        metadata = data.metadata or {}
        if data.related_to:
            metadata["related_to"] = json.dumps(data.related_to)
        with get_db_connection() as conn:
            _ensure_table(conn, data.category, metadata)
            table_name = table_for(data.category)

            for attempt in range(2):
                try:
                    if data.category == "emails":
                        account, folder, uid = email_identity(metadata)
                        message_id = email_message_id(metadata)
                        uidvalidity = str(metadata["uidvalidity"]) if metadata.get("uidvalidity") is not None else None
                        if account and message_id:
                            with conn.cursor() as cur:
                                cur.execute(
                                    f"""
                                    SELECT id
                                    FROM {table_name}
                                    WHERE account = %s AND message_id = %s
                                    ORDER BY id DESC
                                    LIMIT 1
                                    """,
                                    (account, message_id),
                                )
                                existing = cur.fetchone()
                                if existing:
                                    conn.commit()
                                    return {
                                        "success": True,
                                        "memory": {
                                            "id": existing["id"],
                                            "document": data.content,
                                            "metadata": metadata,
                                            "deduplicated": True,
                                        },
                                    }
                        if account and folder and uid:
                            with conn.cursor() as cur:
                                identity_sql = "account = %s AND folder = %s AND uid = %s"
                                identity_values = [account, folder, uid]
                                if uidvalidity:
                                    identity_sql += " AND uidvalidity = %s"
                                    identity_values.append(uidvalidity)
                                elif "uidvalidity" in existing_columns(cur, table_name):
                                    # Epoch-less clients must not match rows in a known epoch.
                                    identity_sql += " AND uidvalidity IS NULL"
                                cur.execute(
                                    f"SELECT id FROM {table_name} WHERE {identity_sql} ORDER BY id DESC LIMIT 1",
                                    tuple(identity_values),
                                )
                                existing = cur.fetchone()
                                if existing:
                                    conn.commit()
                                    return {
                                        "success": True,
                                        "memory": {
                                            "id": existing["id"],
                                            "document": data.content,
                                            "metadata": metadata,
                                            "deduplicated": True,
                                        },
                                    }

                    cols = [
                        "document",
                        "embedding",
                        "embedding_source_text",
                        "created_at",
                        "updated_at",
                        "embedding_status",
                        "embedding_queued_at",
                        "embedding_started_at",
                        "embedding_finished_at",
                        "embedding_available_at",
                        "embedding_attempts",
                        "embedding_error",
                    ]
                    vals = [
                        clean_content,
                        None,
                        embedding_source_override,
                        now_str,
                        now_str,
                        "pending",
                        now_str,
                        None,
                        None,
                        now_str,
                        0,
                        None,
                    ]

                    for k, v in metadata.items():
                        safe_key = safe_metadata_key(k)
                        cols.append(safe_key)
                        vals.append(sanitize(str(v)))

                    insert_query = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
                        sql.Identifier(table_name),
                        sql.SQL(", ").join(sql.Identifier(col) for col in cols),
                        sql.SQL(", ").join(sql.Placeholder() for _ in vals),
                    )

                    with conn.cursor() as cur:
                        cur.execute(insert_query, vals)
                        mem_id = cur.fetchone()['id']
                    break
                except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
                    if attempt == 1:
                        raise
                    conn.rollback()
                    _invalidate_schema_cache(table_name)
                    _ensure_table(conn, data.category, metadata)
            conn.commit()
        invalidate_search_cache()
        return {"success": True, "memory": {"id": mem_id, "document": data.content, "metadata": metadata}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /remember: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/search")
def search(data: SearchQuery, token: str = Depends(verify_token)):
    try:
        started_at = time.time()
        emb = get_cached_embedding(data.query)
        if not emb:
            raise Exception("Failed to generate embedding")

        ef_search = data.ef_search or HNSW_EF_SEARCH
        emb_str = f"[{','.join(map(str, emb))}]"
        result_limit = max(1, min(int(data.limit or 10), 100))
        fetch_limit = result_limit * 2

        search_diag: Dict[str, Any] = {}
        rerank_diag: Dict[str, Any] = {}
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SET hnsw.ef_search = {ef_search}")
                search_kwargs: Dict[str, Any] = {
                    "include_inactive": data.include_inactive,
                    "project": data.project,
                }
                if data.explain:
                    search_kwargs["explain"] = True
                    search_kwargs["diagnostics"] = search_diag
                results = search_category(
                    cur,
                    data.category,
                    data.query,
                    emb_str,
                    fetch_limit,
                    data.metadata,
                    data.filters,
                    data.recency_decay,
                    base_limit=result_limit,
                    **search_kwargs,
                )
                results = hydrate_candidates(results, cur=cur)
        results = rerank_candidates(
            data.query,
            results,
            max(1, min(int(data.limit or 10), 100)),
            explain=data.explain,
            diagnostics=rerank_diag,
        )

        response: Dict[str, Any] = {"success": True, "results": results}
        if data.explain:
            response["explanation"] = {
                "reranker_applied": bool(rerank_diag.get("reranker_applied", False)),
                "lexical_timed_out": bool(search_diag.get("lexical_timed_out", False)),
                "budget_timed_out": False,
                "cache_hit": False,
                "latency_ms": round((time.time() - started_at) * 1000, 2),
            }
        return response
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /search: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/search-multi")
def search_multi(data: MultiSearchQuery, token: str = Depends(verify_token)):
    try:
        categories = list(dict.fromkeys(data.categories or sorted(ALLOWED_CATEGORIES)))
        for category in categories:
            table_for(category)

        result_limit = max(1, min(int(data.limit or 10), 100))
        fetch_limit = result_limit * 2
        per_category_limit = fetch_limit
        ef_search = data.ef_search or HNSW_EF_SEARCH
        started_at = time.time()
        cache_key = search_cache_key(data, categories, result_limit)
        cached = get_cached_search(cache_key)
        if cached:
            response = dict(cached)
            latency_ms = round((time.time() - started_at) * 1000, 2)
            response["cache_hit"] = True
            response["latency_ms"] = latency_ms
            response.setdefault("partial", False)
            response.setdefault("failed_categories", [])
            response.setdefault("timed_out_categories", [])
            if data.explain and isinstance(cached.get("explanation"), dict):
                explanation = dict(cached["explanation"])
                explanation["cache_hit"] = True
                explanation["latency_ms"] = latency_ms
                response["explanation"] = explanation
            return response
        emb = get_cached_embedding(data.query)
        if not emb:
            raise Exception("Failed to generate embedding")

        sep = ","
        emb_str = f"[{sep.join(map(str, emb))}]"
        combined: list[Dict[str, Any]] = []
        completed_categories: set[str] = set()
        failed_set: set[str] = set()
        lexical_timed_out = False
        budget_timed_out = False
        executor = get_search_executor()
        futures: dict[Any, tuple[str, Dict[str, Any]]] = {}
        for category in categories:
            cat_diag: Dict[str, Any] = {}
            future = executor.submit(
                search_category_parallel,
                category,
                data.query,
                emb_str,
                per_category_limit,
                data.metadata,
                data.filters,
                data.recency_decay,
                ef_search,
                include_inactive=data.include_inactive,
                project=data.project,
                explain=False, base_limit=result_limit,
                diagnostics=cat_diag,
            )
            futures[future] = (category, cat_diag)
        try:
            for future in as_completed(futures, timeout=SEARCH_TOTAL_BUDGET_MS / 1000):
                category, cat_diag = futures[future]
                try:
                    combined.extend(future.result())
                    completed_categories.add(category)
                except HTTPException:
                    raise
                except Exception as exc:
                    failed_set.add(category)
                    logger.warning("Search failed for category=%s: %s", category, type(exc).__name__)
                if cat_diag.get("lexical_timed_out"):
                    lexical_timed_out = True
        except FuturesTimeoutError:
            budget_timed_out = True
            logger.warning("Search budget exhausted after %d ms", SEARCH_TOTAL_BUDGET_MS)
        finally:
            for future in futures:
                if not future.done():
                    future.cancel()

        failed_categories = [category for category in categories if category in failed_set]
        timed_out_categories = [
            category
            for category in categories
            if category not in completed_categories and category not in failed_set
        ]
        partial = bool(failed_categories or timed_out_categories)

        combined = combine_candidates("multi", combined, fetch_limit, data.recency_decay, explain=data.explain)
        combined = hydrate_candidates(combined)
        rerank_diag: Dict[str, Any] = {}
        final_results = rerank_candidates(
            data.query,
            combined,
            result_limit,
            explain=data.explain,
            diagnostics=rerank_diag,
        )

        latency_ms = round((time.time() - started_at) * 1000, 2)
        response: Dict[str, Any] = {
            "success": True,
            "results": final_results,
            "latency_ms": latency_ms,
            "cache_hit": False,
            "partial": partial,
            "failed_categories": failed_categories,
            "timed_out_categories": timed_out_categories,
        }
        if data.explain:
            response["explanation"] = {
                "reranker_applied": bool(rerank_diag.get("reranker_applied", False)),
                "lexical_timed_out": lexical_timed_out,
                "budget_timed_out": budget_timed_out,
                "cache_hit": False,
                "latency_ms": latency_ms,
            }
        if not partial:
            put_cached_search(cache_key, response)
        return response
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /search-multi: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/queue-status")
def queue_status(token: str = Depends(verify_token)):
    try:
        totals = {"embedding_pending": 0, "enrichment_pending": 0}
        categories: dict[str, dict[str, int]] = {}
        category_tables = [(category, table_for(category)) for category in sorted(ALLOWED_CATEGORIES)]
        candidate_tables = [table_name for _, table_name in category_tables]

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                rows_by_category: dict[str, Dict[str, Any]] = {}
                for attempt in range(2):
                    tables_columns = existing_tables_columns(cur, candidate_tables)
                    query, params = build_queue_status_query(category_tables, tables_columns)
                    if not query:
                        rows_by_category = {}
                        break
                    try:
                        cur.execute(query, params)
                        rows_by_category = {row["category"]: row for row in cur.fetchall()}
                        break
                    except psycopg2.errors.UndefinedTable:
                        conn.rollback()
                        with schema_cache_lock:
                            for table_name in candidate_tables:
                                schema_cache.pop(table_name, None)
                        if attempt == 0:
                            continue
                        raise

                for category, _ in category_tables:
                    row = rows_by_category.get(category)
                    if row is None:
                        continue
                    embedding_pending = int(row["embedding_pending"])
                    enrichment_pending = int(row["enrichment_pending"])
                    categories[category] = {
                        "embedding_pending": embedding_pending,
                        "enrichment_pending": enrichment_pending,
                    }
                    totals["embedding_pending"] += embedding_pending
                    totals["enrichment_pending"] += enrichment_pending

        return {
            "success": True,
            "totals": totals,
            "categories": categories,
            "generated_at": utc_now(),
        }
    except Exception as e:
        logger.error(f"Error in /queue-status: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

EMAIL_TRIM_CHARS_SQL = "E' \\t\\n\\r\\f\\x0b\\u00a0'"

EMAIL_STRIPPED_BODY_LATERAL_SQL = f"""
CROSS JOIN LATERAL (
    SELECT BTRIM(COALESCE(t.document, ''), {EMAIL_TRIM_CHARS_SQL}) AS norm_text
    LIMIT 1
) norm
CROSS JOIN LATERAL (
    SELECT CASE
        WHEN norm.norm_text = '' THEN ''
        WHEN LEFT(norm.norm_text, 11) = 'Enrichment:' THEN
            CASE
                WHEN STRPOS(norm.norm_text, E'\\n\\n') > 0 THEN
                    BTRIM(
                        SUBSTRING(norm.norm_text FROM STRPOS(norm.norm_text, E'\\n\\n') + 2),
                        {EMAIL_TRIM_CHARS_SQL}
                    )
                ELSE ''
            END
        WHEN STRPOS(LEFT(norm.norm_text, 2007), 'Summary:') > 0
             AND STRPOS(SUBSTRING(norm.norm_text FROM STRPOS(LEFT(norm.norm_text, 2007), 'Summary:')), E'\\n\\n') > 0
             AND (
                 STRPOS(LEFT(norm.norm_text, STRPOS(LEFT(norm.norm_text, 2007), 'Summary:') - 1), E'\\n') > 0
                 OR STRPOS(LEFT(norm.norm_text, STRPOS(LEFT(norm.norm_text, 2007), 'Summary:') - 1), 'Body:') > 0
                 OR STRPOS(LEFT(norm.norm_text, STRPOS(LEFT(norm.norm_text, 2007), 'Summary:') - 1), 'Subject:') > 0
             ) THEN
            BTRIM(
                SUBSTRING(
                    norm.norm_text
                    FROM STRPOS(LEFT(norm.norm_text, 2007), 'Summary:')
                         + STRPOS(SUBSTRING(norm.norm_text FROM STRPOS(LEFT(norm.norm_text, 2007), 'Summary:')), E'\\n\\n')
                         + 1
                ),
                {EMAIL_TRIM_CHARS_SQL}
            )
        ELSE norm.norm_text
    END AS body
    LIMIT 1
) stripped
""".strip()


def normalize_email_strategy(email_strategy: Optional[str]) -> Optional[str]:
    if email_strategy is None:
        return None
    return str(email_strategy).replace("\x00", "").strip().lower()


def build_email_strategy_sql(
    email_strategy: str,
    email_max_chars: int = 1500,
    email_require_no_attachments: bool = True,
) -> tuple[str, list[str], list[Any]]:
    strategy = normalize_email_strategy(email_strategy) or ""
    max_chars = int(email_max_chars)
    require_no_attachments = bool(email_require_no_attachments)

    has_attachments_sql = (
        "(STRPOS(LOWER(stripped.body), 'attachments:') > 0 "
        "OR STRPOS(LOWER(stripped.body), 'attachment content:') > 0)"
    )
    no_attachments_sql = (
        "(STRPOS(LOWER(stripped.body), 'attachments:') = 0 "
        "AND STRPOS(LOWER(stripped.body), 'attachment content:') = 0)"
    )

    where_clauses = ["stripped.body <> ''"]
    where_vals: list[Any] = []

    if strategy == "small_only":
        where_clauses.append("CHAR_LENGTH(stripped.body) <= %s")
        where_vals.append(max_chars)
        if require_no_attachments:
            where_clauses.append(no_attachments_sql)
    elif strategy == "large_only":
        if require_no_attachments:
            where_clauses.append(f"(CHAR_LENGTH(stripped.body) > %s OR {has_attachments_sql})")
        else:
            where_clauses.append("CHAR_LENGTH(stripped.body) > %s")
        where_vals.append(max_chars)
    elif strategy == "no_attachments":
        where_clauses.append(no_attachments_sql)
    elif strategy == "off":
        where_clauses.append("FALSE")
    # "all", "", and unknown strategy values fall back to matching all non-empty bodies,
    # mirroring email_matches_strategy in enricher-worker/enrich_memory.py.

    return EMAIL_STRIPPED_BODY_LATERAL_SQL, where_clauses, where_vals


@app.get("/memories/{category}")
def get_memories_endpoint(
    category: str,
    limit: int = 50,
    offset: int = 0,
    needs_enrichment: Optional[str] = None,
    include_inactive: bool = True,
    before_id: Optional[int] = None,
    email_strategy: Optional[str] = None,
    email_max_chars: int = 1500,
    email_require_no_attachments: bool = True,
    token: str = Depends(verify_token),
):
    try:
        limit = max(1, min(int(limit), 250))
        offset = max(0, int(offset))
        table_name = table_for(category)

        normalized_strategy = normalize_email_strategy(email_strategy) if category == "emails" else None
        if category == "emails" and normalized_strategy == "off":
            return {"success": True, "memories": []}

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (table_name,))
                if not cur.fetchone()['to_regclass']:
                    return {"success": True, "memories": []}

                join_sql_clause = sql.SQL("")
                where_clauses: list[sql.Composable] = []
                where_vals: list[Any] = []

                existing_cols = existing_columns(cur, table_name)
                if needs_enrichment is not None and "needs_enrichment" in existing_cols:
                    where_clauses.append(sql.SQL("LOWER(t.needs_enrichment) = LOWER(%s)"))
                    where_vals.append(needs_enrichment)
                lifecycle_clause = active_lifecycle_clause_sql(existing_cols, include_inactive, alias="t")
                if lifecycle_clause is not None:
                    where_clauses.append(lifecycle_clause)

                if before_id is not None:
                    where_clauses.append(sql.SQL("t.id < %s"))
                    where_vals.append(int(before_id))

                if category == "emails" and normalized_strategy is not None:
                    join_str, strategy_clauses, strategy_vals = build_email_strategy_sql(
                        normalized_strategy,
                        email_max_chars=email_max_chars,
                        email_require_no_attachments=email_require_no_attachments,
                    )
                    join_sql_clause = sql.SQL(join_str)
                    where_clauses.extend(sql.SQL(clause) for clause in strategy_clauses)
                    where_vals.extend(strategy_vals)

                where_sql_clause = (
                    sql.SQL("WHERE ") + sql.SQL(" AND ").join(where_clauses)
                    if where_clauses
                    else sql.SQL("")
                )
                table_id = sql.Identifier(table_name)
                projection_sql = metadata_projection_for_columns(existing_cols, "t")

                if before_id is not None:
                    query = sql.SQL(
                        "SELECT t.id, t.document, {} FROM {} t {} {} ORDER BY t.id DESC LIMIT %s"
                    ).format(projection_sql, table_id, join_sql_clause, where_sql_clause)
                    params = where_vals + [limit]
                else:
                    query = sql.SQL(
                        "SELECT t.id, t.document, {} FROM {} t {} {} ORDER BY id DESC LIMIT %s OFFSET %s"
                    ).format(projection_sql, table_id, join_sql_clause, where_sql_clause)
                    params = where_vals + [limit, offset]

                cur.execute(query, params)
                rows = cur.fetchall()

                results = []
                for row in rows:
                    results.append({
                        "id": row['id'],
                        "document": row['document'],
                        "metadata": row['metadata']
                    })
        return {"success": True, "memories": results}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /memories: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/memories/{category}/{memory_id}")
def get_memory_endpoint(
    category: str,
    memory_id: str,
    token: str = Depends(verify_token),
):
    try:
        with get_db_connection() as conn:
            table_name = table_for(category)
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (table_name,))
                if not cur.fetchone()['to_regclass']:
                    raise HTTPException(status_code=404, detail="Memory not found")
                columns = existing_columns(cur, table_name)

                query = sql.SQL("SELECT id, document, {} FROM {} t WHERE id = %s LIMIT 1").format(
                    metadata_projection_for_columns(columns, "t"),
                    sql.Identifier(table_name),
                )
                cur.execute(query, (memory_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Memory not found")

                return {
                    "success": True,
                    "memory": {
                        "id": row['id'],
                        "document": row['document'],
                        "metadata": row['metadata'],
                    },
                }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /memories/{category}/{memory_id}: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/update")
@app.post("/cascade-update")
def update(data: MemoryUpdate, token: str = Depends(verify_token)):
    try:
        table_name = table_for(data.category)
        memory_id = parse_memory_id(data.id)
        with get_db_connection() as conn:
            with schema_cache_lock:
                known_table = table_name in schema_cache
            if not known_table:
                with conn.cursor() as cur:
                    cur.execute("SELECT to_regclass(%s)", (table_name,))
                    if not cur.fetchone()['to_regclass']:
                        raise HTTPException(status_code=404, detail="Memory not found")

            metadata = dict(data.metadata or {})
            if data.related_to:
                metadata["related_to"] = json.dumps(data.related_to)
            _ensure_table(conn, data.category, metadata)
            
            set_clauses: list[sql.Composable] = [sql.SQL("updated_at = %s")]
            set_vals: list[Any] = [str(time.time())]
            needs_embedding_refresh = False
            
            if data.content is not None:
                clean_content = sanitize(data.content)
                set_clauses.append(sql.SQL("document = %s"))
                set_vals.append(clean_content)
                needs_embedding_refresh = True

            embedding_source = resolve_embedding_source(data.content, data.embedding_text)
            if embedding_source is not None:
                needs_embedding_refresh = True
                now_str = str(time.time())
                embedding_source_override = sanitize(data.embedding_text) if data.embedding_text is not None else None
                if embedding_source_override == data.content:
                    embedding_source_override = None
                set_clauses.extend(
                    [
                        sql.SQL("embedding = NULL"),
                        sql.SQL("embedding_status = %s"),
                        sql.SQL("embedding_source_text = %s"),
                        sql.SQL("embedding_queued_at = %s"),
                        sql.SQL("embedding_started_at = %s"),
                        sql.SQL("embedding_finished_at = %s"),
                        sql.SQL("embedding_available_at = %s"),
                        sql.SQL("embedding_attempts = %s"),
                        sql.SQL("embedding_error = %s"),
                    ]
                )
                set_vals.extend(["pending", embedding_source_override, now_str, None, None, now_str, 0, None])
                
            for k, v in metadata.items():
                safe_key = safe_metadata_key(k)
                set_clauses.append(sql.SQL("{} = %s").format(sql.Identifier(safe_key)))
                set_vals.append(sanitize(str(v)))
                
            set_vals.append(memory_id)
            update_query = sql.SQL("UPDATE {} SET {} WHERE id = %s").format(
                sql.Identifier(table_name),
                sql.SQL(", ").join(set_clauses),
            )
            
            for attempt in range(2):
                try:
                    with conn.cursor() as cur:
                        cur.execute(update_query, set_vals)
                        if cur.rowcount == 0:
                            raise HTTPException(status_code=404, detail="Memory not found")
                    break
                except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn):
                    if attempt == 1:
                        raise
                    conn.rollback()
                    _invalidate_schema_cache(table_name)
                    _ensure_table(conn, data.category, metadata)
            conn.commit()
        invalidate_search_cache()
        return {"success": True, "embedding_queued": needs_embedding_refresh}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /update: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/supersede")
def supersede(data: MemorySupersede, token: str = Depends(verify_token)):
    try:
        prev_table_name = table_for(data.previous_category)
        table_name = table_for(data.category)
        previous_id = parse_memory_id(data.previous_id)

        clean_content = sanitize(data.content)
        embedding_source = resolve_embedding_source(data.content, data.embedding_text)
        if not embedding_source:
            raise HTTPException(status_code=422, detail="No embedding source provided.")
        embedding_source_override = sanitize(data.embedding_text) if data.embedding_text is not None else None
        if embedding_source_override == clean_content:
            embedding_source_override = None

        now_str = str(time.time())
        metadata = dict(data.metadata or {})
        if data.related_to:
            metadata["related_to"] = json.dumps(data.related_to)
        previous_metadata = (
            dict(data.previous_metadata)
            if data.previous_metadata is not None
            else {"lifecycle_status": "archived"}
        )

        metadata.update(supersedes_category=data.previous_category, supersedes_id=str(previous_id))
        previous_metadata.update(superseded_by_category=data.category, superseded_by_id="")

        # Ensure schema columns before the write transaction because _ensure_table commits.
        with get_db_connection() as ddl_conn:
            with ddl_conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (prev_table_name,))
                if not cur.fetchone()['to_regclass']:
                    raise HTTPException(status_code=404, detail="Memory not found")
            if data.previous_category == data.category:
                _ensure_table(ddl_conn, data.category, {**previous_metadata, **metadata})
            else:
                _ensure_table(ddl_conn, data.previous_category, previous_metadata)
                _ensure_table(ddl_conn, data.category, metadata)

        set_clauses: list[sql.Composable] = [sql.SQL("updated_at = %s")]
        set_vals: list[Any] = [now_str]
        for k, v in previous_metadata.items():
            safe_key = safe_metadata_key(k)
            set_clauses.append(sql.SQL("{} = %s").format(sql.Identifier(safe_key)))
            set_vals.append(sanitize(str(v)))
        set_vals.append(previous_id)

        cols = [
            "document",
            "embedding",
            "embedding_source_text",
            "created_at",
            "updated_at",
            "embedding_status",
            "embedding_queued_at",
            "embedding_started_at",
            "embedding_finished_at",
            "embedding_available_at",
            "embedding_attempts",
            "embedding_error",
        ]
        vals: list[Any] = [
            clean_content,
            None,
            embedding_source_override,
            now_str,
            now_str,
            "pending",
            now_str,
            None,
            None,
            now_str,
            0,
            None,
        ]
        for k, v in metadata.items():
            safe_key = safe_metadata_key(k)
            cols.append(safe_key)
            vals.append(sanitize(str(v)))

        prev_table_id = sql.Identifier(prev_table_name)
        table_id = sql.Identifier(table_name)
        update_prev_query = sql.SQL("UPDATE {} SET {} WHERE id = %s").format(
            prev_table_id,
            sql.SQL(", ").join(set_clauses),
        )
        insert_new_query = sql.SQL("INSERT INTO {} ({}) VALUES ({}) RETURNING id").format(
            table_id,
            sql.SQL(", ").join(sql.Identifier(col) for col in cols),
            sql.SQL(", ").join(sql.Placeholder() for _ in vals),
        )
        link_prev_query = sql.SQL("UPDATE {} SET superseded_by_id = %s WHERE id = %s").format(
            prev_table_id
        )

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (prev_table_name,))
                if not cur.fetchone()['to_regclass']:
                    raise HTTPException(status_code=404, detail="Memory not found")

                cur.execute(update_prev_query, set_vals)
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Memory not found")

                cur.execute(insert_new_query, vals)
                mem_id = cur.fetchone()['id']
                cur.execute(link_prev_query, (str(mem_id), previous_id))
            conn.commit()

        invalidate_search_cache()
        return {
            "success": True,
            "memory": {
                "id": mem_id,
                "category": data.category,
                "document": data.content,
                "metadata": metadata,
            },
            "previous": {
                "id": data.previous_id,
                "category": data.previous_category,
                "status": previous_metadata.get("lifecycle_status", "archived"),
                "success": True,
                "embedding_queued": False,
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /supersede: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/delete")
def delete_item(data: MemoryDelete, token: str = Depends(verify_token)):
    try:
        with get_db_connection() as conn:
            table_name = table_for(data.category)
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("DELETE FROM {} WHERE id = %s").format(sql.Identifier(table_name)),
                    [data.id],
                )
            conn.commit()
        invalidate_search_cache()
        return {"success": True}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /delete: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/delete-email")
def delete_email(data: EmailDelete, token: str = Depends(verify_token)):
    try:
        account = sanitize(data.account)
        if not account:
            raise HTTPException(status_code=422, detail="Account is required")

        with get_db_connection() as conn:
            table_name = table_for("emails")
            with conn.cursor() as cur:
                existing_cols = existing_columns(cur, table_name)

            message_id = normalize_message_id(data.message_id)
            fallback_fields = [
                ("subject", sanitize(data.subject)),
                ("sender", sanitize(data.sender)),
                ("receiver", sanitize(data.receiver)),
                ("date", sanitize(data.date)),
            ]
            matched = [(field, value) for field, value in fallback_fields if value]

            delete_attempts: list[tuple[str, list[Any]]] = []
            if message_id and "message_id" in existing_cols:
                delete_attempts.append(("account = %s AND message_id = %s", [account, message_id]))
                if len(matched) >= 2:
                    delete_attempts.append(
                        (
                            " AND ".join(["account = %s", *[f"{field} = %s" for field, _ in matched]]),
                            [account, *[value for _, value in matched]],
                        )
                    )
            elif message_id and len(matched) >= 2:
                delete_attempts.append(
                    (
                        " AND ".join(["account = %s", *[f"{field} = %s" for field, _ in matched]]),
                        [account, *[value for _, value in matched]],
                    )
                )

            if data.folder and data.uid:
                if data.uidvalidity and "uidvalidity" in existing_cols:
                    delete_attempts.append(("account = %s AND folder = %s AND uid = %s AND uidvalidity = %s", [account, sanitize(data.folder), sanitize(data.uid), sanitize(data.uidvalidity)]))
                elif not data.uidvalidity:
                    # Legacy clients do not know the mailbox epoch.
                    delete_attempts.append(("account = %s AND folder = %s AND uid = %s", [account, sanitize(data.folder), sanitize(data.uid)]))

            if not message_id and len(matched) >= 2:
                delete_attempts.append(
                    (
                        " AND ".join(["account = %s", *[f"{field} = %s" for field, _ in matched]]),
                        [account, *[value for _, value in matched]],
                    )
                )

            if not delete_attempts:
                raise HTTPException(status_code=422, detail="Need message_id or folder+uid or at least two fallback fields")

            with conn.cursor() as cur:
                deleted_ids: list[int] = []
                for where_sql, values in delete_attempts:
                    cur.execute(f"DELETE FROM {table_name} WHERE {where_sql} RETURNING id", values)
                    deleted_ids.extend(row["id"] for row in cur.fetchall())
            conn.commit()
        invalidate_search_cache()
        return {"success": True, "deleted_count": len(deleted_ids), "deleted_ids": deleted_ids}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /delete-email: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/")
async def root():
    return {
        "status": "online",
        "service": "Memorex Direct-to-Postgres API",
        "version": "3.0.0"
    }

@app.get("/ready")
def readiness(token: str = Depends(verify_token)):
    # Uncached by design. Probe on demand, never on each agent turn.
    try:
        with get_db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
            if not cur.fetchone():
                raise ValueError("vector unavailable")
        if len(get_embedding("readiness")) != EMBEDDING_DIMS:
            raise ValueError("embedding unavailable")
    except Exception as exc:
        raise HTTPException(503, "Memory search unavailable") from exc
    return {"status": "ready"}


@app.get("/health")
async def health():
    return {"status": "healthy"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=3111)
