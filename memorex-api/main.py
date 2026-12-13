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
from pydantic import BaseModel
import psycopg2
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
SAFE_CATEGORY = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
ENRICHMENT_CONTROL_COLUMNS = {
    "enrichment_status": "TEXT",
    "enrichment_claimed_by": "TEXT",
    "enrichment_started_at": "TEXT",
    "enrichment_available_at": "TEXT",
    "enrichment_attempts": "INTEGER DEFAULT 0",
    "enrichment_error": "TEXT",
}
INTERNAL_METADATA_KEYS = [
    "embedding_source_text",
    "embedding_status",
    "embedding_queued_at",
    "embedding_started_at",
    "embedding_finished_at",
    "embedding_available_at",
    "embedding_attempts",
    "embedding_error",
    *ENRICHMENT_CONTROL_COLUMNS.keys(),
]

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = FastAPI(title="Memorex Core API")

EMBED_CHUNK_SIZE = int(os.getenv("EMBED_CHUNK_SIZE", "1500"))
EMBED_CHUNK_OVERLAP = int(os.getenv("EMBED_CHUNK_OVERLAP", "150"))
EMBED_RETRY_MIN_CHUNK = int(os.getenv("EMBED_RETRY_MIN_CHUNK", "256"))
OLLAMA_EMBED_TIMEOUT = int(os.getenv("OLLAMA_EMBED_TIMEOUT", "120"))
ENRICHMENT_LEASE_SECONDS = int(os.getenv("ENRICHMENT_LEASE_SECONDS", "900"))
ENRICHMENT_BACKOFF_BASE_SECONDS = int(os.getenv("ENRICHMENT_BACKOFF_BASE_SECONDS", "60"))
ENRICHMENT_BACKOFF_MAX_SECONDS = int(os.getenv("ENRICHMENT_BACKOFF_MAX_SECONDS", "3600"))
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

def rerank_candidates(query_text: str, candidates: list[Dict[str, Any]], limit: int) -> list[Dict[str, Any]]:
    if not reranker_model or not candidates:
        return candidates[:limit]
    pairs = [(query_text, str(cand.get("document", ""))) for cand in candidates]
    try:
        scores = reranker_model.predict(pairs)
        for cand, score in zip(candidates, scores):
            cand["cross_encoder_score"] = float(score)
        candidates.sort(key=lambda item: item.get("cross_encoder_score", -9999), reverse=True)
    except Exception as e:
        logger.error(f"Error during reranking: {e}")
    return candidates[:limit]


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

                    existing_cols = _ensure_enrichment_columns(cur, table_name)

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
                    if {"needs_enrichment", "enrichment_status", "enrichment_available_at"}.issubset(existing_cols):
                        operational_indexes.append(
                            (
                                f"{table_name}_enrichment_claim_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (LOWER(needs_enrichment), LOWER(enrichment_status), enrichment_available_at, id DESC)",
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
    threading.Thread(target=ensure_vector_indexes, daemon=True).start()

@app.on_event("shutdown")
async def shutdown_db_pool():
    if db_pool:
        db_pool.closeall()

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

class MemoryCreate(BaseModel):
    content: str
    category: str
    metadata: Optional[Dict[str, Any]] = None
    embedding_text: Optional[str] = None
    related_to: Optional[List[str]] = None

class FilterCriteria(BaseModel):
    key: str
    op: str
    value: Any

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

class MemoryUpdate(BaseModel):
    id: str
    category: str
    content: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    embedding_text: Optional[str] = None
    related_to: Optional[List[str]] = None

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

class EnrichmentClaimRequest(BaseModel):
    category: str
    worker_name: str
    limit: int = 50
    lease_seconds: Optional[int] = None
    before_id: Optional[int] = None
    include_inactive: bool = False
    email_strategy: Optional[str] = None
    email_max_chars: int = 1500
    email_require_no_attachments: bool = True

class EnrichmentReleaseRequest(BaseModel):
    category: str
    ids: List[str]
    worker_name: Optional[str] = None
    retry: bool = False
    error: Optional[str] = None
    backoff_base_seconds: Optional[int] = None
    backoff_max_seconds: Optional[int] = None

def table_for(category: str) -> str:
    if not SAFE_CATEGORY.fullmatch(category) or category not in ALLOWED_CATEGORIES:
        raise HTTPException(status_code=422, detail=f"Category is not enabled: {category}")
    return f"memory_{category}"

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

def metadata_projection_for_columns(columns: set[str], alias: str = "t") -> str:
    excluded = {"id", "document", "embedding", *INTERNAL_METADATA_KEYS}
    included = sorted(column for column in columns if column not in excluded)
    if not included:
        return "'{}'::jsonb AS metadata"
    pairs = ", ".join(f"('{column}', to_jsonb({alias}.{column}))" for column in included)
    return (
        "coalesce((SELECT jsonb_object_agg(item.key, item.value) "
        f"FROM (VALUES {pairs}) AS item(key, value) "
        "WHERE item.value <> 'null'::jsonb), '{}'::jsonb) AS metadata"
    )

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

def safe_metadata_key(key: str) -> Optional[str]:
    safe_key = "".join([char for char in key if char.isalnum() or char == "_"]).lower()
    if not safe_key or safe_key in INTERNAL_METADATA_KEYS or safe_key in {"id", "document", "embedding"}:
        return None
    return safe_key

def active_lifecycle_clause(existing_cols: set[str], include_inactive: bool, alias: str = "t") -> Optional[str]:
    if include_inactive or "lifecycle_status" not in existing_cols:
        return None
    return f"({alias}.lifecycle_status IS NULL OR {alias}.lifecycle_status = 'active')"

def build_metadata_where(metadata: Optional[Dict[str, Any]], filters: Optional[List[FilterCriteria]], existing_cols: set[str], alias: str = "t", include_inactive: bool = True, project: Optional[str] = None) -> tuple[str, list[str]]:
    where_clauses = []
    where_vals = []
    if project is not None:
        # Prefer explicit scope over inferred enrichment. Never drop a filter
        # simply because this category has no matching metadata columns.
        fields = [f"NULLIF(btrim({alias}.{key}), '')" for key in
                  ("project", "repo", "repository", "enrichment_project") if key in existing_cols]
        if not fields:
            return "WHERE FALSE", []
        scope = f"lower(coalesce({', '.join(fields)}))"
        if "/" not in project:
            scope = f"regexp_replace({scope}, '^.*/', '')"
        where_clauses.append(f"{scope} = lower(%s)")
        where_vals.append(project)
    if metadata:
        for key, value in metadata.items():
            safe_key = safe_metadata_key(key)
            if safe_key in existing_cols:
                where_clauses.append(f"{alias}.{safe_key} = %s")
                where_vals.append(str(value))
    if filters:
        for f in filters:
            safe_key = safe_metadata_key(f.key)
            if safe_key in existing_cols:
                if f.op == "=":
                    where_clauses.append(f"{alias}.{safe_key} = %s")
                    where_vals.append(str(f.value))
                elif f.op == ">":
                    where_clauses.append(f"{alias}.{safe_key} > %s")
                    where_vals.append(str(f.value))
                elif f.op == ">=":
                    where_clauses.append(f"{alias}.{safe_key} >= %s")
                    where_vals.append(str(f.value))
                elif f.op == "<":
                    where_clauses.append(f"{alias}.{safe_key} < %s")
                    where_vals.append(str(f.value))
                elif f.op == "<=":
                    where_clauses.append(f"{alias}.{safe_key} <= %s")
                    where_vals.append(str(f.value))
                elif f.op == "!=":
                    where_clauses.append(f"{alias}.{safe_key} != %s")
                    where_vals.append(str(f.value))
                elif f.op.lower() in ("in", "contains"):
                    where_clauses.append(f"{alias}.{safe_key} ILIKE %s")
                    where_vals.append(f"%{f.value}%")
    if not include_inactive and EPHEMERAL_RECALL_DAYS and {"retention", "created_at"} <= existing_cols:
        # The backend writes Unix seconds as text. Preserve undated legacy rows.
        where_clauses.append(
            f"({alias}.retention IS DISTINCT FROM 'ephemeral' OR CASE "
            f"WHEN {alias}.created_at ~ '^[0-9]{{1,12}}([.][0-9]+)?$' "
            f"THEN {alias}.created_at::double precision >= extract(epoch from now()) - %s "
            "ELSE TRUE END)"
        )
        where_vals.append(EPHEMERAL_RECALL_DAYS * 86400)
    lifecycle_clause = active_lifecycle_clause(existing_cols, include_inactive, alias=alias)
    if lifecycle_clause:
        where_clauses.append(lifecycle_clause)
    return ("WHERE " + " AND ".join(where_clauses), where_vals) if where_clauses else ("", [])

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

def combine_candidates(category: str, rows: list[Dict[str, Any]], limit: int, recency_decay: Optional[float] = None) -> list[Dict[str, Any]]:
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
        score = (SEARCH_VECTOR_WEIGHT * vector_score(row.get("distance"))) + (
            SEARCH_TEXT_WEIGHT * text_score(row.get("lexical_rank"), max_rank)
        )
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
                        score = score * decay_multiplier
                except Exception:
                    pass
        row["score"] = score
        results.append(row)

    results.sort(key=lambda item: (-float(item.get("score") or 0), float(item["distance"]) if item.get("distance") is not None else math.inf, -float(item.get("lexical_rank") or 0)))
    return results[:limit]

def search_category(cur, category: str, query_text: str, emb_str: str, limit: int, metadata: Optional[Dict[str, Any]], filters: Optional[List[FilterCriteria]] = None, recency_decay: Optional[float] = None, include_inactive: bool = True, project: Optional[str] = None) -> list[Dict[str, Any]]:
    table_name = table_for(category)
    existing_cols, lexical_ready = table_search_metadata(cur, table_name)
    if not existing_cols:
        return []

    where_sql, where_vals = build_metadata_where(metadata, filters, existing_cols, include_inactive=include_inactive, project=project)
    vector_conditions = ["t.embedding IS NOT NULL"]
    if "embedding_status" in existing_cols:
        vector_conditions.append(
            "COALESCE(LOWER(t.embedding_status), '') NOT IN ('pending', 'retry', 'processing')"
        )
    vector_where_sql = (
        f"{where_sql} AND {' AND '.join(vector_conditions)}"
        if where_sql
        else f"WHERE {' AND '.join(vector_conditions)}"
    )
    vector_limit = max(limit * 3, 20)
    lexical_limit = max(limit * SEARCH_LEXICAL_MULTIPLIER, 20)

    vector_query = f"""
        SELECT id, created_at,
               embedding::halfvec({EMBEDDING_DIMS}) <=> CAST(%s AS halfvec({EMBEDDING_DIMS})) AS distance,
               0.0::double precision AS lexical_rank
        FROM {table_name} t
        {vector_where_sql}
        ORDER BY embedding::halfvec({EMBEDDING_DIMS}) <=> CAST(%s AS halfvec({EMBEDDING_DIMS})) ASC
        LIMIT %s
    """
    cur.execute(vector_query, [emb_str] + where_vals + [emb_str, vector_limit])
    rows = list(cur.fetchall())

    if not lexical_ready:
        return combine_candidates(category, rows, limit, recency_decay)

    lexical_tsquery = build_lexical_tsquery(query_text)
    if not lexical_tsquery:
        return combine_candidates(category, rows, limit, recency_decay)

    lexical_query = f"""
        SELECT id, created_at,
               NULL::double precision AS distance,
               ts_rank_cd(to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS})), to_tsquery('simple', %s)) AS lexical_rank
        FROM {table_name} t
        {where_sql}
        {"AND" if where_sql else "WHERE"} to_tsquery('simple', %s) @@ to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS}))
        ORDER BY lexical_rank DESC
        LIMIT %s
    """
    cur.execute("SAVEPOINT lexical_search")
    try:
        cur.execute(f"SET LOCAL statement_timeout = {SEARCH_LEXICAL_TIMEOUT_MS}")
        cur.execute(lexical_query, [lexical_tsquery] + where_vals + [lexical_tsquery, lexical_limit])
        rows.extend(cur.fetchall())
        cur.execute("SET LOCAL statement_timeout = 0")
        cur.execute("RELEASE SAVEPOINT lexical_search")
    except psycopg2.errors.QueryCanceled:
        cur.execute("ROLLBACK TO SAVEPOINT lexical_search")
        cur.execute("RELEASE SAVEPOINT lexical_search")
        logger.warning("Lexical search timed out for category=%s", category)
    return combine_candidates(category, rows, limit, recency_decay)

def hydrate_candidates(candidates: list[Dict[str, Any]]) -> list[Dict[str, Any]]:
    if not candidates:
        return []
    by_category: dict[str, list[Any]] = {}
    for candidate in candidates:
        by_category.setdefault(candidate["category"], []).append(candidate["id"])
    hydrated: dict[tuple[str, str], Dict[str, Any]] = {}
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            for category, ids in by_category.items():
                table_name = table_for(category)
                columns, _ = table_search_metadata(cur, table_name)
                cur.execute(
                    f"SELECT id, left(document, %s) AS document, {metadata_projection_for_columns(columns, 't')} FROM {table_name} t WHERE id = ANY(%s)",
                    (SEARCH_DOCUMENT_MAX_CHARS, ids),
                )
                for row in cur.fetchall():
                    hydrated[(category, str(row["id"]))] = row
    results = []
    for candidate in candidates:
        row = hydrated.get((candidate["category"], str(candidate["id"])))
        if row:
            candidate.pop("created_at", None)
            candidate["document"] = row["document"]
            candidate["metadata"] = row["metadata"]
            results.append(candidate)
    return results

def search_category_parallel(category: str, query_text: str, emb_str: str, limit: int, metadata: Optional[Dict[str, Any]], filters: Optional[List[FilterCriteria]] = None, recency_decay: Optional[float] = None, ef_search: Optional[int] = None, include_inactive: bool = True, project: Optional[str] = None) -> list[Dict[str, Any]]:
    started_at = time.time()
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(f"SET statement_timeout = {SEARCH_TOTAL_BUDGET_MS}")
            if ef_search is not None:
                cur.execute(f"SET hnsw.ef_search = {ef_search}")
            results = search_category(cur, category, query_text, emb_str, limit, metadata, filters, recency_decay, include_inactive=include_inactive, project=project)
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
    **ENRICHMENT_CONTROL_COLUMNS,
}


def _invalidate_schema_cache(table_name: str):
    with schema_cache_lock:
        schema_cache.pop(table_name, None)


def _ensure_table(conn, category: str, metadata: Dict[str, Any]):
    table_name = table_for(category)
    required_cols = set(BASE_TABLE_COLUMNS) | set(CONTROL_COLUMNS.keys())
    for key in (metadata or {}).keys():
        safe_key = safe_metadata_key(key)
        if safe_key:
            required_cols.add(safe_key)

    with schema_cache_lock:
        cached = schema_cache.get(table_name)
    if cached and required_cols.issubset(cached[0]):
        return

    with conn.cursor() as cur:
        # Create table if not exists
        cur.execute(f'''
            CREATE TABLE IF NOT EXISTS {table_name} (
                id SERIAL PRIMARY KEY,
                document TEXT NOT NULL,
                embedding vector({EMBEDDING_DIMS}),
                created_at TEXT,
                updated_at TEXT
            )
        ''')
        
        # Check existing columns
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table_name,))
        existing_cols = {row['column_name'] for row in cur.fetchall()}

        for column_name, column_type in CONTROL_COLUMNS.items():
            if column_name not in existing_cols:
                cur.execute(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_type}")
                existing_cols.add(column_name)
        
        # Add missing columns
        for key in (metadata or {}).keys():
            safe_key = safe_metadata_key(key)
            if safe_key and safe_key not in existing_cols:
                cur.execute(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {safe_key} TEXT")
                existing_cols.add(safe_key)
    conn.commit()
    with schema_cache_lock:
        prior = schema_cache.get(table_name)
        prior_cols = prior[0] if prior else set()
        lexical_ready = prior[1] if prior else False
        schema_cache[table_name] = (set(prior_cols) | set(existing_cols), lexical_ready)

def _ensure_enrichment_columns(cur, table_name: str) -> set[str]:
    existing_cols = set(existing_columns(cur, table_name))
    added = False
    for column_name, column_type in ENRICHMENT_CONTROL_COLUMNS.items():
        if column_name not in existing_cols:
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {column_name} {column_type}")
            existing_cols.add(column_name)
            added = True
    if added:
        with schema_cache_lock:
            schema_cache.pop(table_name, None)
    return existing_cols

def _is_truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"true", "1", "yes"}

def _is_falsy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return not value
    return str(value or "").strip().lower() in {"false", "0", "no"}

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

                    needs_enrichment_requested = _is_truthy_flag(metadata.get("needs_enrichment"))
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
                        "enrichment_status",
                        "enrichment_claimed_by",
                        "enrichment_started_at",
                        "enrichment_available_at",
                        "enrichment_attempts",
                        "enrichment_error",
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
                        "pending" if needs_enrichment_requested else None,
                        None,
                        None,
                        now_str if needs_enrichment_requested else None,
                        0,
                        None,
                    ]

                    for k, v in metadata.items():
                        safe_key = safe_metadata_key(k)
                        if safe_key:
                            cols.append(safe_key)
                            vals.append(sanitize(str(v)))

                    placeholders = ", ".join(["%s"] * len(vals))
                    col_str = ", ".join(cols)

                    with conn.cursor() as cur:
                        cur.execute(
                            f"INSERT INTO {table_name} ({col_str}) VALUES ({placeholders}) RETURNING id",
                            vals
                        )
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
    except Exception as e:
        logger.error(f"Error in /remember: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/search")
def search(data: SearchQuery, token: str = Depends(verify_token)):
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                emb = get_cached_embedding(data.query)
                if not emb:
                    raise Exception("Failed to generate embedding")

                ef_search = data.ef_search or HNSW_EF_SEARCH
                cur.execute(f"SET hnsw.ef_search = {ef_search}")
                emb_str = f"[{','.join(map(str, emb))}]"
                fetch_limit = max(1, min(int(data.limit or 10), 100)) * 2
                results = search_category(
                    cur,
                    data.category,
                    data.query,
                    emb_str,
                    fetch_limit,
                    data.metadata,
                    data.filters,
                    data.recency_decay,
                    include_inactive=data.include_inactive,
                    project=data.project,
                )
                results = hydrate_candidates(results)
                results = rerank_candidates(data.query, results, max(1, min(int(data.limit or 10), 100)))
                    
        return {"success": True, "results": results}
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

        fetch_limit = max(1, min(int(data.limit or 10), 100)) * 2
        per_category_limit = max(fetch_limit * 3, 20)
        ef_search = data.ef_search or HNSW_EF_SEARCH
        started_at = time.time()
        result_limit = max(1, min(int(data.limit or 10), 100))
        cache_key = search_cache_key(data, categories, result_limit)
        cached = get_cached_search(cache_key)
        if cached:
            response = dict(cached)
            response["cache_hit"] = True
            response["latency_ms"] = round((time.time() - started_at) * 1000, 2)
            response.setdefault("partial", False)
            response.setdefault("failed_categories", [])
            response.setdefault("timed_out_categories", [])
            return response
        emb = get_cached_embedding(data.query)
        if not emb:
            raise Exception("Failed to generate embedding")

        sep = ","
        emb_str = f"[{sep.join(map(str, emb))}]"
        combined: list[Dict[str, Any]] = []
        completed_categories: set[str] = set()
        failed_set: set[str] = set()
        worker_count = min(len(categories), max(2, os.cpu_count() or 4))
        executor = ThreadPoolExecutor(max_workers=worker_count)
        futures = {
                executor.submit(
                    search_category_parallel,
                    category,
                    data.query,
                    emb_str,
                    per_category_limit,
                    data.metadata,
                    data.filters,
                    data.recency_decay,
                    ef_search,
                    data.include_inactive,
                    data.project,
                ): category
                for category in categories
        }
        try:
            for future in as_completed(futures, timeout=SEARCH_TOTAL_BUDGET_MS / 1000):
                category = futures[future]
                try:
                    combined.extend(future.result())
                    completed_categories.add(category)
                except Exception as exc:
                    failed_set.add(category)
                    logger.warning("Search failed for category=%s: %s", category, type(exc).__name__)
        except FuturesTimeoutError:
            logger.warning("Search budget exhausted after %d ms", SEARCH_TOTAL_BUDGET_MS)
        finally:
            for future in futures:
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)

        failed_categories = [category for category in categories if category in failed_set]
        timed_out_categories = [
            category
            for category in categories
            if category not in completed_categories and category not in failed_set
        ]
        partial = bool(failed_categories or timed_out_categories)

        combined = combine_candidates("multi", combined, fetch_limit, data.recency_decay)
        combined = hydrate_candidates(combined)
        final_results = rerank_candidates(data.query, combined, result_limit)

        response = {
            "success": True,
            "results": final_results,
            "latency_ms": round((time.time() - started_at) * 1000, 2),
            "cache_hit": False,
            "partial": partial,
            "failed_categories": failed_categories,
            "timed_out_categories": timed_out_categories,
        }
        if not partial:
            put_cached_search(cache_key, response)
        return response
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
    include_empty_body: bool = False,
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

    if include_empty_body:
        if strategy == "off":
            return "", ["FALSE"], []
        if strategy == "large_only":
            where_clauses = ["stripped.body <> ''"]
            if require_no_attachments:
                where_clauses.append(f"(CHAR_LENGTH(stripped.body) > %s OR {has_attachments_sql})")
            else:
                where_clauses.append("CHAR_LENGTH(stripped.body) > %s")
            return EMAIL_STRIPPED_BODY_LATERAL_SQL, where_clauses, [max_chars]
        if strategy == "small_only":
            if require_no_attachments:
                predicate = f"(stripped.body = '' OR (CHAR_LENGTH(stripped.body) <= %s AND {no_attachments_sql}))"
            else:
                predicate = "(stripped.body = '' OR CHAR_LENGTH(stripped.body) <= %s)"
            return EMAIL_STRIPPED_BODY_LATERAL_SQL, [predicate], [max_chars]
        if strategy == "no_attachments":
            return EMAIL_STRIPPED_BODY_LATERAL_SQL, [f"(stripped.body = '' OR {no_attachments_sql})"], []
        # "all", "", and unknown strategies match both empty and non-empty bodies so empty-body emails
        # can be claimed and deterministically completed from headers without LLM calls.
        return "", [], []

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


@app.post("/enrichment/claim")
def claim_enrichment_endpoint(data: EnrichmentClaimRequest, token: str = Depends(verify_token)):
    try:
        worker_name = sanitize(data.worker_name)
        if not worker_name or not worker_name.strip():
            raise HTTPException(status_code=422, detail="worker_name is required")
        worker_name = worker_name.strip()
        limit = max(1, min(int(data.limit or 50), 250))
        lease_seconds = max(1, int(data.lease_seconds if data.lease_seconds is not None else ENRICHMENT_LEASE_SECONDS))
        table_name = table_for(data.category)

        normalized_strategy = normalize_email_strategy(data.email_strategy) if data.category == "emails" else None
        if data.category == "emails" and normalized_strategy == "off":
            return {"success": True, "memories": []}

        now_ts = time.time()
        stale_cutoff = now_ts - lease_seconds
        started_at = str(now_ts)

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (table_name,))
                if not cur.fetchone()["to_regclass"]:
                    return {"success": True, "memories": []}

                existing_cols = _ensure_enrichment_columns(cur, table_name)
                if "needs_enrichment" not in existing_cols:
                    return {"success": True, "memories": []}

                join_sql = ""
                where_clauses = [
                    "LOWER(COALESCE(t.needs_enrichment, 'false')) IN ('true', '1', 'yes')",
                    (
                        "("
                        "COALESCE(LOWER(t.enrichment_status), 'pending') IN ('pending', 'retry') "
                        "OR ("
                        "LOWER(t.enrichment_status) = 'processing' "
                        "AND CAST(COALESCE(NULLIF(t.enrichment_started_at, ''), '0') AS DOUBLE PRECISION) < %s"
                        ")"
                        ")"
                    ),
                    "CAST(COALESCE(NULLIF(t.enrichment_available_at, ''), '0') AS DOUBLE PRECISION) <= %s",
                ]
                where_vals: list[Any] = [stale_cutoff, now_ts]

                lifecycle_clause = active_lifecycle_clause(existing_cols, data.include_inactive, alias="t")
                if lifecycle_clause:
                    where_clauses.append(lifecycle_clause)

                if data.before_id is not None:
                    where_clauses.append("t.id < %s")
                    where_vals.append(int(data.before_id))

                if data.category == "emails" and normalized_strategy is not None:
                    join_sql, strategy_clauses, strategy_vals = build_email_strategy_sql(
                        normalized_strategy,
                        email_max_chars=data.email_max_chars,
                        email_require_no_attachments=data.email_require_no_attachments,
                        include_empty_body=True,
                    )
                    where_clauses.extend(strategy_clauses)
                    where_vals.extend(strategy_vals)

                where_sql = " AND ".join(where_clauses)

                cur.execute(
                    f"""
                    WITH claimed AS (
                        SELECT t.id
                        FROM {table_name} t
                        {join_sql}
                        WHERE {where_sql}
                        ORDER BY t.id DESC
                        FOR UPDATE OF t SKIP LOCKED
                        LIMIT %s
                    )
                    UPDATE {table_name} t
                    SET enrichment_status = 'processing',
                        enrichment_claimed_by = %s,
                        enrichment_started_at = %s,
                        enrichment_error = NULL
                    FROM claimed
                    WHERE t.id = claimed.id
                    RETURNING t.id,
                              t.document,
                              {metadata_projection_for_columns(existing_cols, 't')},
                              COALESCE(t.enrichment_attempts, 0) AS enrichment_attempts
                    """,
                    (*where_vals, limit, worker_name, started_at),
                )
                rows = cur.fetchall()
            conn.commit()

        results = [
            {
                "id": row["id"],
                "document": row["document"],
                "metadata": row["metadata"],
                "enrichment_attempts": int(row.get("enrichment_attempts") or 0),
            }
            for row in rows
        ]
        results.sort(key=lambda item: int(item["id"]), reverse=True)
        return {"success": True, "memories": results}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /enrichment/claim: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/enrichment/release")
def release_enrichment_endpoint(data: EnrichmentReleaseRequest, token: str = Depends(verify_token)):
    try:
        ids = [sanitize(str(item)).strip() for item in (data.ids or []) if sanitize(str(item)).strip()]
        if not ids:
            return {"success": True, "released_count": 0, "released_ids": []}

        worker_name = sanitize(data.worker_name).strip() if data.worker_name else None
        base_backoff = max(1, int(data.backoff_base_seconds if data.backoff_base_seconds is not None else ENRICHMENT_BACKOFF_BASE_SECONDS))
        max_backoff = max(base_backoff, int(data.backoff_max_seconds if data.backoff_max_seconds is not None else ENRICHMENT_BACKOFF_MAX_SECONDS))
        now_ts = time.time()

        with get_db_connection() as conn:
            table_name = table_for(data.category)
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (table_name,))
                if not cur.fetchone()["to_regclass"]:
                    return {"success": True, "released_count": 0, "released_ids": []}

                _ensure_enrichment_columns(cur, table_name)
                placeholders = ", ".join(["%s"] * len(ids))
                owner_clause = ""
                owner_params: list[Any] = []
                if worker_name:
                    owner_clause = " AND (enrichment_claimed_by = %s OR enrichment_claimed_by IS NULL)"
                    owner_params.append(worker_name)

                if data.retry:
                    error_text = (sanitize(data.error) or "Enrichment failed")[:1000]
                    cur.execute(
                        f"""
                        UPDATE {table_name}
                        SET enrichment_status = 'retry',
                            enrichment_claimed_by = NULL,
                            enrichment_started_at = NULL,
                            enrichment_attempts = COALESCE(enrichment_attempts, 0) + 1,
                            enrichment_error = %s,
                            enrichment_available_at = CAST(
                                %s + LEAST(
                                    %s,
                                    %s * POWER(2, LEAST(COALESCE(enrichment_attempts, 0), 20))
                                ) AS TEXT
                            )
                        WHERE id IN ({placeholders}){owner_clause}
                        RETURNING id
                        """,
                        [error_text, now_ts, max_backoff, base_backoff, *ids, *owner_params],
                    )
                else:
                    cur.execute(
                        f"""
                        UPDATE {table_name}
                        SET enrichment_status = CASE
                                WHEN COALESCE(enrichment_attempts, 0) > 0 THEN 'retry'
                                ELSE 'pending'
                            END,
                            enrichment_claimed_by = NULL,
                            enrichment_started_at = NULL,
                            enrichment_available_at = NULL
                        WHERE id IN ({placeholders})
                          AND LOWER(COALESCE(enrichment_status, '')) = 'processing'{owner_clause}
                        RETURNING id
                        """,
                        [*ids, *owner_params],
                    )
                rows = cur.fetchall()
            conn.commit()

        released_ids = [row["id"] for row in rows]
        return {"success": True, "released_count": len(released_ids), "released_ids": released_ids}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /enrichment/release: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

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

                join_sql = ""
                where_clauses: list[str] = []
                where_vals: list[Any] = []

                existing_cols = existing_columns(cur, table_name)
                if needs_enrichment is not None and "needs_enrichment" in existing_cols:
                    where_clauses.append("LOWER(t.needs_enrichment) = LOWER(%s)")
                    where_vals.append(needs_enrichment)
                lifecycle_clause = active_lifecycle_clause(existing_cols, include_inactive, alias="t")
                if lifecycle_clause:
                    where_clauses.append(lifecycle_clause)

                if before_id is not None:
                    where_clauses.append("t.id < %s")
                    where_vals.append(int(before_id))

                if category == "emails" and normalized_strategy is not None:
                    join_sql, strategy_clauses, strategy_vals = build_email_strategy_sql(
                        normalized_strategy,
                        email_max_chars=email_max_chars,
                        email_require_no_attachments=email_require_no_attachments,
                    )
                    where_clauses.extend(strategy_clauses)
                    where_vals.extend(strategy_vals)

                where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

                if before_id is not None:
                    query = f"""SELECT t.id, t.document,
                                 {metadata_projection_for_columns(existing_cols, 't')}
                                 FROM {table_name} t {join_sql} {where_sql} ORDER BY t.id DESC LIMIT %s"""
                    params = where_vals + [limit]
                else:
                    query = f"""SELECT t.id, t.document,
                                 {metadata_projection_for_columns(existing_cols, 't')}
                                 FROM {table_name} t {join_sql} {where_sql} ORDER BY id DESC LIMIT %s OFFSET %s"""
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

                query = f"""SELECT id, document,
                             {metadata_projection_for_columns(columns, 't')}
                             FROM {table_name} t WHERE id = %s LIMIT 1"""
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
        with get_db_connection() as conn:
            table_name = table_for(data.category)
            metadata = data.metadata or {}
            if data.related_to:
                metadata["related_to"] = json.dumps(data.related_to)
            _ensure_table(conn, data.category, metadata)
            
            set_clauses = ["updated_at = %s"]
            set_vals = [str(time.time())]
            needs_embedding_refresh = False
            
            if data.content is not None:
                clean_content = sanitize(data.content)
                set_clauses.append("document = %s")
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
                        "embedding = NULL",
                        "embedding_status = %s",
                        "embedding_source_text = %s",
                        "embedding_queued_at = %s",
                        "embedding_started_at = %s",
                        "embedding_finished_at = %s",
                        "embedding_available_at = %s",
                        "embedding_attempts = %s",
                        "embedding_error = %s",
                    ]
                )
                set_vals.extend(["pending", embedding_source_override, now_str, None, None, now_str, 0, None])
                
            for k, v in metadata.items():
                safe_key = safe_metadata_key(k)
                if safe_key:
                    set_clauses.append(f"{safe_key} = %s")
                    set_vals.append(sanitize(str(v)))

            if "needs_enrichment" in metadata:
                needs_enrichment_val = metadata.get("needs_enrichment")
                if _is_falsy_flag(needs_enrichment_val):
                    set_clauses.extend(
                        [
                            "enrichment_status = %s",
                            "enrichment_claimed_by = %s",
                            "enrichment_started_at = %s",
                            "enrichment_available_at = %s",
                            "enrichment_error = %s",
                        ]
                    )
                    set_vals.extend(["done", None, None, None, None])
                elif _is_truthy_flag(needs_enrichment_val):
                    now_str = str(time.time())
                    set_clauses.extend(
                        [
                            "enrichment_status = %s",
                            "enrichment_claimed_by = %s",
                            "enrichment_started_at = %s",
                            "enrichment_available_at = %s",
                            "enrichment_attempts = %s",
                            "enrichment_error = %s",
                        ]
                    )
                    set_vals.extend(["pending", None, None, now_str, 0, None])
                
            set_vals.append(data.id)
            set_sql = ", ".join(set_clauses)
            
            for attempt in range(2):
                try:
                    with conn.cursor() as cur:
                        cur.execute(f"UPDATE {table_name} SET {set_sql} WHERE id = %s", set_vals)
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

@app.post("/delete")
def delete_item(data: MemoryDelete, token: str = Depends(verify_token)):
    try:
        with get_db_connection() as conn:
            table_name = table_for(data.category)
            with conn.cursor() as cur:
                cur.execute(f"DELETE FROM {table_name} WHERE id = %s", [data.id])
            conn.commit()
        invalidate_search_cache()
        return {"success": True}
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
