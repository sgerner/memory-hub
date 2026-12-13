import asyncio
import json
import os
import math
import time
import uuid
import weakref
from datetime import datetime, timezone
from typing import List

import aiohttp
import psycopg2
from psycopg2.extras import RealDictCursor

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
STATUS_PATH = os.getenv("STATUS_PATH", "/app/status/embedding-worker.json")
PROCESSING_STALE_AFTER_SECONDS = int(os.getenv("EMBEDDING_PROCESSING_TIMEOUT_SECONDS", "900"))
EMBEDDING_MAX_ATTEMPTS = max(1, int(os.getenv("EMBEDDING_MAX_ATTEMPTS", "5")))

BATCH_SIZE = int(os.getenv("MIGRATION_BATCH_SIZE", "1000"))
CONCURRENCY = int(os.getenv("MIGRATION_CONCURRENCY", "1"))
GEMINI_CONCURRENCY = 1
STATUS_UPDATE_EVERY = max(1, int(os.getenv("MIGRATION_STATUS_UPDATE_EVERY", "25")))
EMBED_CHUNK_SIZE = int(os.getenv("EMBED_CHUNK_SIZE", "1500"))
EMBED_CHUNK_OVERLAP = int(os.getenv("EMBED_CHUNK_OVERLAP", "150"))
EMBED_RETRY_MIN_CHUNK = int(os.getenv("EMBED_RETRY_MIN_CHUNK", "256"))
REQUEST_TIMEOUT_SECONDS = int(os.getenv("REQUEST_TIMEOUT_SECONDS", "120"))
GEMINI_RETRY_SLEEP_SECONDS = 0.0
DB_RETRY_INITIAL_DELAY_SECONDS = float(os.getenv("DB_RETRY_INITIAL_DELAY_SECONDS", "2"))
DB_RETRY_MAX_DELAY_SECONDS = float(os.getenv("DB_RETRY_MAX_DELAY_SECONDS", "30"))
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


async def connect_db_with_retry():
    delay = max(0.5, DB_RETRY_INITIAL_DELAY_SECONDS)
    attempt = 0
    while True:
        try:
            return await asyncio.to_thread(get_db_connection)
        except Exception as exc:
            attempt += 1
            print(f"Postgres connection error (attempt {attempt}): {exc}. Retrying in {delay:.1f}s...")
            await asyncio.sleep(delay)
            delay = min(DB_RETRY_MAX_DELAY_SECONDS, max(delay * 2, 0.5))


def safe_rollback(conn):
    if conn is None or getattr(conn, "closed", 0):
        return
    try:
        conn.rollback()
    except Exception as exc:
        print(f"Rollback error: {exc}")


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
        _TABLE_SCHEMA_CACHE.setdefault(table_name, {})["has_needs_enrichment"] = has_col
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
        cache_entry["has_needs_enrichment"] = "needs_enrichment" in existing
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


async def get_embedding(session, text):
    try:
        chunks = split_embedding_text(text)
        if not chunks:
            return None

        vectors = []
        for chunk in chunks:
            async with session.post(
                f"{OLLAMA_HOST}/api/embeddings",
                json={"model": DEFAULT_MODEL, "prompt": chunk},
                timeout=REQUEST_TIMEOUT_SECONDS,
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    vector = data.get("embedding", [])
                    if vector:
                        vectors.append(vector)
                    continue

                body = await response.text()
                if "context length" in body.lower() and len(chunk) > EMBED_RETRY_MIN_CHUNK:
                    smaller_size = max(EMBED_RETRY_MIN_CHUNK, len(chunk) // 2)
                    nested_vectors = []
                    for sub_chunk in split_embedding_text(
                        chunk,
                        smaller_size,
                        max(EMBED_CHUNK_OVERLAP // 2, 50),
                    ):
                        sub_vector = await get_embedding(session, sub_chunk)
                        if sub_vector:
                            nested_vectors.append(sub_vector)
                    return average_embeddings(nested_vectors)

                print(f"Ollama error {response.status}: {body}")
                return None

        return average_embeddings(vectors)
    except Exception as exc:
        print(f"Ollama connection error: {exc}")
        return None


def _update_row_embedding(conn, table_name, emb_str, now_str, row_id, started, attempts):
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
        return updated
    except Exception:
        safe_rollback(conn)
        raise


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


def _count_todo(conn, table_name: str, enrichment_filter: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT COUNT(*) as count
            FROM {table_name}
            WHERE (
                (
                    embedding IS NULL
                    AND (
                        LOWER(embedding_status) IS NULL
                        OR LOWER(embedding_status) NOT IN ('processing', 'failed')
                    )
                )
                OR LOWER(embedding_status) IN ('pending', 'retry')
                OR LOWER(embedding_status) IS NULL
                OR (
                    LOWER(embedding_status) = 'processing'
                    AND CAST(COALESCE(NULLIF(embedding_started_at, ''), '0') AS DOUBLE PRECISION) < EXTRACT(EPOCH FROM NOW()) - {PROCESSING_STALE_AFTER_SECONDS}
                )
            )
            {enrichment_filter}
            """
        )
        return cur.fetchone()["count"]


def _claim_batch(conn, table_name: str, enrichment_filter: str, limit: int, started_at: str):
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH claimed AS (
                    SELECT id, document, embedding_source_text
                    FROM {table_name}
                    WHERE (
                        (
                            embedding IS NULL
                            AND (
                                LOWER(embedding_status) IS NULL
                                OR LOWER(embedding_status) NOT IN ('processing', 'failed')
                            )
                        )
                        OR LOWER(embedding_status) IN ('pending', 'retry')
                        OR LOWER(embedding_status) IS NULL
                        OR (
                            LOWER(embedding_status) = 'processing'
                            AND CAST(COALESCE(NULLIF(embedding_started_at, ''), '0') AS DOUBLE PRECISION) < EXTRACT(EPOCH FROM NOW()) - {PROCESSING_STALE_AFTER_SECONDS}
                        )
                    )
                      AND CAST(COALESCE(NULLIF(embedding_available_at, ''), '0') AS DOUBLE PRECISION) <= EXTRACT(EPOCH FROM NOW())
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
    for category in categories:
        table_name = f"memory_{category}"
        try:
            if not _table_exists(conn, table_name):
                continue
            with conn.cursor() as cur:
                enrichment_filter = enrichment_filter_sql(cur, table_name)
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_count,
                        COUNT(*) FILTER (
                        WHERE (
                            (LOWER(embedding_status) IS NULL OR LOWER(embedding_status) <> 'processing')
                            AND CAST(COALESCE(NULLIF(embedding_available_at, ''), '0') AS DOUBLE PRECISION) <= EXTRACT(EPOCH FROM NOW())
                        )
                           OR (
                               LOWER(embedding_status) = 'processing'
                               AND CAST(COALESCE(NULLIF(embedding_started_at, ''), '0') AS DOUBLE PRECISION) < EXTRACT(EPOCH FROM NOW()) - {PROCESSING_STALE_AFTER_SECONDS}
                           )
                    ) AS due_count
                    FROM {table_name}
                    WHERE (
                        (
                            embedding IS NULL
                            AND (
                                LOWER(embedding_status) IS NULL
                                OR LOWER(embedding_status) != 'failed'
                            )
                        )
                        OR LOWER(embedding_status) IN ('pending', 'retry', 'processing')
                        OR LOWER(embedding_status) IS NULL
                    )
                    {enrichment_filter}
                    """
                )
                counts = cur.fetchone()
                if counts["total_count"] > 0:
                    any_left = True
                if counts["due_count"] > 0:
                    due_left = True
        except Exception as exc:
            _evict_table_schema_cache(table_name)
            print(f"Error checking remaining rows in {table_name}: {exc}")
            safe_rollback(conn)
    return any_left, due_left


async def process_row(session, table_name, row, conn, db_lock):
    embedding_text = row.get("embedding_source_text") or row.get("document")
    is_empty_text = embedding_text is None or not split_embedding_text(embedding_text)
    emb = None if is_empty_text else await get_embedding(session, embedding_text)
    now_str = str(time.time())
    lease = (row["id"], row.get("embedding_started_at"), row.get("embedding_attempts"))
    try:
        if emb:
            emb_str = f"[{','.join(map(str, emb))}]"
            async with db_lock:
                return await asyncio.to_thread(_update_row_embedding, conn, table_name, emb_str, now_str, *lease)

        attempts = int(row.get("embedding_attempts") or 0)
        if is_empty_text:
            next_status = "failed"
            failure_message = "Empty text; cannot generate embedding."
            retry_after = None
        elif attempts >= EMBEDDING_MAX_ATTEMPTS:
            next_status = "failed"
            failure_message = f"Failed to generate embedding after {attempts} attempts."
            retry_after = None
        else:
            next_status = "retry"
            failure_message = "Failed to generate embedding."
            retry_after = str(time.time() + min(3600, max(60, 30 * max(1, attempts))))

        async with db_lock:
            await asyncio.to_thread(_update_row_retry, conn, table_name, next_status, failure_message, retry_after, now_str, *lease)
    except Exception as exc:
        _evict_table_schema_cache(table_name)
        print(f"DB error updating row {row.get('id')} in {table_name}: {exc}")
    return False


async def migrate_table(category, conn=None):
    table_name = f"memory_{category}"
    print(f"\n--- Processing {table_name} ---")

    owns_conn = conn is None
    if owns_conn:
        conn = await connect_db_with_retry()
    try:
        if not await asyncio.to_thread(_table_exists, conn, table_name):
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

        await asyncio.to_thread(ensure_tracking_columns, conn, table_name)
        enrichment_filter = await asyncio.to_thread(_get_enrichment_filter, conn, table_name)

        total_todo = await asyncio.to_thread(_count_todo, conn, table_name, enrichment_filter)
        print(f"Found {total_todo} records needing embeddings.")

        if total_todo == 0:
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

        started_at = str(time.time())
        rows = await asyncio.to_thread(
            _claim_batch,
            conn,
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

        async with aiohttp.ClientSession() as session:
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

            async def throttled_process(row):
                nonlocal completed_in_batch, successful_in_batch, last_written_completed
                async with semaphore:
                    result = await process_row(session, table_name, row, conn, db_lock)

                snapshot = None
                snapshot_completed = 0
                async with status_lock:
                    completed_in_batch += 1
                    if result is True:
                        successful_in_batch += 1
                    if completed_in_batch % status_update_every == 0 or completed_in_batch == len(rows):
                        snapshot_completed = completed_in_batch
                        now_iso = utc_now()
                        snapshot = {
                            "service": "embedding-worker",
                            "status": "running",
                            "current_table": table_name,
                            "items_total": total_todo,
                            "items_processed": (total_todo - len(rows)) + successful_in_batch,
                            "items_remaining": max(0, len(rows) - successful_in_batch),
                            "last_success_at": now_iso if successful_in_batch else None,
                            "updated_at": now_iso,
                            "details": {
                                "batch_size": len(rows),
                                "concurrency": max(1, provider_concurrency),
                                "completed_in_batch": completed_in_batch,
                                "successful_in_batch": successful_in_batch,
                            },
                        }

                if snapshot is not None:
                    async with status_write_lock:
                        if snapshot_completed > last_written_completed:
                            await save_status_async(snapshot)
                            last_written_completed = snapshot_completed
                return result

            tasks = [throttled_process(row) for row in rows]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for result in results:
                if isinstance(result, Exception):
                    print(f"Row processing error in {table_name}: {result}")

            success_count = sum(1 for result in results if result is True)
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
        _evict_table_schema_cache(table_name)
        await asyncio.to_thread(safe_rollback, conn)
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
        if owns_conn:
            await asyncio.to_thread(conn.close)


async def main():
    while True:
        categories = [
            item.strip()
            for item in os.getenv("MEMORY_CATEGORIES", "agent,emails,documents,obsidian,code").split(",")
            if item.strip()
        ]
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

        conn = await connect_db_with_retry()
        try:
            for category in categories:
                if getattr(conn, "closed", 0):
                    conn = await connect_db_with_retry()
                total_processed += await migrate_table(category, conn=conn)

            if getattr(conn, "closed", 0):
                conn = await connect_db_with_retry()
            any_left, due_left = await asyncio.to_thread(_check_remaining_work, conn, categories)
        finally:
            await asyncio.to_thread(conn.close)

        if not any_left:
            finished_at = utc_now()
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
            await asyncio.sleep(60)
            continue

        sleep_seconds = 5 if due_left else 30
        print(f"Completed a cycle. Starting next batch in {sleep_seconds}s...")
        await save_status_async(
            {
                "service": "embedding-worker",
                "status": "running",
                "current_table": None,
                "items_processed": total_processed,
                "items_remaining": None,
                "updated_at": utc_now(),
            }
        )
        await asyncio.sleep(sleep_seconds)


if __name__ == "__main__":
    asyncio.run(main())
