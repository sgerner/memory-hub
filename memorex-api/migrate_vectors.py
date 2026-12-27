import asyncio
import inspect
import json
import logging
import os
import math
import random
import re
import secrets
import signal
import threading
import time
import uuid
import weakref
from datetime import datetime, timezone
from typing import List, Optional

import aiohttp
import psycopg2
from psycopg2.extras import RealDictCursor
try:
    import redis
except ImportError:
    redis = None

logger = logging.getLogger(__name__)

print("Async Embedding Worker started.")

POSTGRES_DB = os.getenv("POSTGRES_DB", "agentmemory")
POSTGRES_USER = os.getenv("POSTGRES_USER", "admin")
POSTGRES_PASSWORD = os.environ["POSTGRES_PASSWORD"]
POSTGRES_HOST = os.getenv("POSTGRES_HOST", "memory-db")
POSTGRES_PORT = os.getenv("POSTGRES_PORT", "5432")

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://ollama:11434")
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "qwen3-embedding:4b")
EMBEDDING_PROVIDER = os.getenv("EMBEDDING_PROVIDER", "ollama").strip().lower()
GEMINI_API_KEY = ""
GEMINI_EMBED_MODEL = ""
GEMINI_OUTPUT_DIMENSIONALITY = 2560
VERCEL_API_KEY = ""
VERCEL_MODEL = ""
def _parse_positive_int_env(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return max(minimum, default)
    try:
        return max(minimum, int(raw))
    except ValueError:
        return max(minimum, default)


def _parse_float_env(name: str, default: float, minimum: float = 0.0, maximum: Optional[float] = None) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        value = default
    else:
        try:
            value = float(raw)
        except ValueError:
            value = default
    value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


STATUS_PATH = os.getenv("STATUS_PATH", "/app/status/embedding-worker.json")
PROCESSING_STALE_AFTER_SECONDS = int(os.getenv("EMBEDDING_PROCESSING_TIMEOUT_SECONDS", "900"))
EMBEDDING_MAX_ATTEMPTS = _parse_positive_int_env("EMBEDDING_MAX_ATTEMPTS", 12, minimum=1)
EMBEDDING_BACKOFF_BASE_SECONDS = _parse_float_env("EMBEDDING_BACKOFF_BASE_SECONDS", 30.0, minimum=1.0)
EMBEDDING_BACKOFF_MAX_SECONDS = _parse_float_env(
    "EMBEDDING_BACKOFF_MAX_SECONDS", 3600.0, minimum=EMBEDDING_BACKOFF_BASE_SECONDS
)
EMBEDDING_BACKOFF_JITTER_RATIO = _parse_float_env("EMBEDDING_BACKOFF_JITTER_RATIO", 0.2, minimum=0.0, maximum=1.0)
EMBEDDING_FAILED_COOLDOWN_SECONDS = _parse_float_env("EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0, minimum=60.0)
EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD = _parse_positive_int_env(
    "EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD", 3, minimum=1
)
EMBEDDING_CIRCUIT_BREAKER_RELEASE_DELAY_SECONDS = _parse_float_env(
    "EMBEDDING_CIRCUIT_BREAKER_RELEASE_DELAY_SECONDS", 30.0, minimum=1.0
)
DB_RECONNECT_MAX_ATTEMPTS = _parse_positive_int_env("DB_RECONNECT_MAX_ATTEMPTS", 3, minimum=1)

BATCH_SIZE = int(os.getenv("MIGRATION_BATCH_SIZE", "1000"))
COMMIT_BATCH_SIZE = _parse_positive_int_env("MIGRATION_COMMIT_BATCH_SIZE", 50, minimum=1)
RELEASE_BATCH_SIZE = _parse_positive_int_env("MIGRATION_RELEASE_BATCH_SIZE", 1000, minimum=1)
CONCURRENCY = int(os.getenv("MIGRATION_CONCURRENCY", "1"))
GEMINI_CONCURRENCY = 1
STATUS_UPDATE_EVERY = max(1, int(os.getenv("MIGRATION_STATUS_UPDATE_EVERY", "25")))
EMBED_CHUNK_SIZE = int(os.getenv("EMBED_CHUNK_SIZE", "1500"))
EMBED_CHUNK_OVERLAP = int(os.getenv("EMBED_CHUNK_OVERLAP", "150"))
EMBED_RETRY_MIN_CHUNK = int(os.getenv("EMBED_RETRY_MIN_CHUNK", "256"))
EMBED_BATCH_SIZE = _parse_positive_int_env("EMBED_BATCH_SIZE", 64, minimum=1)
REQUEST_TIMEOUT_SECONDS = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "120"))
_ollama_embed_unsupported_hosts: set[str] = set()
GEMINI_RETRY_SLEEP_SECONDS = 0.0
DB_RETRY_INITIAL_DELAY_SECONDS = float(os.getenv("DB_RETRY_INITIAL_DELAY_SECONDS", "2"))
DB_RETRY_MAX_DELAY_SECONDS = float(os.getenv("DB_RETRY_MAX_DELAY_SECONDS", "30"))
SHUTDOWN_FLUSH_TIMEOUT_SECONDS = _parse_float_env("EMBEDDING_SHUTDOWN_FLUSH_TIMEOUT_SECONDS", 5.0, minimum=0.1)
def _parse_positive_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


REDIS_URL = os.getenv("REDIS_URL", "").strip()
REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS = _parse_positive_float_env(
    "REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS", 0.25
)
REDIS_SOCKET_TIMEOUT_SECONDS = _parse_positive_float_env(
    "REDIS_SOCKET_TIMEOUT_SECONDS", 0.25
)
REDIS_FAILURE_COOLDOWN_SECONDS = _parse_positive_float_env(
    "REDIS_FAILURE_COOLDOWN_SECONDS", 10.0
)
SEARCH_GEN_KEY_PREFIX = "memorex:search:gen:"
SEARCH_GEN_DEBOUNCE_SECONDS = _parse_float_env("SEARCH_GEN_DEBOUNCE_SECONDS", 15.0, minimum=0.0)
DEFAULT_MEMORY_CATEGORIES = "agent,emails,obsidian,documents,code"
SAFE_CATEGORY = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _parse_memory_categories(raw: Optional[str] = None) -> List[str]:
    source = os.getenv("MEMORY_CATEGORIES", DEFAULT_MEMORY_CATEGORIES) if raw is None else raw
    categories: List[str] = []
    seen: set[str] = set()
    for item in str(source).split(","):
        category = item.strip()
        if not category:
            continue
        if not SAFE_CATEGORY.fullmatch(category):
            logger.warning("Skipping invalid category in MEMORY_CATEGORIES: %r", category)
            continue
        if category not in seen:
            seen.add(category)
            categories.append(category)
    if not categories:
        logger.warning("No valid categories configured in MEMORY_CATEGORIES; worker will remain idle.")
    return categories
_redis_cooldown_lock = threading.Lock()
redis_cooldown_until = 0.0
pending_dirty_search_categories: set[str] = set()
_pending_dirty_search_versions: dict[str, int] = {}
_last_search_gen_bump_at: dict[str, float] = {}
_embedding_batch_lock = threading.Lock()
_active_embedding_batches = 0
_embedding_batch_active = threading.Event()


def _enter_embedding_batch() -> None:
    global _active_embedding_batches
    with _embedding_batch_lock:
        _active_embedding_batches += 1
        _embedding_batch_active.set()


def _exit_embedding_batch() -> None:
    global _active_embedding_batches
    with _embedding_batch_lock:
        _active_embedding_batches = max(0, _active_embedding_batches - 1)
        if _active_embedding_batches == 0:
            _embedding_batch_active.clear()


def _create_redis_client(
    url: str = REDIS_URL,
    *,
    connect_timeout: float = REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS,
    socket_timeout: float = REDIS_SOCKET_TIMEOUT_SECONDS,
):
    cleaned_url = (url or "").strip()
    if not redis or not cleaned_url:
        return None
    return redis.Redis.from_url(
        cleaned_url,
        decode_responses=True,
        socket_connect_timeout=connect_timeout,
        socket_timeout=socket_timeout,
        retry_on_timeout=False,
    )


redis_client = _create_redis_client()
INTERNAL_CONTROL_COLUMNS = {
    "embedding_source_text": "TEXT",
    "embedding_status": "TEXT",
    "embedding_queued_at": "TEXT",
    "embedding_started_at": "TEXT",
    "embedding_finished_at": "TEXT",
    "embedding_available_at": "TEXT",
    "embedding_attempts": "INTEGER DEFAULT 0",
    "embedding_error": "TEXT",
}





def utc_now():
    return datetime.now(timezone.utc).isoformat()


_STATUS_WRITE_LOCKS = weakref.WeakKeyDictionary()


def _get_status_write_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _STATUS_WRITE_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _STATUS_WRITE_LOCKS[loop] = lock
    return lock


def save_status(status):
    status_dir = os.path.dirname(STATUS_PATH) or "."
    os.makedirs(status_dir, exist_ok=True)
    temp_path = f"{STATUS_PATH}.{uuid.uuid4().hex}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(status, handle)
        os.replace(temp_path, STATUS_PATH)
    except Exception:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        raise


async def save_status_async(status):
    async with _get_status_write_lock():
        await asyncio.to_thread(save_status, status)


def get_db_connection():
    return psycopg2.connect(
        dbname=POSTGRES_DB,
        user=POSTGRES_USER,
        password=POSTGRES_PASSWORD,
        host=POSTGRES_HOST,
        port=POSTGRES_PORT,
        cursor_factory=RealDictCursor,
    )


async def connect_db_with_retry(max_attempts: Optional[int] = None):
    delay = max(0.5, DB_RETRY_INITIAL_DELAY_SECONDS)
    attempt = 0
    while True:
        try:
            return await asyncio.to_thread(get_db_connection)
        except Exception as exc:
            attempt += 1
            if max_attempts is not None and attempt >= max_attempts:
                print(f"Postgres connection error (attempt {attempt}/{max_attempts}): {exc}. Giving up.")
                raise
            print(f"Postgres connection error (attempt {attempt}): {exc}. Retrying in {delay:.1f}s...")
            await asyncio.sleep(delay)
            delay = min(DB_RETRY_MAX_DELAY_SECONDS, max(delay * 2, 0.5))


async def _reconnect_db(max_attempts: int = DB_RECONNECT_MAX_ATTEMPTS):
    try:
        return await connect_db_with_retry(max_attempts=max_attempts)
    except TypeError:
        # connect_db_with_retry was replaced by a callable without max_attempts.
        last_exc = None
        for _ in range(max(1, max_attempts)):
            try:
                return await connect_db_with_retry()
            except Exception as exc:
                last_exc = exc
        raise last_exc


def _is_connection_error(conn, exc: Exception) -> bool:
    if conn is None or getattr(conn, "closed", 0):
        return True
    conn_error_types = tuple(
        err
        for err in (
            getattr(psycopg2, "OperationalError", None),
            getattr(psycopg2, "InterfaceError", None),
        )
        if isinstance(err, type) and issubclass(err, BaseException)
    )
    if conn_error_types and isinstance(exc, conn_error_types):
        return True
    return False


class _ConnectionHolder:
    """Shared mutable DB connection holder supporting mid-batch reconnection and early abort."""

    def __init__(self, conn):
        self.conn = conn
        self.aborted = False
        self.abort_error = None

    @property
    def closed(self) -> bool:
        return self.conn is None or bool(getattr(self.conn, "closed", 0))

    async def ensure_connected(self):
        if self.aborted:
            raise RuntimeError(f"Database connection aborted: {self.abort_error}")
        if self.closed:
            await self.reconnect()
        return self.conn

    async def reconnect(self):
        old_conn = self.conn
        if old_conn is not None and not getattr(old_conn, "closed", 0):
            try:
                await asyncio.to_thread(old_conn.close)
            except Exception:
                pass
        try:
            self.conn = await _reconnect_db(max_attempts=DB_RECONNECT_MAX_ATTEMPTS)
            return self.conn
        except Exception as exc:
            self.conn = None
            self.aborted = True
            self.abort_error = exc
            raise


def safe_rollback(conn):
    if conn is None or getattr(conn, "closed", 0):
        return
    try:
        conn.rollback()
    except Exception as exc:
        print(f"Rollback error: {exc}")


def _end_idle_read_transaction(conn) -> None:
    if conn is None or getattr(conn, "closed", 0):
        return
    pg_ext = getattr(psycopg2, "extensions", None)
    tx_status = getattr(getattr(conn, "info", None), "transaction_status", None)
    if pg_ext is not None and tx_status == pg_ext.TRANSACTION_STATUS_IDLE:
        return
    safe_rollback(conn)


_TABLE_SCHEMA_CACHE: dict[str, dict[str, bool]] = {}


def _evict_table_schema_cache(table_name: str) -> None:
    _TABLE_SCHEMA_CACHE.pop(table_name, None)


def _clear_table_schema_cache() -> None:
    _TABLE_SCHEMA_CACHE.clear()


def table_has_column(cur, table_name: str, column_name: str) -> bool:
    cur.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name=%s AND column_name=%s",
        (table_name, column_name),
    )
    return cur.fetchone() is not None


def enrichment_filter_sql(cur, table_name: str) -> str:
    entry = _TABLE_SCHEMA_CACHE.get(table_name)
    if entry is not None and "has_needs_enrichment" in entry:
        has_col = entry["has_needs_enrichment"]
    else:
        has_col = table_has_column(cur, table_name, "needs_enrichment")
        if has_col:
            _TABLE_SCHEMA_CACHE.setdefault(table_name, {})["has_needs_enrichment"] = True
    if has_col:
        return "AND (needs_enrichment IS NULL OR LOWER(needs_enrichment) NOT IN ('true', '1', 'yes'))"
    return ""


def ensure_tracking_columns(conn, table_name: str):
    entry = _TABLE_SCHEMA_CACHE.get(table_name)
    if entry and entry.get("tracking_columns_ensured"):
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table_name,))
            existing = {row["column_name"] for row in cur.fetchall()}
            for column_name, column_type in INTERNAL_CONTROL_COLUMNS.items():
                if column_name not in existing:
                    cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")
                    existing.add(column_name)
        conn.commit()
        cache_entry = _TABLE_SCHEMA_CACHE.setdefault(table_name, {})
        cache_entry["tracking_columns_ensured"] = True
        if "needs_enrichment" in existing:
            cache_entry["has_needs_enrichment"] = True
        else:
            cache_entry.pop("has_needs_enrichment", None)
    except Exception:
        _evict_table_schema_cache(table_name)
        safe_rollback(conn)
        raise


def split_embedding_text(text: str, chunk_size: int = EMBED_CHUNK_SIZE, overlap: int = EMBED_CHUNK_OVERLAP) -> List[str]:
    cleaned = str(text).replace("\x00", "").strip()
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

    parsed_vectors: List[List[float]] = []
    for vector in usable:
        try:
            parsed = [float(value) for value in vector]
        except (TypeError, ValueError):
            return []
        if not all(math.isfinite(value) for value in parsed):
            return []
        parsed_vectors.append(parsed)

    if len(parsed_vectors) == 1:
        single = parsed_vectors[0]
        norm = math.sqrt(sum(value * value for value in single))
        if not math.isfinite(norm) or norm <= 0:
            return []
        return single

    width = len(parsed_vectors[0])
    totals = [0.0] * width
    count = 0
    for vector in parsed_vectors:
        if len(vector) != width:
            continue
        for index, value in enumerate(vector):
            totals[index] += value
        count += 1

    if count == 0:
        return []

    averaged = [value / count for value in totals]
    if not all(math.isfinite(value) for value in averaged):
        return []
    norm = math.sqrt(sum(value * value for value in averaged))
    if not math.isfinite(norm) or norm <= 0:
        return []
    normalized = [value / norm for value in averaged]
    if not all(math.isfinite(value) for value in normalized):
        return []
    return normalized


class EmbeddingError(Exception):
    def __init__(
        self,
        message: str,
        *,
        transient: bool,
        cooldown: bool = False,
        status_code: Optional[int] = None,
    ):
        super().__init__(message)
        self.transient = transient
        self.cooldown = cooldown
        self.status_code = status_code


class TransientEmbeddingError(EmbeddingError):
    def __init__(self, message: str, *, status_code: Optional[int] = None):
        super().__init__(message, transient=True, cooldown=False, status_code=status_code)


class PermanentEmbeddingError(EmbeddingError):
    def __init__(self, message: str, *, status_code: Optional[int] = None):
        super().__init__(message, transient=False, cooldown=False, status_code=status_code)


class ProviderClientEmbeddingError(EmbeddingError):
    """Provider-level HTTP 4xx error eligible for cooldown recovery rather than permanent stranding."""

    def __init__(self, message: str, *, status_code: Optional[int] = None):
        super().__init__(message, transient=False, cooldown=True, status_code=status_code)


def _is_provider_4xx_error(error: Optional[EmbeddingError]) -> bool:
    if isinstance(error, ProviderClientEmbeddingError):
        return True
    if isinstance(error, TransientEmbeddingError) and error.status_code is not None:
        return 400 <= error.status_code < 500
    return False


class _BatchCircuitBreaker:
    """Tracks consecutive provider-level 4xx failures within a batch and trips early."""

    def __init__(self, threshold: int):
        self.threshold = max(1, int(threshold))
        self.consecutive_failures = 0
        self.tripped = False
        self.trigger_error: Optional[str] = None
        self.released_count = 0

    def record_success(self) -> None:
        if not self.tripped:
            self.consecutive_failures = 0

    def record_error(self, error: Optional[EmbeddingError]) -> bool:
        if error is None or isinstance(error, PermanentEmbeddingError):
            return self.tripped
        if _is_provider_4xx_error(error):
            self.consecutive_failures += 1
            if self.consecutive_failures >= self.threshold and not self.tripped:
                self.tripped = True
                self.trigger_error = str(error)
        elif not self.tripped:
            self.consecutive_failures = 0
        return self.tripped


def _compute_retry_delay(attempts: int) -> float:
    exponent = max(0, int(attempts) - 1)
    base_delay = min(EMBEDDING_BACKOFF_MAX_SECONDS, EMBEDDING_BACKOFF_BASE_SECONDS * (2 ** exponent))
    if EMBEDDING_BACKOFF_JITTER_RATIO > 0:
        jitter = base_delay * EMBEDDING_BACKOFF_JITTER_RATIO * random.uniform(-1.0, 1.0)
        return max(1.0, base_delay + jitter)
    return max(1.0, base_delay)


def _compute_failed_cooldown_delay() -> float:
    base_delay = max(1.0, float(EMBEDDING_FAILED_COOLDOWN_SECONDS))
    if EMBEDDING_BACKOFF_JITTER_RATIO > 0:
        jitter = base_delay * EMBEDDING_BACKOFF_JITTER_RATIO * random.uniform(-1.0, 1.0)
        return max(1.0, base_delay + jitter)
    return base_delay


def _is_valid_embedding_vector(vector) -> bool:
    return isinstance(vector, list) and bool(vector)


def _clear_ollama_embed_capability_cache() -> None:
    _ollama_embed_unsupported_hosts.clear()


def _ollama_base_url() -> str:
    return OLLAMA_HOST.rstrip("/")


def _is_ollama_embed_endpoint_unsupported(status_code: int, body: str) -> bool:
    if status_code == 405:
        return True
    if status_code == 404:
        lowered = (body or "").lower()
        if "model" in lowered and "not found" in lowered:
            return False
        return True
    return False


def _raise_ollama_http_error(status: int, body: str) -> None:
    print(f"Ollama error {status}: {body}")
    snippet = body.strip()[:200]
    if status in (404, 408, 429) or status >= 500:
        raise TransientEmbeddingError(
            f"Ollama transient error {status}: {snippet}",
            status_code=status,
        )
    if 400 <= status < 500:
        raise ProviderClientEmbeddingError(
            f"Ollama provider client error {status}: {snippet}",
            status_code=status,
        )
    raise TransientEmbeddingError(
        f"Ollama unexpected status {status}: {snippet}",
        status_code=status,
    )


def _split_overflow_chunk_or_raise(chunk: str) -> List[str]:
    if len(chunk) <= EMBED_RETRY_MIN_CHUNK:
        raise PermanentEmbeddingError(
            f"Ollama context length error: unable to shrink chunk of length {len(chunk)}."
        )
    smaller_size = max(1, EMBED_RETRY_MIN_CHUNK, len(chunk) // 2)
    if smaller_size >= len(chunk):
        raise PermanentEmbeddingError(
            f"Ollama context length error: unable to shrink chunk of length {len(chunk)}."
        )
    sub_overlap = min(max(EMBED_CHUNK_OVERLAP // 2, 50), max(0, smaller_size // 2))
    sub_chunks = split_embedding_text(chunk, smaller_size, sub_overlap)
    if not sub_chunks or any(len(sub_chunk) >= len(chunk) for sub_chunk in sub_chunks):
        raise PermanentEmbeddingError(
            f"Ollama context length error: unable to split chunk of length {len(chunk)} smaller."
        )
    return sub_chunks


def _create_http_session():
    session_cls = aiohttp.ClientSession
    kwargs = {}
    try:
        sig = inspect.signature(session_cls)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        accepts_var_kw = True

    connector_cls = getattr(aiohttp, "TCPConnector", None)
    if connector_cls is not None and (accepts_var_kw or "connector" in params):
        kwargs["connector"] = connector_cls(
            limit=max(16, CONCURRENCY * 4),
            limit_per_host=max(8, CONCURRENCY * 2),
            keepalive_timeout=60,
        )
    cookie_jar_cls = getattr(aiohttp, "DummyCookieJar", None)
    if cookie_jar_cls is not None and (accepts_var_kw or "cookie_jar" in params):
        kwargs["cookie_jar"] = cookie_jar_cls()
    return session_cls(**kwargs)


async def _embed_chunk(session, chunk):
    # Embed one chunk via legacy /api/embeddings, splitting smaller on context-length errors.
    # Any failure raises: callers must not average a partial set of chunks.
    host = _ollama_base_url()
    async with session.post(
        f"{host}/api/embeddings",
        json={"model": DEFAULT_MODEL, "prompt": chunk},
        timeout=REQUEST_TIMEOUT_SECONDS,
    ) as response:
        if response.status == 200:
            data = await response.json()
            vector = data.get("embedding") if isinstance(data, dict) else None
            if not isinstance(vector, list) or not vector:
                raise TransientEmbeddingError("Ollama returned an empty or invalid embedding payload.")
            return vector

        body = await response.text()
        if "context length" in body.lower():
            sub_chunks = _split_overflow_chunk_or_raise(chunk)
            nested_vectors = [await _embed_chunk(session, sub_chunk) for sub_chunk in sub_chunks]
            averaged = average_embeddings(nested_vectors)
            if not averaged:
                raise TransientEmbeddingError("Ollama returned an empty embedding for sub-chunks.")
            return averaged

        _raise_ollama_http_error(response.status, body)


async def _embed_chunks_batch(session, chunks: List[str]) -> List[Optional[List[float]]]:
    if not chunks:
        return []

    host = _ollama_base_url()
    if host in _ollama_embed_unsupported_hosts:
        return [await _embed_chunk(session, chunk) for chunk in chunks]

    async with session.post(
        f"{host}/api/embed",
        json={"model": DEFAULT_MODEL, "input": chunks},
        timeout=REQUEST_TIMEOUT_SECONDS,
    ) as response:
        if response.status == 200:
            data = await response.json()
            embeddings = data.get("embeddings") if isinstance(data, dict) else None
            if not isinstance(embeddings, list) or len(embeddings) != len(chunks):
                raise TransientEmbeddingError(
                    "Ollama returned an empty, partial, or invalid batch embedding payload."
                )
            return [vector if _is_valid_embedding_vector(vector) else None for vector in embeddings]

        body = await response.text()
        if _is_ollama_embed_endpoint_unsupported(response.status, body):
            logger.info(
                "Ollama host %s returned HTTP %s on /api/embed; falling back to /api/embeddings.",
                host,
                response.status,
            )
            _ollama_embed_unsupported_hosts.add(host)
            return [await _embed_chunk(session, chunk) for chunk in chunks]

        if "context length" in body.lower():
            if len(chunks) > 1:
                mid = len(chunks) // 2
                left = await _embed_chunks_batch(session, chunks[:mid])
                right = await _embed_chunks_batch(session, chunks[mid:])
                return left + right

            sub_chunks = _split_overflow_chunk_or_raise(chunks[0])
            nested_vectors = await _embed_chunks_batch(session, sub_chunks)
            if any(not _is_valid_embedding_vector(vector) for vector in nested_vectors):
                raise TransientEmbeddingError("Ollama returned an empty embedding for sub-chunks.")
            averaged = average_embeddings(nested_vectors)
            if not averaged:
                raise TransientEmbeddingError("Ollama returned an empty embedding for sub-chunks.")
            return [averaged]

        _raise_ollama_http_error(response.status, body)


async def get_embedding(session, text):
    try:
        chunks = split_embedding_text(text)
        if not chunks:
            raise PermanentEmbeddingError("Empty text; cannot generate embedding.")

        batch_size = max(1, EMBED_BATCH_SIZE)
        vectors = []
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            vectors.extend(await _embed_chunks_batch(session, batch))

        if len(vectors) != len(chunks) or any(not _is_valid_embedding_vector(vector) for vector in vectors):
            raise TransientEmbeddingError("Ollama returned a partial set of chunk embeddings.")

        averaged = average_embeddings(vectors)
        if not averaged:
            raise TransientEmbeddingError("Ollama returned an empty embedding.")
        return averaged
    except EmbeddingError:
        raise
    except Exception as exc:
        print(f"Ollama connection error: {exc}")
        raise TransientEmbeddingError(f"Ollama connection error: {exc}") from exc


_DEFAULT_GET_EMBEDDING = get_embedding


def _pack_rows_for_embedding(rows: List[dict], embed_batch_size: int) -> List[dict]:
    """Pack claimed rows into chunk-bounded groups of at most embed_batch_size chunks.

    Fresh rows (``embedding_attempts <= 1``) are packed together up to
    ``embed_batch_size`` chunks. Retried rows (``embedding_attempts > 1``) are
    emitted in standalone single-row groups so they never share a batch with
    fresh rows or previous siblings.

    Empty-text fresh rows are recorded as zero-length slices ``(row, 0, 0)`` so
    they are routed directly to permanent failure handling without consuming
    chunk budget. Any single fresh row whose chunk count exceeds
    ``embed_batch_size`` flushes the current open group first and runs in its
    own standalone group (sequential ``embed_batch_size`` slices) so normal rows
    are never split across groups.
    """
    batch_size = max(1, int(embed_batch_size))
    groups: List[dict] = []
    isolated_groups: List[dict] = []
    current_chunks: List[str] = []
    current_slices: List[tuple[dict, int, int]] = []

    def _flush_current() -> None:
        nonlocal current_chunks, current_slices
        if current_slices:
            groups.append({"chunks": current_chunks, "row_slices": current_slices})
            current_chunks = []
            current_slices = []

    for row in rows:
        embedding_text = row.get("embedding_source_text") or row.get("document")
        row_chunks = [] if embedding_text is None else split_embedding_text(embedding_text)
        attempts = int(row.get("embedding_attempts") or 0)
        if attempts > 1:
            isolated_groups.append(
                {"chunks": row_chunks, "row_slices": [(row, 0, len(row_chunks))]}
            )
            continue

        if not row_chunks:
            if len(current_slices) >= batch_size:
                _flush_current()
            offset = len(current_chunks)
            current_slices.append((row, offset, offset))
            continue

        if len(row_chunks) > batch_size:
            _flush_current()
            groups.append({"chunks": row_chunks, "row_slices": [(row, 0, len(row_chunks))]})
            continue

        if current_chunks and len(current_chunks) + len(row_chunks) > batch_size:
            _flush_current()

        start = len(current_chunks)
        current_chunks.extend(row_chunks)
        end = len(current_chunks)
        current_slices.append((row, start, end))

    _flush_current()
    return groups + isolated_groups


async def _embed_row_slices(
    session,
    non_empty_slices: List[tuple[dict, int, int]],
    all_chunks: List[str],
    batch_size: int,
    circuit_breaker: Optional[_BatchCircuitBreaker] = None,
) -> List[tuple[dict, Optional[List[float]], Optional[EmbeddingError]]]:
    """Embed contiguous non-empty row slices in bounded _embed_chunks_batch calls.

    If a multi-row group raises PermanentEmbeddingError, bisects the row slices so
    only the offending row fails permanently while healthy sibling rows succeed.
    When HTTP 200 returns a full-length embeddings list containing individual
    empty/invalid vectors, salvages all valid sibling rows and fails only rows
    with empty/invalid chunk vectors.
    Records provider success/failure once per failed or succeeded batch request on
    the circuit breaker.
    """
    if not non_empty_slices:
        return []

    base_offset = non_empty_slices[0][1]
    end_offset = non_empty_slices[-1][2]
    slice_chunks = all_chunks[base_offset:end_offset]
    effective_batch_size = max(1, int(batch_size))

    try:
        vectors: List[Optional[List[float]]] = []
        for start in range(0, len(slice_chunks), effective_batch_size):
            batch = slice_chunks[start : start + effective_batch_size]
            vectors.extend(await _embed_chunks_batch(session, batch))

        if len(vectors) != len(slice_chunks):
            raise TransientEmbeddingError("Ollama returned a partial set of chunk embeddings.")
    except PermanentEmbeddingError as exc:
        if len(non_empty_slices) > 1:
            mid = len(non_empty_slices) // 2
            left = await _embed_row_slices(
                session, non_empty_slices[:mid], all_chunks, effective_batch_size, circuit_breaker
            )
            right = await _embed_row_slices(
                session, non_empty_slices[mid:], all_chunks, effective_batch_size, circuit_breaker
            )
            return left + right
        return [(non_empty_slices[0][0], None, exc)]
    except EmbeddingError as exc:
        if circuit_breaker is not None:
            circuit_breaker.record_error(exc)
        return [(row, None, exc) for row, _, _ in non_empty_slices]
    except Exception as exc:
        print(f"Ollama connection error: {exc}")
        transient_err = TransientEmbeddingError(f"Ollama connection error: {exc}")
        if circuit_breaker is not None:
            circuit_breaker.record_error(transient_err)
        return [(row, None, transient_err) for row, _, _ in non_empty_slices]

    outcomes: List[tuple[dict, Optional[List[float]], Optional[EmbeddingError]]] = []
    any_succeeded = False
    for row, start, end in non_empty_slices:
        row_vectors = vectors[start - base_offset : end - base_offset]
        if any(not _is_valid_embedding_vector(vector) for vector in row_vectors):
            outcomes.append(
                (row, None, TransientEmbeddingError("Ollama returned an empty or invalid embedding."))
            )
            continue
        averaged = average_embeddings(row_vectors)
        if not averaged:
            outcomes.append((row, None, TransientEmbeddingError("Ollama returned an empty embedding.")))
        else:
            any_succeeded = True
            outcomes.append((row, averaged, None))

    if circuit_breaker is not None:
        if any_succeeded:
            circuit_breaker.record_success()
        elif outcomes:
            circuit_breaker.record_error(outcomes[0][2])

    return outcomes


def _new_search_generation_token() -> str:
    return f"{time.time_ns()}-{secrets.token_hex(8)}"


def _category_from_table_name(table_name: str) -> str:
    if table_name.startswith("memory_"):
        return table_name[len("memory_"):]
    return table_name


def _redis_in_cooldown(now: Optional[float] = None) -> bool:
    current = time.monotonic() if now is None else now
    with _redis_cooldown_lock:
        return current < redis_cooldown_until


def _mark_redis_failure_locked(now: Optional[float] = None) -> None:
    global redis_cooldown_until
    current = time.monotonic() if now is None else now
    redis_cooldown_until = max(redis_cooldown_until, current + REDIS_FAILURE_COOLDOWN_SECONDS)


def _mark_redis_failure(now: Optional[float] = None) -> None:
    with _redis_cooldown_lock:
        _mark_redis_failure_locked(now)


def _reset_redis_cooldown() -> None:
    global redis_cooldown_until
    with _redis_cooldown_lock:
        redis_cooldown_until = 0.0
        _last_search_gen_bump_at.clear()


def _normalize_dirty_category(category: Optional[str]) -> Optional[str]:
    if not category:
        return None
    cleaned = str(category).strip()
    if not cleaned or not SAFE_CATEGORY.fullmatch(cleaned):
        return None
    return cleaned


def _mark_dirty_search_categories_locked(categories) -> None:
    for category in categories:
        cleaned = _normalize_dirty_category(category)
        if cleaned:
            pending_dirty_search_categories.add(cleaned)
            _pending_dirty_search_versions[cleaned] = _pending_dirty_search_versions.get(cleaned, 0) + 1


def _has_pending_dirty_search_categories() -> bool:
    with _redis_cooldown_lock:
        return bool(pending_dirty_search_categories)


def _cycle_sleep_seconds(default_sleep: float) -> float:
    if _has_pending_dirty_search_categories():
        return min(float(default_sleep), float(REDIS_FAILURE_COOLDOWN_SECONDS))
    return float(default_sleep)


def flush_pending_dirty_search_categories(
    extra_category: Optional[str] = None,
    *,
    force: bool = False,
) -> bool:
    if not redis_client:
        return False
    cleaned = _normalize_dirty_category(extra_category)
    with _redis_cooldown_lock:
        now = time.monotonic()
        if now < redis_cooldown_until:
            if cleaned:
                _mark_dirty_search_categories_locked([cleaned])
            return False
        pending_snapshot = sorted(pending_dirty_search_categories)
        ordered = list(dict.fromkeys(([cleaned] if cleaned else []) + pending_snapshot))
        if not ordered:
            return True
        to_flush = []
        deferred = []
        for cat in ordered:
            last_bump = _last_search_gen_bump_at.get(cat)
            if (
                force
                or SEARCH_GEN_DEBOUNCE_SECONDS <= 0.0
                or last_bump is None
                or (now - last_bump) >= SEARCH_GEN_DEBOUNCE_SECONDS
            ):
                to_flush.append(cat)
            else:
                deferred.append(cat)
        if deferred:
            _mark_dirty_search_categories_locked(deferred)
        if not to_flush:
            return True
        versions = {cat: _pending_dirty_search_versions.get(cat, 0) for cat in to_flush}

    for idx, category in enumerate(to_flush):
        try:
            redis_client.set(f"{SEARCH_GEN_KEY_PREFIX}{category}", _new_search_generation_token())
        except Exception as exc:
            with _redis_cooldown_lock:
                _mark_redis_failure_locked()
                _mark_dirty_search_categories_locked(to_flush[idx:])
            logger.warning("Redis search cache invalidation failed for category=%s: %s", category, exc)
            return False
        with _redis_cooldown_lock:
            _last_search_gen_bump_at[category] = time.monotonic()
            if _pending_dirty_search_versions.get(category, 0) == versions[category]:
                pending_dirty_search_categories.discard(category)
                _pending_dirty_search_versions.pop(category, None)

    with _redis_cooldown_lock:
        if time.monotonic() < redis_cooldown_until or pending_dirty_search_categories:
            return False
    return True


def invalidate_search_cache_category(category: str) -> None:
    if not redis_client or not category:
        return
    flush_pending_dirty_search_categories(extra_category=category)


def _write_row_embedding(conn, table_name, emb_str, now_str, row_id, started, attempts):
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {table_name}
                SET embedding = %s,
                    embedding_status = 'done',
                    embedding_finished_at = %s,
                    embedding_error = NULL,
                    embedding_available_at = NULL
                WHERE id = %s
                  AND embedding_status = 'processing'
                  AND embedding_started_at = %s
                  AND embedding_attempts = %s
                """,
                (emb_str, now_str, row_id, started, attempts),
            )
            updated = cur.rowcount == 1
        conn.commit()
    except Exception:
        safe_rollback(conn)
        raise
    return updated


def _write_row_embeddings_batch_per_row(conn, table_name, updates):
    updated_count = 0
    failed_rows = []
    with conn.cursor() as cur:
        for idx, update_tuple in enumerate(updates):
            emb_str, now_str, row_id, started, attempts = update_tuple
            savepoint = f"embed_row_{idx}"
            cur.execute(f"SAVEPOINT {savepoint}")
            try:
                cur.execute(
                    f"""
                    UPDATE {table_name}
                    SET embedding = %s,
                        embedding_status = 'done',
                        embedding_finished_at = %s,
                        embedding_error = NULL,
                        embedding_available_at = NULL
                    WHERE id = %s
                      AND embedding_status = 'processing'
                      AND embedding_started_at = %s
                      AND embedding_attempts = %s
                    """,
                    (emb_str, now_str, row_id, started, attempts),
                )
                row_updated = cur.rowcount == 1
                cur.execute(f"RELEASE SAVEPOINT {savepoint}")
                if row_updated:
                    updated_count += 1
            except Exception as exc:
                if _is_connection_error(conn, exc):
                    raise
                cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                cur.execute(f"RELEASE SAVEPOINT {savepoint}")
                failed_rows.append((update_tuple, str(exc)))
    conn.commit()
    return updated_count, failed_rows


def _write_row_embeddings_batch(conn, table_name, updates):
    if not updates:
        return 0, []
    embeddings = []
    finished_ats = []
    row_ids = []
    started_ats = []
    attempts_list = []
    for emb_str, now_str, row_id, started, attempts in updates:
        embeddings.append(emb_str)
        finished_ats.append(now_str)
        row_ids.append(row_id)
        started_ats.append(started)
        attempts_list.append(attempts)

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {table_name} AS t
                SET embedding = v.embedding,
                    embedding_status = 'done',
                    embedding_finished_at = v.embedding_finished_at,
                    embedding_error = NULL,
                    embedding_available_at = NULL
                FROM unnest(
                    %s::vector[],
                    %s::text[],
                    %s::integer[],
                    %s::text[],
                    %s::integer[]
                ) AS v(embedding, embedding_finished_at, id, embedding_started_at, embedding_attempts)
                WHERE t.id = v.id
                  AND t.embedding_status = 'processing'
                  AND t.embedding_started_at = v.embedding_started_at
                  AND t.embedding_attempts = v.embedding_attempts
                """,
                (embeddings, finished_ats, row_ids, started_ats, attempts_list),
            )
            updated_count = max(0, int(cur.rowcount or 0))
        conn.commit()
        return updated_count, []
    except Exception as exc:
        safe_rollback(conn)
        if _is_connection_error(conn, exc):
            raise

    try:
        return _write_row_embeddings_batch_per_row(conn, table_name, updates)
    except Exception:
        safe_rollback(conn)
        raise


class _BatchWriteBuffer:
    """Buffers row embedding writes within a migrate_table batch into bounded transactions."""

    def __init__(self, table_name: str, commit_batch_size: int):
        self.table_name = table_name
        self.commit_batch_size = max(1, int(commit_batch_size))
        self._pending: list[tuple] = []
        self.committed_count = 0
        self.used = False

    async def enqueue(self, conn, db_lock, update_tuple: tuple) -> bool:
        self.used = True
        self._pending.append(update_tuple)
        if len(self._pending) < self.commit_batch_size:
            return True
        chunk = self._pending[: self.commit_batch_size]
        del self._pending[: self.commit_batch_size]
        updated = await self._flush_chunk(conn, db_lock, chunk)
        return updated > 0

    async def flush(self, conn, db_lock) -> int:
        total_updated = 0
        while self._pending:
            if isinstance(conn, _ConnectionHolder) and conn.aborted:
                self._pending.clear()
                break
            chunk = self._pending[: self.commit_batch_size]
            del self._pending[: self.commit_batch_size]
            total_updated += await self._flush_chunk(conn, db_lock, chunk)
        return total_updated

    async def _flush_chunk(self, conn, db_lock, chunk: list[tuple]) -> int:
        if not chunk:
            return 0
        result = await _run_db_update_with_reconnect(
            conn, db_lock, _write_row_embeddings_batch, self.table_name, chunk
        )
        if isinstance(result, bool):
            return 0
        if isinstance(result, tuple):
            updated_raw, failed_rows = result
        else:
            updated_raw, failed_rows = result, []
        updated = int(updated_raw or 0)
        self.committed_count += updated
        for update_tuple, error_message in failed_rows:
            if isinstance(conn, _ConnectionHolder) and conn.aborted:
                break
            _, _, row_id, started, attempts = update_tuple
            attempt_count = int(attempts or 0)
            now = time.time()
            now_str = str(now)
            if attempt_count >= EMBEDDING_MAX_ATTEMPTS:
                next_status = "failed"
                retry_after = str(now + _compute_failed_cooldown_delay())
            else:
                next_status = "retry"
                retry_after = str(now + _compute_retry_delay(attempt_count))
            failure_message = error_message or "DB error writing embedding."
            try:
                await _run_db_update_with_reconnect(
                    conn,
                    db_lock,
                    _update_row_retry,
                    self.table_name,
                    next_status,
                    failure_message,
                    retry_after,
                    now_str,
                    row_id,
                    started,
                    attempts,
                )
            except Exception as exc:
                _evict_table_schema_cache(self.table_name)
                print(f"DB error marking failed row {row_id} in {self.table_name}: {exc}")
        return updated


def _update_row_embedding(conn, table_name, emb_str, now_str, row_id, started, attempts):
    updated = _write_row_embedding(conn, table_name, emb_str, now_str, row_id, started, attempts)
    if updated:
        invalidate_search_cache_category(_category_from_table_name(table_name))
    return updated


def _update_row_retry(conn, table_name, next_status, failure_message, retry_after, now_str, row_id, started, attempts):
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {table_name}
                SET embedding_status = %s,
                    embedding_error = %s,
                    embedding_available_at = %s,
                    embedding_finished_at = %s
                WHERE id = %s
                  AND embedding_status = 'processing'
                  AND embedding_started_at = %s
                  AND embedding_attempts = %s
                """,
                (next_status, failure_message, retry_after, now_str, row_id, started, attempts),
            )
            updated = cur.rowcount == 1
        conn.commit()
        return updated
    except Exception:
        safe_rollback(conn)
        raise


def _release_row_for_retry(
    conn,
    table_name,
    failure_message,
    retry_after,
    now_str,
    row_id,
    started,
    attempts,
    restored_attempts,
):
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE {table_name}
                SET embedding_status = 'retry',
                    embedding_error = %s,
                    embedding_available_at = %s,
                    embedding_finished_at = %s,
                    embedding_attempts = %s
                WHERE id = %s
                  AND embedding_status = 'processing'
                  AND embedding_started_at = %s
                  AND embedding_attempts = %s
                """,
                (failure_message, retry_after, now_str, restored_attempts, row_id, started, attempts),
            )
            updated = cur.rowcount == 1
        conn.commit()
        return updated
    except Exception:
        safe_rollback(conn)
        raise


def _release_rows_for_retry_batch(conn, table_name, releases):
    if not releases:
        return 0
    try:
        updated_count = 0
        with conn.cursor() as cur:
            for (
                failure_message,
                retry_after,
                now_str,
                row_id,
                started,
                attempts,
                restored_attempts,
            ) in releases:
                cur.execute(
                    f"""
                    UPDATE {table_name}
                    SET embedding_status = 'retry',
                        embedding_error = %s,
                        embedding_available_at = %s,
                        embedding_finished_at = %s,
                        embedding_attempts = %s
                    WHERE id = %s
                      AND embedding_status = 'processing'
                      AND embedding_started_at = %s
                      AND embedding_attempts = %s
                    """,
                    (failure_message, retry_after, now_str, restored_attempts, row_id, started, attempts),
                )
                if cur.rowcount == 1:
                    updated_count += 1
        conn.commit()
        return updated_count
    except Exception:
        safe_rollback(conn)
        raise


def _table_exists(conn, table_name: str) -> bool:
    entry = _TABLE_SCHEMA_CACHE.get(table_name)
    if entry and entry.get("exists"):
        return True
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)", (f"public.{table_name}",))
        exists = bool(cur.fetchone()["to_regclass"])
    if exists:
        _TABLE_SCHEMA_CACHE.setdefault(table_name, {})["exists"] = True
    return exists


def _get_enrichment_filter(conn, table_name: str) -> str:
    entry = _TABLE_SCHEMA_CACHE.get(table_name)
    if entry is not None and "has_needs_enrichment" in entry:
        if entry["has_needs_enrichment"]:
            return "AND (needs_enrichment IS NULL OR LOWER(needs_enrichment) NOT IN ('true', '1', 'yes'))"
        return ""
    with conn.cursor() as cur:
        return enrichment_filter_sql(cur, table_name)


_AVAILABLE_DUE_SQL = (
    "(CAST(COALESCE(NULLIF(embedding_available_at, ''), '0') AS DOUBLE PRECISION) "
    "<= EXTRACT(EPOCH FROM NOW()))"
)

_QUEUE_INDEX_PREDICATE_SQL = (
    "(embedding IS NULL OR embedding_status IS NULL OR LOWER(embedding_status) <> 'done')"
)


def _claimable_sql() -> str:
    # Rows eligible for claim once due. Excludes fresh processing leases and
    # permanently failed rows (failed with no cooldown scheduled in
    # embedding_available_at). Shared by count, claim, and remaining-work
    # checks so queue selection cannot drift between them.
    return f"""
    (
        (embedding IS NULL AND (LOWER(embedding_status) IS NULL OR LOWER(embedding_status) NOT IN ('processing', 'failed')))
        OR LOWER(embedding_status) IN ('pending', 'retry')
        OR LOWER(embedding_status) IS NULL
        OR (LOWER(embedding_status) = 'processing' AND CAST(COALESCE(NULLIF(embedding_started_at, ''), '0') AS DOUBLE PRECISION) < EXTRACT(EPOCH FROM NOW()) - {PROCESSING_STALE_AFTER_SECONDS})
        OR (LOWER(embedding_status) = 'failed' AND NULLIF(embedding_available_at, '') IS NOT NULL)
    )
    """


def _count_table_queue(conn, table_name: str, enrichment_filter: str) -> dict[str, int]:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT COUNT(*) as count,
                   COUNT(*) FILTER (
                       WHERE ({_claimable_sql()} OR LOWER(embedding_status) = 'processing')
                   ) AS total_count,
                   COUNT(*) FILTER (
                       WHERE {_claimable_sql()} AND {_AVAILABLE_DUE_SQL}
                   ) AS due_count,
                   COUNT(*) FILTER (
                       WHERE LOWER(embedding_status) = 'failed'
                   ) AS failed_count
            FROM {table_name}
            WHERE {_QUEUE_INDEX_PREDICATE_SQL}
              AND ({_claimable_sql()} OR LOWER(embedding_status) = 'processing' OR LOWER(embedding_status) = 'failed')
            {enrichment_filter}
            """
        )
        row = cur.fetchone() or {}
    if "due_count" in row:
        due_count = int(row.get("due_count", 0) or 0)
        total_count = int(row.get("total_count", due_count) or 0)
        failed_count = int(row.get("failed_count", 0) or 0)
    else:
        due_count = int(row.get("count", 0) or 0)
        total_count = due_count
        failed_count = 0
    return {
        "total_count": total_count,
        "due_count": due_count,
        "failed_count": failed_count,
    }


def _count_todo(conn, table_name: str, enrichment_filter: str) -> int:
    return _count_table_queue(conn, table_name, enrichment_filter)["due_count"]


def _claim_batch(conn, table_name: str, enrichment_filter: str, limit: int, started_at: str):
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH claimed AS (
                    SELECT id, document, embedding_source_text
                    FROM {table_name}
                    WHERE {_QUEUE_INDEX_PREDICATE_SQL}
                      AND {_claimable_sql()} AND {_AVAILABLE_DUE_SQL}
                      {enrichment_filter}
                    ORDER BY id DESC
                    FOR UPDATE SKIP LOCKED
                    LIMIT %s
                )
                UPDATE {table_name} t
                SET embedding_status = 'processing',
                    embedding_started_at = %s,
                    embedding_attempts = COALESCE(embedding_attempts, 0) + 1,
                    embedding_error = NULL
                FROM claimed
                WHERE t.id = claimed.id
                RETURNING t.id,
                          claimed.document,
                          claimed.embedding_source_text,
                          t.embedding_started_at,
                          COALESCE(t.embedding_attempts, 0) AS embedding_attempts
                """,
                (limit, started_at),
            )
            rows = cur.fetchall()
        conn.commit()
        return rows
    except Exception:
        conn.rollback()
        raise


def _check_remaining_work(conn, categories: List[str]):
    any_left = False
    due_left = False
    failed_count = 0
    for category in categories:
        if not isinstance(category, str) or not SAFE_CATEGORY.fullmatch(category):
            logger.warning("Skipping invalid category in _check_remaining_work: %r", category)
            continue
        table_name = f"memory_{category}"
        try:
            if not _table_exists(conn, table_name):
                continue
            with conn.cursor() as cur:
                enrichment_filter = enrichment_filter_sql(cur, table_name)
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) FILTER (
                            WHERE ({_claimable_sql()} OR LOWER(embedding_status) = 'processing')
                        ) AS total_count,
                        COUNT(*) FILTER (
                            WHERE {_claimable_sql()} AND {_AVAILABLE_DUE_SQL}
                        ) AS due_count,
                        COUNT(*) FILTER (
                            WHERE LOWER(embedding_status) = 'failed'
                        ) AS failed_count
                    FROM {table_name}
                    WHERE {_QUEUE_INDEX_PREDICATE_SQL}
                      AND ({_claimable_sql()} OR LOWER(embedding_status) = 'processing' OR LOWER(embedding_status) = 'failed')
                    {enrichment_filter}
                    """
                )
                counts = cur.fetchone()
                if int(counts.get("total_count", 0) or 0) > 0:
                    any_left = True
                if int(counts.get("due_count", 0) or 0) > 0:
                    due_left = True
                failed_count += int(counts.get("failed_count", 0) or 0)
        except Exception as exc:
            _evict_table_schema_cache(table_name)
            print(f"Error checking remaining rows in {table_name}: {exc}")
            safe_rollback(conn)
    return any_left, due_left, failed_count


async def _run_db_update_with_reconnect(conn_or_holder, db_lock, update_fn, *args):
    is_holder = isinstance(conn_or_holder, _ConnectionHolder)
    async with db_lock:
        if not is_holder:
            return await asyncio.to_thread(update_fn, conn_or_holder, *args)

        if conn_or_holder.aborted:
            return False

        active_conn = await conn_or_holder.ensure_connected()
        try:
            return await asyncio.to_thread(update_fn, active_conn, *args)
        except Exception as exc:
            if not _is_connection_error(active_conn, exc):
                raise
            print(f"DB connection dropped during update ({exc}); reconnecting once...")
            active_conn = await conn_or_holder.reconnect()
            return await asyncio.to_thread(update_fn, active_conn, *args)


async def _release_unprocessed_row(
    table_name,
    row,
    conn,
    db_lock,
    circuit_breaker: Optional[_BatchCircuitBreaker] = None,
    *,
    failure_message: Optional[str] = None,
    release_delay_seconds: Optional[float] = None,
) -> bool:
    is_holder = isinstance(conn, _ConnectionHolder)
    if is_holder and conn.aborted:
        return False

    now = time.time()
    now_str = str(now)
    effective_delay = (
        EMBEDDING_CIRCUIT_BREAKER_RELEASE_DELAY_SECONDS
        if release_delay_seconds is None
        else float(release_delay_seconds)
    )
    retry_after = str(now + effective_delay)
    effective_message = (
        failure_message
        if failure_message is not None
        else (circuit_breaker.trigger_error if circuit_breaker is not None else None)
    )
    attempts = row.get("embedding_attempts")
    restored_attempts = max(0, int(attempts or 0) - 1)
    lease = (row["id"], row.get("embedding_started_at"), attempts)
    try:
        updated = await _run_db_update_with_reconnect(
            conn,
            db_lock,
            _release_row_for_retry,
            table_name,
            effective_message,
            retry_after,
            now_str,
            *lease,
            restored_attempts,
        )
        if updated and circuit_breaker is not None:
            circuit_breaker.released_count += 1
        return bool(updated)
    except Exception as exc:
        _evict_table_schema_cache(table_name)
        print(f"DB error releasing row {row.get('id')} in {table_name}: {exc}")
        return False


async def _release_unprocessed_rows(
    table_name,
    rows,
    conn,
    db_lock,
    circuit_breaker: Optional[_BatchCircuitBreaker] = None,
    *,
    failure_message: Optional[str] = None,
    release_delay_seconds: Optional[float] = None,
    chunk_size: Optional[int] = None,
) -> int:
    if not rows:
        return 0
    is_holder = isinstance(conn, _ConnectionHolder)
    if is_holder and conn.aborted:
        return 0

    now = time.time()
    now_str = str(now)
    effective_delay = (
        EMBEDDING_CIRCUIT_BREAKER_RELEASE_DELAY_SECONDS
        if release_delay_seconds is None
        else float(release_delay_seconds)
    )
    retry_after = str(now + effective_delay)
    effective_message = (
        failure_message
        if failure_message is not None
        else (circuit_breaker.trigger_error if circuit_breaker is not None else None)
    )
    effective_chunk_size = max(1, int(RELEASE_BATCH_SIZE if chunk_size is None else chunk_size))

    releases = []
    for row in rows:
        attempts = row.get("embedding_attempts")
        restored_attempts = max(0, int(attempts or 0) - 1)
        releases.append(
            (
                effective_message,
                retry_after,
                now_str,
                row["id"],
                row.get("embedding_started_at"),
                attempts,
                restored_attempts,
            )
        )

    total_released = 0
    for start in range(0, len(releases), effective_chunk_size):
        if is_holder and conn.aborted:
            break
        chunk = releases[start : start + effective_chunk_size]
        try:
            result = await _run_db_update_with_reconnect(
                conn,
                db_lock,
                _release_rows_for_retry_batch,
                table_name,
                chunk,
            )
            released = 0 if isinstance(result, bool) else int(result or 0)
            total_released += released
            if released and circuit_breaker is not None:
                circuit_breaker.released_count += released
        except Exception as exc:
            _evict_table_schema_cache(table_name)
            print(f"DB error bulk-releasing {len(chunk)} row(s) in {table_name}: {exc}")
            break
    return total_released


async def process_row(session, table_name, row, conn, db_lock, circuit_breaker: Optional[_BatchCircuitBreaker] = None):
    is_holder = isinstance(conn, _ConnectionHolder)
    active_breaker = (
        circuit_breaker
        if circuit_breaker is not None
        else (getattr(conn, "circuit_breaker", None) if is_holder else None)
    )
    if is_holder:
        if conn.aborted:
            return False
        if conn.closed:
            try:
                async with db_lock:
                    if conn.aborted:
                        return False
                    await conn.ensure_connected()
            except Exception as exc:
                print(f"DB reconnect failed before processing row {row.get('id')} in {table_name}: {exc}")
                return False

    embedding_text = row.get("embedding_source_text") or row.get("document")
    is_empty_text = embedding_text is None or not split_embedding_text(embedding_text)
    emb = None
    embed_error = None
    if not is_empty_text:
        try:
            emb = await get_embedding(session, embedding_text)
        except EmbeddingError as exc:
            embed_error = exc
        except Exception as exc:
            embed_error = TransientEmbeddingError(f"Ollama connection error: {exc}")

    if active_breaker is not None:
        if emb:
            active_breaker.record_success()
        elif not is_empty_text:
            active_breaker.record_error(embed_error)

    now_str = str(time.time())
    lease = (row["id"], row.get("embedding_started_at"), row.get("embedding_attempts"))
    try:
        if emb:
            emb_str = f"[{','.join(map(str, emb))}]"
            write_buffer = getattr(conn, "write_buffer", None) if is_holder else None
            if write_buffer is not None:
                return await write_buffer.enqueue(conn, db_lock, (emb_str, now_str, *lease))
            updated = await _run_db_update_with_reconnect(
                conn, db_lock, _write_row_embedding, table_name, emb_str, now_str, *lease
            )
            if updated:
                await asyncio.to_thread(
                    invalidate_search_cache_category, _category_from_table_name(table_name)
                )
            return updated

        attempts = int(row.get("embedding_attempts") or 0)
        if is_empty_text:
            next_status = "failed"
            failure_message = "Empty text; cannot generate embedding."
            retry_after = None
        elif isinstance(embed_error, PermanentEmbeddingError):
            next_status = "failed"
            failure_message = str(embed_error)
            retry_after = None
        elif isinstance(embed_error, ProviderClientEmbeddingError) or getattr(embed_error, "cooldown", False):
            next_status = "failed"
            failure_message = str(embed_error)
            retry_after = str(time.time() + _compute_failed_cooldown_delay())
        elif attempts >= EMBEDDING_MAX_ATTEMPTS:
            next_status = "failed"
            failure_message = (
                str(embed_error)
                if embed_error is not None
                else f"Failed to generate embedding after {attempts} attempts."
            )
            retry_after = str(time.time() + _compute_failed_cooldown_delay())
        else:
            next_status = "retry"
            failure_message = str(embed_error) if embed_error is not None else "Failed to generate embedding."
            retry_after = str(time.time() + _compute_retry_delay(attempts))

        await _run_db_update_with_reconnect(
            conn, db_lock, _update_row_retry, table_name, next_status, failure_message, retry_after, now_str, *lease
        )
    except Exception as exc:
        _evict_table_schema_cache(table_name)
        print(f"DB error updating row {row.get('id')} in {table_name}: {exc}")
    return False


_DEFAULT_PROCESS_ROW = process_row


async def _write_row_outcome(
    table_name,
    row,
    conn,
    db_lock,
    *,
    emb: Optional[List[float]],
    embed_error: Optional[EmbeddingError],
    is_empty_text: bool,
    in_multi_row_group: bool = False,
) -> bool:
    is_holder = isinstance(conn, _ConnectionHolder)
    if is_holder and conn.aborted:
        return False

    now_str = str(time.time())
    lease = (row["id"], row.get("embedding_started_at"), row.get("embedding_attempts"))
    try:
        if emb:
            emb_str = f"[{','.join(map(str, emb))}]"
            write_buffer = getattr(conn, "write_buffer", None) if is_holder else None
            if write_buffer is not None:
                return await write_buffer.enqueue(conn, db_lock, (emb_str, now_str, *lease))
            updated = await _run_db_update_with_reconnect(
                conn, db_lock, _write_row_embedding, table_name, emb_str, now_str, *lease
            )
            if updated:
                await asyncio.to_thread(
                    invalidate_search_cache_category, _category_from_table_name(table_name)
                )
            return updated

        attempts = int(row.get("embedding_attempts") or 0)
        if is_empty_text:
            next_status = "failed"
            failure_message = "Empty text; cannot generate embedding."
            retry_after = None
        elif isinstance(embed_error, PermanentEmbeddingError):
            next_status = "failed"
            failure_message = str(embed_error)
            retry_after = None
        elif isinstance(embed_error, ProviderClientEmbeddingError) or getattr(embed_error, "cooldown", False):
            if in_multi_row_group and isinstance(embed_error, ProviderClientEmbeddingError) and attempts <= 1:
                next_status = "retry"
                failure_message = str(embed_error)
                retry_after = str(time.time() + _compute_retry_delay(attempts))
            else:
                next_status = "failed"
                failure_message = str(embed_error)
                retry_after = str(time.time() + _compute_failed_cooldown_delay())
        elif attempts >= EMBEDDING_MAX_ATTEMPTS:
            next_status = "failed"
            failure_message = (
                str(embed_error)
                if embed_error is not None
                else f"Failed to generate embedding after {attempts} attempts."
            )
            retry_after = str(time.time() + _compute_failed_cooldown_delay())
        else:
            next_status = "retry"
            failure_message = str(embed_error) if embed_error is not None else "Failed to generate embedding."
            retry_after = str(time.time() + _compute_retry_delay(attempts))

        await _run_db_update_with_reconnect(
            conn, db_lock, _update_row_retry, table_name, next_status, failure_message, retry_after, now_str, *lease
        )
    except Exception as exc:
        _evict_table_schema_cache(table_name)
        print(f"DB error updating row {row.get('id')} in {table_name}: {exc}")
    return False


async def process_row_group(
    session,
    table_name,
    group: dict,
    conn,
    db_lock,
    circuit_breaker: Optional[_BatchCircuitBreaker] = None,
) -> List[bool]:
    row_slices = group["row_slices"]
    all_chunks = group["chunks"]
    if not row_slices:
        return []

    is_holder = isinstance(conn, _ConnectionHolder)
    active_breaker = (
        circuit_breaker
        if circuit_breaker is not None
        else (getattr(conn, "circuit_breaker", None) if is_holder else None)
    )
    if is_holder:
        if conn.aborted:
            return [False] * len(row_slices)
        if conn.closed:
            try:
                async with db_lock:
                    if conn.aborted:
                        return [False] * len(row_slices)
                    await conn.ensure_connected()
            except Exception as exc:
                print(
                    f"DB reconnect failed before processing row group starting at "
                    f"{row_slices[0][0].get('id')} in {table_name}: {exc}"
                )
                return [False] * len(row_slices)

    non_empty_slices = [(row, start, end) for row, start, end in row_slices if end > start]
    non_empty_outcomes: dict[int, tuple[Optional[List[float]], Optional[EmbeddingError]]] = {}
    if non_empty_slices:
        embedded = await _embed_row_slices(
            session,
            non_empty_slices,
            all_chunks,
            max(1, EMBED_BATCH_SIZE),
            active_breaker,
        )
        for (row, _, _), (_, emb, err) in zip(non_empty_slices, embedded):
            non_empty_outcomes[id(row)] = (emb, err)

    in_multi_row_group = len(non_empty_slices) > 1
    results: List[bool] = []
    for row, start, end in row_slices:
        if is_holder and conn.aborted:
            results.append(False)
            continue
        is_empty_text = end <= start
        if is_empty_text:
            emb, embed_error = None, None
        else:
            emb, embed_error = non_empty_outcomes.get(id(row), (None, None))
        ok = await _write_row_outcome(
            table_name,
            row,
            conn,
            db_lock,
            emb=emb,
            embed_error=embed_error,
            is_empty_text=is_empty_text,
            in_multi_row_group=in_multi_row_group,
        )
        results.append(bool(ok))
    return results


async def migrate_table(category, conn=None, shutdown_event: Optional[asyncio.Event] = None):
    if not isinstance(category, str) or not SAFE_CATEGORY.fullmatch(category):
        logger.warning("Skipping invalid category in migrate_table: %r", category)
        return 0
    table_name = f"memory_{category}"
    active_shutdown_event = (
        shutdown_event
        if shutdown_event is not None
        else (getattr(conn, "shutdown_event", None) if isinstance(conn, _ConnectionHolder) else None)
    )
    if active_shutdown_event is not None and active_shutdown_event.is_set():
        return 0
    print(f"\n--- Processing {table_name} ---")

    owns_conn = conn is None
    passed_holder = isinstance(conn, _ConnectionHolder)
    if owns_conn:
        conn_holder = _ConnectionHolder(await connect_db_with_retry())
    elif passed_holder:
        conn_holder = conn
    else:
        conn_holder = _ConnectionHolder(conn)
    caller_conn = conn_holder.conn
    cycle_queue_states = getattr(conn_holder, "cycle_queue_states", None)
    try:
        await conn_holder.ensure_connected()
        if not await asyncio.to_thread(_table_exists, conn_holder.conn, table_name):
            if cycle_queue_states is not None:
                cycle_queue_states[category] = {
                    "total_count": 0,
                    "due_count": 0,
                    "failed_count": 0,
                    "needs_recheck": False,
                }
            await save_status_async(
                {
                    "service": "embedding-worker",
                    "status": "idle",
                    "current_table": table_name,
                    "items_total": 0,
                    "items_processed": 0,
                    "items_remaining": 0,
                    "updated_at": utc_now(),
                }
            )
            return 0

        await asyncio.to_thread(ensure_tracking_columns, conn_holder.conn, table_name)
        enrichment_filter = await asyncio.to_thread(_get_enrichment_filter, conn_holder.conn, table_name)

        queue_counts = await asyncio.to_thread(_count_table_queue, conn_holder.conn, table_name, enrichment_filter)
        total_todo = queue_counts["due_count"]
        print(f"Found {total_todo} records needing embeddings.")

        if total_todo == 0:
            if cycle_queue_states is not None:
                cycle_queue_states[category] = {
                    "total_count": queue_counts["total_count"],
                    "due_count": 0,
                    "failed_count": queue_counts["failed_count"],
                    "needs_recheck": False,
                }
            await save_status_async(
                {
                    "service": "embedding-worker",
                    "status": "idle",
                    "current_table": table_name,
                    "items_total": 0,
                    "items_processed": 0,
                    "items_remaining": 0,
                    "last_success_at": utc_now(),
                    "updated_at": utc_now(),
                }
            )
            return 0

        if cycle_queue_states is not None:
            cycle_queue_states[category] = {"needs_recheck": True}

        started_at = str(time.time())
        rows = await asyncio.to_thread(
            _claim_batch,
            conn_holder.conn,
            table_name,
            enrichment_filter,
            min(BATCH_SIZE, total_todo),
            started_at,
        )

        if not rows:
            provider_concurrency = CONCURRENCY
            await save_status_async(
                {
                    "service": "embedding-worker",
                    "status": "waiting",
                    "current_table": table_name,
                    "items_total": total_todo,
                    "items_processed": 0,
                    "items_remaining": total_todo,
                    "updated_at": utc_now(),
                    "details": {
                        "batch_size": 0,
                        "concurrency": max(1, provider_concurrency),
                        "completed_in_batch": 0,
                        "successful_in_batch": 0,
                    },
                }
            )
            return 0

        await save_status_async(
            {
                "service": "embedding-worker",
                "status": "running",
                "current_table": table_name,
                "items_total": total_todo,
                "items_processed": total_todo - len(rows),
                "items_remaining": len(rows),
                "updated_at": utc_now(),
                "details": {
                    "batch_size": len(rows),
                    "concurrency": max(1, CONCURRENCY),
                    "completed_in_batch": 0,
                    "successful_in_batch": 0,
                },
            }
        )

        _enter_embedding_batch()
        try:
            async with _create_http_session() as session:
                provider_concurrency = CONCURRENCY
                status_update_every = max(1, STATUS_UPDATE_EVERY)
                print(f"Generating embeddings for batch of {len(rows)} with concurrency {max(1, provider_concurrency)}...")
                semaphore = asyncio.Semaphore(max(1, provider_concurrency))
                status_lock = asyncio.Lock()
                status_write_lock = asyncio.Lock()
                db_lock = asyncio.Lock()
                completed_in_batch = 0
                successful_in_batch = 0
                last_written_completed = 0
                circuit_breaker = _BatchCircuitBreaker(EMBEDDING_BATCH_CIRCUIT_BREAKER_THRESHOLD)
                prev_circuit_breaker = getattr(conn_holder, "circuit_breaker", None)
                conn_holder.circuit_breaker = circuit_breaker
                write_buffer = _BatchWriteBuffer(table_name, COMMIT_BATCH_SIZE)
                prev_write_buffer = getattr(conn_holder, "write_buffer", None)
                conn_holder.write_buffer = write_buffer
                shutdown_unprocessed_rows: list[dict] = []
                circuit_breaker_unprocessed_rows: list[dict] = []

                async def _record_progress_and_snapshot(completed_delta: int, successful_delta: int) -> None:
                    nonlocal completed_in_batch, successful_in_batch, last_written_completed
                    snapshot = None
                    snapshot_completed = 0
                    snapshot_successful = 0
                    should_snapshot = False
                    is_final_row = False
                    shutting_down = active_shutdown_event is not None and active_shutdown_event.is_set()
                    async with status_lock:
                        prev_completed = completed_in_batch
                        completed_in_batch += completed_delta
                        if successful_delta:
                            successful_in_batch += successful_delta
                        crossed_boundary = (
                            (completed_in_batch // status_update_every) > (prev_completed // status_update_every)
                        )
                        if (
                            not circuit_breaker.tripped
                            and not shutting_down
                            and (crossed_boundary or completed_in_batch == len(rows))
                        ):
                            should_snapshot = True
                            is_final_row = completed_in_batch == len(rows)
                            snapshot_completed = completed_in_batch
                            snapshot_successful = successful_in_batch

                    if is_final_row and not conn_holder.aborted:
                        try:
                            await write_buffer.flush(conn_holder, db_lock)
                        except Exception as exc:
                            _evict_table_schema_cache(table_name)
                            print(f"DB error flushing batch in {table_name}: {exc}")
                        if write_buffer.used:
                            snapshot_successful = write_buffer.committed_count

                    if should_snapshot:
                        now_iso = utc_now()
                        snapshot = {
                            "service": "embedding-worker",
                            "status": "running",
                            "current_table": table_name,
                            "items_total": total_todo,
                            "items_processed": (total_todo - len(rows)) + snapshot_successful,
                            "items_remaining": max(0, len(rows) - snapshot_successful),
                            "last_success_at": now_iso if snapshot_successful else None,
                            "updated_at": now_iso,
                            "details": {
                                "batch_size": len(rows),
                                "concurrency": max(1, provider_concurrency),
                                "completed_in_batch": snapshot_completed,
                                "successful_in_batch": snapshot_successful,
                            },
                        }

                    if snapshot is not None:
                        async with status_write_lock:
                            if snapshot_completed > last_written_completed:
                                await save_status_async(snapshot)
                                last_written_completed = snapshot_completed

                async def throttled_process(row):
                    async with semaphore:
                        if conn_holder.aborted:
                            return False
                        if active_shutdown_event is not None and active_shutdown_event.is_set():
                            shutdown_unprocessed_rows.append(row)
                            return False
                        if circuit_breaker.tripped:
                            circuit_breaker_unprocessed_rows.append(row)
                            return False
                        result = await process_row(session, table_name, row, conn_holder, db_lock)

                    await _record_progress_and_snapshot(1, 1 if result is True else 0)
                    return result

                async def throttled_process_group(group):
                    group_rows = [row for row, _, _ in group["row_slices"]]
                    async with semaphore:
                        if conn_holder.aborted:
                            return [False] * len(group_rows)
                        if active_shutdown_event is not None and active_shutdown_event.is_set():
                            shutdown_unprocessed_rows.extend(group_rows)
                            return [False] * len(group_rows)
                        if circuit_breaker.tripped:
                            circuit_breaker_unprocessed_rows.extend(group_rows)
                            return [False] * len(group_rows)
                        group_results = await process_row_group(
                            session, table_name, group, conn_holder, db_lock, circuit_breaker
                        )

                    group_success = sum(1 for item in group_results if item is True)
                    await _record_progress_and_snapshot(len(group_rows), group_success)
                    return group_results

                async def _flush_buffer_and_invalidate():
                    try:
                        await write_buffer.flush(conn_holder, db_lock)
                    except Exception as exc:
                        _evict_table_schema_cache(table_name)
                        print(f"DB error flushing remaining batch in {table_name}: {exc}")
                    if write_buffer.committed_count > 0:
                        try:
                            await asyncio.to_thread(
                                invalidate_search_cache_category, _category_from_table_name(table_name)
                            )
                        except Exception as exc:
                            print(f"Error invalidating search cache for {table_name}: {exc}")

                async def _flush_and_release_unprocessed():
                    await _flush_buffer_and_invalidate()
                    if shutdown_unprocessed_rows:
                        await _release_unprocessed_rows(
                            table_name,
                            shutdown_unprocessed_rows,
                            conn_holder,
                            db_lock,
                            None,
                            failure_message="Worker shutdown requested",
                            release_delay_seconds=0.0,
                        )
                    if circuit_breaker_unprocessed_rows:
                        await _release_unprocessed_rows(
                            table_name,
                            circuit_breaker_unprocessed_rows,
                            conn_holder,
                            db_lock,
                            circuit_breaker,
                        )

                use_cross_row_batching = (
                    EMBED_BATCH_SIZE > 1
                    and get_embedding is _DEFAULT_GET_EMBEDDING
                    and process_row is _DEFAULT_PROCESS_ROW
                )

                try:
                    if use_cross_row_batching:
                        packed_groups = _pack_rows_for_embedding(rows, EMBED_BATCH_SIZE)
                        tasks = [throttled_process_group(group) for group in packed_groups]
                    else:
                        tasks = [throttled_process(row) for row in rows]
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    conn_holder.circuit_breaker = prev_circuit_breaker
                    conn_holder.write_buffer = prev_write_buffer
                    flush_task = asyncio.create_task(_flush_and_release_unprocessed())
                    try:
                        await asyncio.wait_for(
                            asyncio.shield(flush_task),
                            timeout=SHUTDOWN_FLUSH_TIMEOUT_SECONDS,
                        )
                    except asyncio.TimeoutError:
                        flush_task.cancel()
                        try:
                            await flush_task
                        except BaseException:
                            pass
                        print(
                            f"Timed out flushing buffered embeddings in {table_name} "
                            f"after {SHUTDOWN_FLUSH_TIMEOUT_SECONDS}s."
                        )
                    except asyncio.CancelledError:
                        try:
                            await asyncio.wait_for(flush_task, timeout=SHUTDOWN_FLUSH_TIMEOUT_SECONDS)
                        except BaseException:
                            if not flush_task.done():
                                flush_task.cancel()
                        raise
        finally:
            _exit_embedding_batch()

        for result in results:
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                print(f"Row processing error in {table_name}: {result}")

        success_count = (
            write_buffer.committed_count
            if write_buffer.used
            else sum(
                sum(1 for item in result if item is True)
                if isinstance(result, list)
                else (1 if result is True else 0)
                for result in results
            )
        )
        if conn_holder.aborted:
            print(
                f"Batch aborted early due to database disconnection in {table_name}. "
                f"Success: {success_count}/{len(rows)}"
            )
            await save_status_async(
                {
                    "service": "embedding-worker",
                    "status": "error",
                    "current_table": table_name,
                    "items_total": total_todo,
                    "items_processed": total_todo - len(rows) + success_count,
                    "items_remaining": max(0, total_todo - (total_todo - len(rows) + success_count)),
                    "last_error": str(conn_holder.abort_error),
                    "updated_at": utc_now(),
                    "details": {
                        "batch_size": len(rows),
                        "concurrency": max(1, provider_concurrency),
                        "aborted": True,
                    },
                }
            )
            return success_count

        if circuit_breaker.tripped:
            print(
                f"Batch circuit breaker tripped in {table_name} after "
                f"{circuit_breaker.consecutive_failures} consecutive provider 4xx failure(s): "
                f"{circuit_breaker.trigger_error}. Success: {success_count}/{len(rows)}, "
                f"released: {circuit_breaker.released_count}"
            )
            await save_status_async(
                {
                    "service": "embedding-worker",
                    "status": "degraded",
                    "current_table": table_name,
                    "items_total": total_todo,
                    "items_processed": total_todo - len(rows) + success_count,
                    "items_remaining": max(0, total_todo - (total_todo - len(rows) + success_count)),
                    "last_success_at": utc_now() if success_count else None,
                    "last_error": circuit_breaker.trigger_error,
                    "updated_at": utc_now(),
                    "details": {
                        "batch_size": len(rows),
                        "concurrency": max(1, provider_concurrency),
                        "circuit_breaker_tripped": True,
                        "consecutive_provider_4xx_failures": circuit_breaker.consecutive_failures,
                        "released_in_batch": circuit_breaker.released_count,
                    },
                }
            )
            return success_count

        print(f"Batch complete. Success: {success_count}/{len(rows)}")
        await save_status_async(
            {
                "service": "embedding-worker",
                "status": "running",
                "current_table": table_name,
                "items_total": total_todo,
                "items_processed": total_todo - len(rows) + success_count,
                "items_remaining": max(0, total_todo - (total_todo - len(rows) + success_count)),
                "last_success_at": utc_now() if success_count else None,
                "updated_at": utc_now(),
                "details": {
                    "batch_size": len(rows),
                    "concurrency": max(1, provider_concurrency),
                },
            }
        )
        return success_count

    except Exception as exc:
        if cycle_queue_states is not None:
            cycle_queue_states[category] = {"needs_recheck": True}
        _evict_table_schema_cache(table_name)
        await asyncio.to_thread(safe_rollback, conn_holder.conn)
        print(f"Error in table {table_name}: {exc}")
        await save_status_async(
            {
                "service": "embedding-worker",
                "status": "error",
                "current_table": table_name,
                "last_error": str(exc),
                "updated_at": utc_now(),
            }
        )
        return 0
    finally:
        if conn_holder.conn is not None and (
            owns_conn or (not passed_holder and conn_holder.conn is not caller_conn)
        ):
            try:
                await asyncio.to_thread(conn_holder.conn.close)
            except Exception:
                pass


async def _sleep_or_shutdown(seconds: float, shutdown_event: asyncio.Event) -> None:
    if shutdown_event.is_set():
        return
    sleep_task = asyncio.create_task(asyncio.sleep(seconds))
    wait_task = asyncio.create_task(shutdown_event.wait())
    done, pending = await asyncio.wait(
        {sleep_task, wait_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    for task in pending:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    if sleep_task in done:
        sleep_task.result()


async def _warm_if_unloaded(session):
    base = _ollama_base_url()
    async with session.get(base + "/api/ps", timeout=4) as response:
        response.raise_for_status()
        models = (await response.json())["models"]
    if any(m.get("name") in {DEFAULT_MODEL, DEFAULT_MODEL + ":latest"} for m in models):
        return
    # Exercise both short and batched GPU kernels before real queries arrive.
    async with session.post(base + "/api/embed", timeout=240, json={
        "model": DEFAULT_MODEL, "input": ["ready", "warm up " * 32],
    }) as response:
        response.raise_for_status()
        await response.read()


async def _keep_model_warm():
    async with aiohttp.ClientSession() as session:
        while True:
            if not _embedding_batch_active.is_set():
                try:
                    await _warm_if_unloaded(session)
                except Exception as exc:
                    logging.warning("Embedding warm-up unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(30)


async def main(shutdown_event: Optional[asyncio.Event] = None):
    shutdown_event = shutdown_event if shutdown_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()
    warmup = None
    if EMBEDDING_PROVIDER == "ollama" and os.getenv("OLLAMA_WARMUP") == "1":
        warmup = asyncio.create_task(_keep_model_warm())
    installed_signals = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown_event.set)
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError, ValueError):
            pass

    conn_holder: Optional[_ConnectionHolder] = None
    try:
        while not shutdown_event.is_set():
            categories = _parse_memory_categories()
            total_processed = 0

            await save_status_async(
                {
                    "service": "embedding-worker",
                    "status": "running",
                    "current_table": None,
                    "items_total": None,
                    "items_processed": total_processed,
                    "items_remaining": None,
                    "updated_at": utc_now(),
                }
            )

            if conn_holder is None or conn_holder.aborted or conn_holder.closed:
                if conn_holder is not None and conn_holder.conn is not None:
                    try:
                        await asyncio.to_thread(conn_holder.conn.close)
                    except Exception:
                        pass
                conn_holder = _ConnectionHolder(await connect_db_with_retry())
            conn_holder.shutdown_event = shutdown_event
            cycle_queue_states: dict[str, dict[str, object]] = {}
            conn_holder.cycle_queue_states = cycle_queue_states
            any_left = False
            due_left = False
            failed_count = 0
            for category in categories:
                if shutdown_event.is_set():
                    break
                total_processed += await migrate_table(category, conn=conn_holder)

            if not shutdown_event.is_set():
                categories_to_recheck = []
                for category in categories:
                    state = cycle_queue_states.get(category)
                    if state is None or state.get("needs_recheck", True):
                        categories_to_recheck.append(category)
                        continue
                    if int(state.get("total_count", 0) or 0) > 0:
                        any_left = True
                    if int(state.get("due_count", 0) or 0) > 0:
                        due_left = True
                    failed_count += int(state.get("failed_count", 0) or 0)

                if categories_to_recheck:
                    try:
                        check_conn = await conn_holder.ensure_connected()
                    except Exception:
                        conn_holder = _ConnectionHolder(await connect_db_with_retry())
                        conn_holder.shutdown_event = shutdown_event
                        conn_holder.cycle_queue_states = cycle_queue_states
                        check_conn = conn_holder.conn
                    recheck_any_left, recheck_due_left, recheck_failed_count = await asyncio.to_thread(
                        _check_remaining_work, check_conn, categories_to_recheck
                    )
                    any_left = any_left or recheck_any_left
                    due_left = due_left or recheck_due_left
                    failed_count += recheck_failed_count

            if conn_holder is not None and not conn_holder.closed:
                await asyncio.to_thread(_end_idle_read_transaction, conn_holder.conn)

            await asyncio.to_thread(
                flush_pending_dirty_search_categories,
                force=(shutdown_event.is_set() or not due_left),
            )
            if shutdown_event.is_set():
                print("Shutdown signal received; exiting cleanly.")
                break

            if not any_left:
                finished_at = utc_now()
                if failed_count > 0:
                    print(f"No pending items due; {failed_count} failed item(s) remain. Reporting degraded status...")
                    await save_status_async(
                        {
                            "service": "embedding-worker",
                            "status": "degraded",
                            "current_table": None,
                            "items_processed": total_processed,
                            "items_remaining": 0,
                            "last_success_at": finished_at,
                            "updated_at": finished_at,
                            "details": {
                                "failed_items": failed_count,
                            },
                        }
                    )
                else:
                    print("No more items to migrate. Waiting for new items...")
                    await save_status_async(
                        {
                            "service": "embedding-worker",
                            "status": "idle",
                            "current_table": None,
                            "items_processed": total_processed,
                            "items_remaining": 0,
                            "last_success_at": finished_at,
                            "updated_at": finished_at,
                        }
                    )
                await _sleep_or_shutdown(_cycle_sleep_seconds(60), shutdown_event)
                continue

            sleep_seconds = _cycle_sleep_seconds(5 if due_left else 30)
            print(f"Completed a cycle. Starting next batch in {sleep_seconds}s...")
            status_payload = {
                "service": "embedding-worker",
                "status": "degraded" if (not due_left and failed_count > 0) else "running",
                "current_table": None,
                "items_processed": total_processed,
                "items_remaining": None,
                "updated_at": utc_now(),
            }
            if failed_count > 0:
                status_payload["details"] = {"failed_items": failed_count}
            await save_status_async(status_payload)
            await _sleep_or_shutdown(sleep_seconds, shutdown_event)
    finally:
        if conn_holder is not None and conn_holder.conn is not None:
            try:
                await asyncio.to_thread(conn_holder.conn.close)
            except Exception:
                pass
        if warmup is not None:
            warmup.cancel()
            await asyncio.gather(warmup, return_exceptions=True)
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass


if __name__ == "__main__":
    asyncio.run(main())
