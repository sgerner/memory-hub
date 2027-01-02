import os
import sys
import inspect
import time
import json
import logging
import traceback
import re
import math
import unicodedata
import threading
import hashlib
import hmac
import secrets
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional, List, Dict, Any, Iterable, Union
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeoutError
from fastapi import FastAPI, Header, HTTPException, Depends, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator
import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
from contextlib import contextmanager, nullcontext
from http.cookiejar import DefaultCookiePolicy
import requests
from requests.adapters import HTTPAdapter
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


def _parse_positive_int_env(name: str, default: Optional[int]) -> Optional[int]:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(str(raw).strip())
    except ValueError:
        return default
    if value <= 0:
        return default
    return value


DB_POOL_MAX_CONNECTIONS = _parse_positive_int_env("DB_POOL_MAX_CONNECTIONS", 50)
SEARCH_EXECUTOR_MAX_WORKERS = _parse_positive_int_env("SEARCH_EXECUTOR_MAX_WORKERS", None)
DEFAULT_RERANKER_DOCUMENT_MAX_CHARS = 1200
RERANKER_DOCUMENT_MAX_CHARS = min(
    SEARCH_DOCUMENT_MAX_CHARS,
    _parse_positive_int_env("RERANKER_DOCUMENT_MAX_CHARS", DEFAULT_RERANKER_DOCUMENT_MAX_CHARS)
    or DEFAULT_RERANKER_DOCUMENT_MAX_CHARS,
)
RERANKER_MAX_LENGTH = _parse_positive_int_env("RERANKER_MAX_LENGTH", 256) or 256
RERANKER_BATCH_SIZE = _parse_positive_int_env("RERANKER_BATCH_SIZE", 4) or 4
RERANKER_MAX_CANDIDATES = _parse_positive_int_env("RERANKER_MAX_CANDIDATES", 20) or 20
RERANKER_NUM_THREADS = (
    _parse_positive_int_env("RERANKER_NUM_THREADS", min(4, os.cpu_count() or 4)) or 4
)
RERANKER_MAX_CONCURRENCY = (
    _parse_positive_int_env(
        "RERANKER_MAX_CONCURRENCY",
        max(1, (os.cpu_count() or 4) // RERANKER_NUM_THREADS),
    )
    or 1
)
RERANKER_WAIT_TIMEOUT_SECONDS = _parse_positive_float_env(
    "RERANKER_WAIT_TIMEOUT_SECONDS", 0.25
)
_reranker_slots = threading.BoundedSemaphore(RERANKER_MAX_CONCURRENCY)


def _effective_reranker_document_max_chars() -> int:
    return max(1, min(SEARCH_DOCUMENT_MAX_CHARS, RERANKER_DOCUMENT_MAX_CHARS))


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
RERANKER_ENABLED = os.getenv("RERANKER_ENABLED", "true").lower() in {"1", "true", "yes"}
ALLOWED_CATEGORIES = {
    item.strip()
    for item in os.getenv("MEMORY_CATEGORIES", "agent,emails,obsidian,documents,code").split(",")
    if item.strip()
}


def _parse_lexical_index_categories(
    raw: Optional[str], allowed_categories: Iterable[str]
) -> set[str]:
    if raw is None or not raw.strip():
        return set(allowed_categories)
    return {item.strip() for item in raw.split(",") if item.strip()}


LEXICAL_INDEX_CATEGORIES = _parse_lexical_index_categories(
    os.getenv("LEXICAL_INDEX_CATEGORIES"), ALLOWED_CATEGORIES
)
LEXICAL_STOP_WORDS = {
    "about",
    "after",
    "am",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "but",
    "by",
    "can",
    "did",
    "do",
    "for",
    "from",
    "he",
    "how",
    "if",
    "in",
    "into",
    "is",
    "it",
    "me",
    "my",
    "no",
    "not",
    "of",
    "on",
    "or",
    "our",
    "so",
    "the",
    "then",
    "this",
    "to",
    "up",
    "us",
    "was",
    "we",
    "what",
    "when",
    "where",
    "with",
}
AUTH_TOKEN = os.environ["AGENTMEMORY_TOKEN"].strip()
SAFE_CATEGORY = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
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
SUPERSESSION_LINK_METADATA_KEYS = frozenset(
    {
        "supersedes_id",
        "supersedes_category",
        "superseded_by_id",
        "superseded_by_category",
    }
)
EMBEDDING_QUEUE_INDEX_PREDICATE_SQL = (
    "(embedding IS NULL OR embedding_status IS NULL OR LOWER(embedding_status) <> 'done')"
)
ALLOWED_FILTER_OPERATORS = ("=", "!=", ">", ">=", "<", "<=", "in", "contains")
DISALLOWED_FILTER_KEYS = {"id", "document", "document_tsv", "embedding", *INTERNAL_METADATA_KEYS}
SAFE_METADATA_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
EMAIL_THREAD_MAX_LIMIT = 100
EMAIL_THREAD_MAX_NODES = 250
EMAIL_THREAD_PREVIEW_CHARS = 1500
EMAIL_THREAD_REQUIRED_COLUMNS = {"account", "message_id", "in_reply_to", "references_ids"}

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = FastAPI(title="Memorex Core API")


def _sanitize_validation_errors(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {k: _sanitize_validation_errors(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_validation_errors(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_validation_errors(v) for v in value)
    return value


@app.exception_handler(RequestValidationError)
async def _request_validation_exception_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(_sanitize_validation_errors(exc.errors()))},
    )

EMBED_CHUNK_SIZE = int(os.getenv("EMBED_CHUNK_SIZE", "1500"))
EMBED_CHUNK_OVERLAP = int(os.getenv("EMBED_CHUNK_OVERLAP", "150"))
EMBED_RETRY_MIN_CHUNK = int(os.getenv("EMBED_RETRY_MIN_CHUNK", "256"))
EMBED_BATCH_SIZE = _parse_positive_int_env("EMBED_BATCH_SIZE", 64) or 64
EMBED_HTTP_POOL_CONNECTIONS = _parse_positive_int_env("EMBED_HTTP_POOL_CONNECTIONS", 16) or 16
EMBED_HTTP_POOL_MAXSIZE = _parse_positive_int_env("EMBED_HTTP_POOL_MAXSIZE", 32) or 32
OLLAMA_EMBED_TIMEOUT = int(os.getenv("OLLAMA_EMBED_TIMEOUT", "120"))
_embed_session_lock = threading.Lock()
_embed_session: Optional[requests.Session] = None
_ollama_embed_capability_lock = threading.Lock()
_ollama_embed_unsupported_hosts: set[str] = set()
embedding_cache_lock = threading.Lock()
embedding_cache: dict[str, tuple[float, List[float]]] = {}
_embedding_inflight_lock = threading.Lock()
_embedding_inflight: dict[str, tuple[threading.Event, list[Optional[List[float]]]]] = {}
QUEUE_STATUS_CACHE_TTL_SECONDS = 5.0
_queue_status_cache_lock = threading.Lock()
_queue_status_cache: Optional[tuple[float, Dict[str, Any]]] = None
search_cache_lock = threading.Lock()
search_cache: dict[str, tuple[float, Dict[str, Any], Optional[frozenset[str]]]] = {}
schema_cache_lock = threading.Lock()
schema_cache: dict[str, tuple[set[str], bool]] = {}
lexical_index_mode_cache: dict[str, str] = {}
SEARCH_GEN_KEY_PREFIX = "memorex:search:gen:"
search_generation = 0
local_search_generations: dict[str, str] = {}
redis_cooldown_until = 0.0
pending_dirty_search_categories: set[str] = set()
_pending_dirty_search_versions: dict[str, int] = {}
_redis_recovery_epoch = 0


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


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

try:
    if not RERANKER_ENABLED:
        raise RuntimeError("Cross-encoder disabled")
    try:
        import torch

        torch.set_num_threads(RERANKER_NUM_THREADS)
    except Exception:
        pass
    from sentence_transformers import CrossEncoder
    reranker_model = CrossEncoder('cross-encoder/ms-marco-MiniLM-L-6-v2', max_length=RERANKER_MAX_LENGTH)
    if hasattr(reranker_model, "tokenizer") and reranker_model.tokenizer is not None:
        reranker_model.tokenizer.model_max_length = RERANKER_MAX_LENGTH
except Exception as e:
    logger.warning(f"Failed to load cross-encoder: {e}")
    reranker_model = None

def _sigmoid(logit: float) -> float:
    if logit >= 0:
        return 1.0 / (1.0 + math.exp(-logit))
    exp_x = math.exp(logit)
    return exp_x / (1.0 + exp_x)


def _candidate_recency_multiplier(cand: Dict[str, Any], recency_decay: Optional[float] = None) -> float:
    raw = cand.pop("_recency_multiplier", None)
    if recency_decay is not None and (
        isinstance(recency_decay, bool)
        or not isinstance(recency_decay, (int, float))
        or not math.isfinite(recency_decay)
        or recency_decay <= 0
    ):
        return 1.0
    if raw is None and "recency_multiplier" in cand:
        raw = cand.get("recency_multiplier")
    if raw is None and isinstance(cand.get("explanation"), dict):
        raw = cand["explanation"].get("recency_multiplier")
    if raw is None:
        return 1.0
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 1.0


# Grounding guards apply only to multiword queries: with fewer meaningful
# terms, semantic (synonym) matches without lexical overlap are legitimate
# and lexical coverage is too brittle to judge by.
_GROUNDING_MIN_QUERY_TERMS = 3


def _is_short_ascii_term(term: str) -> bool:
    return len(term) == 2 and term.isascii()


def _lexical_query_terms(query_text: str) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    normalized = unicodedata.normalize("NFC", query_text or "").lower()
    for raw_term in _iter_lexical_tokens(normalized):
        if len(raw_term) < 2 or raw_term in LEXICAL_STOP_WORDS or raw_term in seen:
            continue
        seen.add(raw_term)
        terms.append(raw_term)
        if len(terms) >= 12:
            break
    return terms


def _grounding_applies_for_query(query_text: str) -> bool:
    return len(_lexical_query_terms(query_text)) >= _GROUNDING_MIN_QUERY_TERMS


def _stage1_reranker_document_max_chars(grounding_applies: bool) -> int:
    if grounding_applies:
        return SEARCH_DOCUMENT_MAX_CHARS
    return _effective_reranker_document_max_chars()


def _document_token_matches_term(term: str, token: str) -> bool:
    if _is_short_ascii_term(term):
        return token == term
    if token == term or token.startswith(term):
        return True
    if len(token) >= 4 and term.startswith(token):
        return True
    # Shared stem prefix catches memory/memories and reflection/reflective.
    shared = 0
    for term_ch, token_ch in zip(term, token):
        if term_ch != token_ch:
            break
        shared += 1
    return shared >= 5


def _grounding_coverage(terms: list[str], document: Any) -> float:
    if not terms or not isinstance(document, str) or not document:
        return 0.0
    tokens = set(_iter_lexical_tokens(unicodedata.normalize("NFC", document).lower()))
    matched = sum(
        1
        for term in terms
        if any(_document_token_matches_term(term, token) for token in tokens)
    )
    return matched / len(terms)


def _candidate_grounding(cand: Dict[str, Any], terms: list[str]) -> tuple[bool, float]:
    coverage = _grounding_coverage(terms, cand.get("document"))
    if coverage > 0 or _finite_float_or_zero(cand.get("lexical_rank")) > 0:
        return True, coverage
    explanation = cand.get("explanation")
    if isinstance(explanation, dict) and (
        explanation.get("matched_via") in ("lexical", "hybrid")
        or _finite_float_or_zero(explanation.get("text_score")) > 0
    ):
        return True, coverage
    return False, coverage


MAX_PINNED_EXACT_NAMES = 2

def _pin_exact_names(
    rows: list[Dict[str, Any]],
    limit: int,
    *,
    pinned_ids: Optional[set[int]] = None,
) -> list[Dict[str, Any]]:
    """Lead with exact-name code hits for code queries, or scope them in multi-category recall.

    The cross-encoder reads only the start of each file, so it cannot see most of them.
    """
    if limit <= 0 or not rows:
        return []
    exact_rows = [
        row
        for row in rows
        if row.get("_exact_name") and row.get("category") in (None, "code")
    ]
    if not exact_rows:
        return rows[:limit]

    has_non_code = any(row.get("category") not in (None, "code") for row in rows)
    if not has_non_code:
        max_pins = min(MAX_PINNED_EXACT_NAMES, max(1, limit // 2))
        pinned = exact_rows[:max_pins]
        selected_pinned_ids = {id(row) for row in pinned}
        if pinned_ids is not None:
            pinned_ids.update(selected_pinned_ids)
        return (pinned + [row for row in rows if id(row) not in selected_pinned_ids])[:limit]

    # Multi-category recall: never let exact-name code hits displace top non-code
    # memories. Pin within existing code slots in the top window, or reserve at
    # most one tail slot when limit >= 2 and no code row made the top window.
    result = list(rows[:limit])
    code_indices = [idx for idx, row in enumerate(result) if row.get("category") == "code"]
    if code_indices:
        max_pins = min(MAX_PINNED_EXACT_NAMES, len(code_indices))
        pinned = exact_rows[:max_pins]
        selected_pinned_ids = {id(row) for row in pinned}
        remaining_code = [
            row
            for row in result
            if row.get("category") == "code" and id(row) not in selected_pinned_ids
        ]
        code_replacement = (pinned + remaining_code)[: len(code_indices)]
        for idx, row in zip(code_indices, code_replacement):
            result[idx] = row
        if pinned_ids is not None:
            pinned_ids.update(selected_pinned_ids)
        return result

    if limit >= 2:
        pinned_row = exact_rows[0]
        result[-1] = pinned_row
        if pinned_ids is not None:
            pinned_ids.add(id(pinned_row))
    return result


def rerank_candidates(
    query_text: str,
    candidates: list[Dict[str, Any]],
    limit: int,
    explain: bool = False,
    diagnostics: Optional[Dict[str, Any]] = None,
    recency_decay: Optional[float] = None,
) -> list[Dict[str, Any]]:
    multipliers = [_candidate_recency_multiplier(cand, recency_decay=recency_decay) for cand in candidates]
    grounding_terms = _lexical_query_terms(query_text)
    grounding_applies = len(grounding_terms) >= _GROUNDING_MIN_QUERY_TERMS
    grounding_by_candidate: dict[int, tuple[bool, float]] = {}
    if grounding_applies and candidates:
        for cand in candidates:
            grounding_by_candidate[id(cand)] = _candidate_grounding(cand, grounding_terms)
    decay_requested = bool(
        recency_decay is not None
        and not isinstance(recency_decay, bool)
        and isinstance(recency_decay, (int, float))
        and math.isfinite(recency_decay)
        and recency_decay > 0
    )
    reranker_applied = False
    reranker_skipped_overloaded = False
    if reranker_model and candidates:
        max_chars = _effective_reranker_document_max_chars()
        is_sentence_transformers = type(reranker_model).__module__.startswith("sentence_transformers")
        pool_size = max(limit, RERANKER_MAX_CANDIDATES)
        if is_sentence_transformers and len(candidates) > pool_size:
            exact_indices = [idx for idx, cand in enumerate(candidates) if cand.get("_exact_name")]
            scored_index_set = set(exact_indices[:pool_size])
            rest = [idx for idx in range(len(candidates)) if idx not in scored_index_set]
            tiers = [rest]
            if grounding_applies:
                coverage = {idx: grounding_by_candidate[id(candidates[idx])] for idx in rest}
                grounded = [idx for idx in rest if coverage[idx][0]]
                grounded.sort(key=lambda idx: -coverage[idx][1])
                tiers = [grounded, [idx for idx in rest if not coverage[idx][0]]]
            # Multi-category backfill rows sit after every primary row, so reserve
            # them a share of each tier, at most half the open slots overall.
            backfill_quota = (pool_size - len(scored_index_set)) // 2
            for tier in tiers:
                backfill = [idx for idx in tier if candidates[idx].get("_category_backfill")]
                primary = [idx for idx in tier if not candidates[idx].get("_category_backfill")]
                open_slots = pool_size - len(scored_index_set)
                reserved = max(0, min(open_slots // 2, backfill_quota))
                for idx in (backfill[:reserved] + primary + backfill[reserved:])[:open_slots]:
                    scored_index_set.add(idx)
                    if candidates[idx].get("_category_backfill"):
                        backfill_quota -= 1
            scored_candidates = [
                candidates[idx] for idx in range(len(candidates)) if idx in scored_index_set
            ]
            scored_multipliers = [
                multipliers[idx] for idx in range(len(candidates)) if idx in scored_index_set
            ]
            overflow_candidates = [
                candidates[idx] for idx in range(len(candidates)) if idx not in scored_index_set
            ]
        else:
            scored_candidates = candidates
            scored_multipliers = multipliers
            overflow_candidates = []
        pairs = [
            (query_text, str(cand.get("document", ""))[:max_chars]) for cand in scored_candidates
        ]
        slot_acquired = _reranker_slots.acquire(
            timeout=max(0.0, float(RERANKER_WAIT_TIMEOUT_SECONDS))
        )
        if not slot_acquired:
            reranker_skipped_overloaded = True
            logger.warning(
                "Reranker overloaded; skipping cross-encoder after %.3fs wait",
                RERANKER_WAIT_TIMEOUT_SECONDS,
            )
        else:
            scores: Optional[list[float]] = None
            try:
                if is_sentence_transformers:
                    indexed_pairs = sorted(enumerate(pairs), key=lambda item: (len(item[1][1]), item[0]))
                    sorted_pairs = [pair for _, pair in indexed_pairs]
                    torch_mod = sys.modules.get("torch")
                    inference_ctx = (
                        torch_mod.inference_mode()
                        if torch_mod is not None and hasattr(torch_mod, "inference_mode")
                        else nullcontext()
                    )
                    with inference_ctx:
                        try:
                            raw_sorted_scores = reranker_model.predict(
                                sorted_pairs,
                                batch_size=RERANKER_BATCH_SIZE,
                                show_progress_bar=False,
                                convert_to_numpy=True,
                            )
                        except TypeError:
                            raw_sorted_scores = reranker_model.predict(
                                sorted_pairs,
                                batch_size=RERANKER_BATCH_SIZE,
                                show_progress_bar=False,
                            )
                    scores = [0.0] * len(pairs)
                    for (orig_idx, _), raw_score in zip(indexed_pairs, raw_sorted_scores):
                        scores[orig_idx] = float(raw_score)
                else:
                    scores = [float(score) for score in reranker_model.predict(pairs)]
            except Exception as e:
                logger.error(f"Error during reranking: {e}")
                scores = None
            finally:
                _reranker_slots.release()

            if scores is not None:
                try:
                    for cand, score, multiplier in zip(scored_candidates, scores, scored_multipliers):
                        rerank_score = _sigmoid(score) * multiplier
                        cand["cross_encoder_score"] = score
                        cand["rerank_score"] = rerank_score
                        if explain:
                            decay_applied = decay_requested or (recency_decay is None and multiplier != 1.0)
                            cand_explanation = cand.setdefault("explanation", {})
                            cand_explanation["cross_encoder_score"] = score
                            cand_explanation["rerank_score"] = rerank_score
                            cand_explanation["ranked_by"] = "cross_encoder_recency" if decay_applied else "cross_encoder"
                    scored_candidates.sort(
                        key=lambda item: (
                            item.get("rerank_score", -9999),
                            item.get("cross_encoder_score", -9999),
                        ),
                        reverse=True,
                    )
                    candidates = (
                        scored_candidates + overflow_candidates if overflow_candidates else scored_candidates
                    )
                    reranker_applied = True
                except Exception as e:
                    logger.error(f"Error during reranking: {e}")

    grounding_dropped = 0
    grounding_coverage_ranked = False
    grounding_partitioned = False
    if grounding_applies and candidates and any(
        grounding_by_candidate[id(cand)][0] for cand in candidates
    ):
        # Grounded evidence exists in the set, so ungrounded vector-only hits
        # must not outrank it. With a cross-encoder judgment available, keep
        # ungrounded candidates below grounded ones; without one, abstain on
        # them entirely and order grounded hits by coverage.
        if reranker_applied:
            candidates = [cand for cand in candidates if grounding_by_candidate[id(cand)][0]] + [
                cand for cand in candidates if not grounding_by_candidate[id(cand)][0]
            ]
            grounding_partitioned = True
        else:
            grounded = [cand for cand in candidates if grounding_by_candidate[id(cand)][0]]
            grounding_dropped = len(candidates) - len(grounded)
            grounded.sort(
                key=lambda item: (
                    -grounding_by_candidate[id(item)][1],
                    -_finite_float_or_zero(item.get("score")),
                    (
                        dist
                        if (dist := _finite_float_or_none(item.get("distance"))) is not None
                        else math.inf
                    ),
                    -_finite_float_or_zero(item.get("lexical_rank")),
                )
            )
            candidates = grounded
            grounding_coverage_ranked = True

    if diagnostics is not None:
        diagnostics["reranker_applied"] = reranker_applied
        diagnostics["reranker_skipped_overloaded"] = reranker_skipped_overloaded
        diagnostics["grounding_dropped"] = grounding_dropped
        diagnostics["grounding_coverage_ranked"] = grounding_coverage_ranked
        diagnostics["grounding_partitioned"] = grounding_partitioned

    pinned_ids: set[int] = set()
    sliced = _pin_exact_names(candidates, limit, pinned_ids=pinned_ids)
    if pinned_ids:
        for cand in sliced:
            if id(cand) in pinned_ids:
                cand["exact_name_pinned"] = True
                if explain:
                    cand.setdefault("explanation", {})["exact_name_pinned"] = True
    for cand in candidates:
        cand.pop("_exact_name", None)
        cand.pop("_category_backfill", None)
    if explain and not reranker_applied:
        ranked_by = "grounding_coverage" if grounding_coverage_ranked else "hybrid"
        for cand in sliced:
            if isinstance(cand.get("explanation"), dict):
                cand["explanation"]["cross_encoder_score"] = None
                cand["explanation"]["rerank_score"] = None
                cand["explanation"]["ranked_by"] = ranked_by
    if explain and grounding_applies:
        for cand in sliced:
            grounded, coverage = grounding_by_candidate.get(id(cand), (False, 0.0))
            cand_explanation = cand.setdefault("explanation", {})
            cand_explanation["grounded"] = grounded
            cand_explanation["grounding_coverage"] = coverage
    return sliced


def _ensure_digested_index(
    cur, table_name: str, index_name: str, create_sql: str, label: str
) -> None:
    # The index comment records which SQL built it. A missing comment (crash
    # before COMMENT) or a different one means rebuild.
    digest = hashlib.sha256(create_sql.encode()).hexdigest()
    try:
        cur.execute(
            """
            SELECT indisvalid AND indisready AS ready,
                   obj_description(indexrelid, 'pg_class') AS digest
            FROM pg_index
            WHERE indexrelid = to_regclass(%s)
            """,
            (f"public.{index_name}",),
        )
        status = cur.fetchone()
        if status and status["ready"] and status["digest"] == digest:
            return
        if status:
            logger.info("Dropping invalid or stale %s index %s on %s", label, index_name, table_name)
            cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}")
        logger.info("Creating %s index %s on %s", label, index_name, table_name)
        cur.execute(create_sql)
        cur.execute(f"COMMENT ON INDEX {index_name} IS '{digest}'")
        logger.info("%s index ready: %s", label.capitalize(), index_name)
    except Exception as exc:
        logger.warning("Failed to ensure %s index %s on %s: %s", label, index_name, table_name, exc)


def _ensure_valid_index(
    cur, table_name: str, index_name: str, create_sql: str, label: str
) -> bool:
    try:
        cur.execute(
            """
            SELECT i.indisvalid AND i.indisready AS ready
            FROM pg_index i
            WHERE i.indexrelid = to_regclass(%s)
              AND i.indrelid = to_regclass(%s)
            """,
            (index_name, table_name),
        )
        status = cur.fetchone()
        if status and status["ready"]:
            return True
        if status:
            logger.info("Dropping invalid %s index %s on %s", label, index_name, table_name)
            cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}")
        logger.info("Creating %s index %s on %s", label, index_name, table_name)
        cur.execute(create_sql)
        logger.info("%s index ready: %s", label.capitalize(), index_name)
        return True
    except Exception as exc:
        logger.warning("Failed to ensure %s index %s on %s: %s", label, index_name, table_name, exc)
        return False


def _ensure_project_indexes(cur, table_name: str, existing_cols: set[str]) -> None:
    exprs = project_key_expressions_sql(existing_cols)
    if exprs is None:
        return
    for kind, expr in zip(("basename", "full"), exprs):
        index_name = f"{table_name}_project_{kind}_id_idx"
        create_sql = f"CREATE INDEX CONCURRENTLY {index_name} ON {table_name} (({expr}), id DESC)"
        _ensure_digested_index(cur, table_name, index_name, create_sql, "project")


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
                        if "uidvalidity" in existing_cols:
                            email_index_sql = (
                                f"CREATE INDEX CONCURRENTLY {email_index_name} ON {table_name} "
                                "(account, folder, uid, uidvalidity)"
                            )
                        else:
                            email_index_sql = (
                                f"CREATE INDEX CONCURRENTLY {email_index_name} ON {table_name} "
                                "(account, folder, uid)"
                            )
                        _ensure_digested_index(cur, table_name, email_index_name, email_index_sql, "email lookup")

                    if category == "emails" and {"account", "message_id"}.issubset(existing_cols):
                        mail_lookup_index_name = f"{table_name}_mail_lookup_idx"
                        mail_lookup_sql = (
                            f"CREATE INDEX CONCURRENTLY {mail_lookup_index_name} ON {table_name} "
                            "(account, lower(btrim(coalesce(message_id, ''), ' <>'))) "
                            "WHERE btrim(coalesce(message_id, ''), ' <>') <> ''"
                        )
                        _ensure_digested_index(
                            cur, table_name, mail_lookup_index_name, mail_lookup_sql, "mail lookup"
                        )

                    operational_indexes: list[tuple[str, str]] = []
                    if category == "emails" and {"account", "date"}.issubset(existing_cols):
                        operational_indexes.append((
                            f"{table_name}_account_date_idx",
                            f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (account, date)",
                        ))
                    if "embedding_status" in existing_cols:
                        emb_status_index_name = f"{table_name}_embedding_status_available_idx"
                        emb_status_sql = (
                            f"CREATE INDEX CONCURRENTLY {emb_status_index_name} ON {table_name} "
                            "(lower(embedding_status), embedding_available_at, id) "
                            "WHERE (embedding_status IS NULL OR lower(embedding_status) <> 'done')"
                        )
                        _ensure_digested_index(
                            cur, table_name, emb_status_index_name, emb_status_sql, "embedding status"
                        )
                    if {"embedding", "embedding_status"}.issubset(existing_cols):
                        operational_indexes.append(
                            (
                                f"{table_name}_embedding_queue_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (id DESC) "
                                f"WHERE {EMBEDDING_QUEUE_INDEX_PREDICATE_SQL}",
                            )
                        )
                    if "needs_enrichment" in existing_cols:
                        operational_indexes.append(
                            (
                                f"{table_name}_needs_enrichment_active_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (id DESC) "
                                "WHERE (LOWER(COALESCE(needs_enrichment, 'false')) IN ('true', '1', 'yes'))",
                            )
                        )
                    if "lifecycle_status" in existing_cols:
                        operational_indexes.append(
                            (
                                f"{table_name}_lifecycle_status_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (lifecycle_status, id DESC)",
                            )
                        )
                    if "related_to" in existing_cols:
                        # Keeps backlink scans proportional to linked rows, not table size.
                        operational_indexes.append(
                            (
                                f"{table_name}_related_to_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (id DESC) "
                                "WHERE related_to IS NOT NULL",
                            )
                        )
                    if category == "agent" and "reflected" in existing_cols:
                        operational_indexes.append(
                            (
                                f"{table_name}_unreflected_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (id DESC) "
                                "WHERE (reflected IS NULL OR LOWER(reflected) NOT IN ('true', '1'))",
                            )
                        )
                    if category == "agent" and "source" in existing_cols:
                        operational_indexes.append(
                            (
                                f"{table_name}_source_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} (source, id DESC)",
                            )
                        )

                    for index_name, create_sql in operational_indexes:
                        _ensure_valid_index(
                            cur,
                            table_name,
                            index_name,
                            create_sql.format(name=index_name),
                            "operational",
                        )

                    proactive_indexes: list[tuple[str, str]] = []
                    if category == "emails" and {"account", "created_at", "lifecycle_status"}.issubset(existing_cols):
                        proactive_indexes.append(
                            (
                                f"{table_name}_active_account_created_at_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} "
                                "(account, created_at DESC, id DESC) "
                                "WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')",
                            )
                        )
                    if category == "obsidian" and {"mtime", "lifecycle_status"}.issubset(existing_cols):
                        proactive_indexes.append(
                            (
                                f"{table_name}_active_mtime_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} "
                                "(mtime DESC NULLS LAST, id DESC) "
                                "WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')",
                            )
                        )
                    if category == "code" and {"created_at", "lifecycle_status"}.issubset(existing_cols):
                        proactive_indexes.append(
                            (
                                f"{table_name}_active_created_at_id_idx",
                                f"CREATE INDEX CONCURRENTLY {{name}} ON {table_name} "
                                "(created_at DESC NULLS LAST, id DESC) "
                                "WHERE (lifecycle_status IS NULL OR lifecycle_status = 'active')",
                            )
                        )

                    for index_name, create_sql in proactive_indexes:
                        cur.execute(
                            """
                            SELECT i.indisvalid AND i.indisready AS ready
                            FROM pg_index i
                            JOIN pg_class c ON c.oid = i.indexrelid
                            WHERE c.relname = %s
                            """,
                            (index_name,),
                        )
                        index_status = cur.fetchone()
                        if index_status and not index_status["ready"]:
                            logger.info(
                                "Dropping invalid proactive index %s on %s",
                                index_name,
                                table_name,
                            )
                            cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}")
                            index_status = None
                        if not index_status:
                            logger.info("Creating proactive index %s on %s", index_name, table_name)
                            cur.execute(create_sql.format(name=index_name))
                            logger.info("Proactive index ready: %s", index_name)

                    if category == "emails" and {"in_reply_to", "references_ids"}.issubset(existing_cols):
                        thread_parents_index_name = f"{table_name}_thread_parents_gin_idx"
                        cur.execute(
                            """
                            SELECT i.indisvalid AND i.indisready AS ready
                            FROM pg_index i
                            JOIN pg_class c ON c.oid = i.indexrelid
                            WHERE c.relname = %s
                            """,
                            (thread_parents_index_name,),
                        )
                        thread_parents_status = cur.fetchone()
                        if thread_parents_status and not thread_parents_status["ready"]:
                            logger.info(
                                "Dropping invalid email thread index %s on %s",
                                thread_parents_index_name,
                                table_name,
                            )
                            cur.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {thread_parents_index_name}")
                            thread_parents_status = None
                        if not thread_parents_status:
                            logger.info(
                                "Creating email thread index %s on %s",
                                thread_parents_index_name,
                                table_name,
                            )
                            cur.execute(
                                f"CREATE INDEX CONCURRENTLY {thread_parents_index_name} ON {table_name} "
                                f"USING gin ({email_thread_parent_tokens_sql()})"
                            )
                            logger.info("Email thread index ready: %s", thread_parents_index_name)

                    index_name = f"{table_name}_embedding_halfvec_hnsw_idx"
                    hnsw_index_sql = (
                        f"CREATE INDEX CONCURRENTLY {index_name} ON {table_name} "
                        f"USING hnsw ((embedding::halfvec({EMBEDDING_DIMS})) halfvec_cosine_ops) "
                        "WITH (m=32, ef_construction=128)"
                    )
                    if _ensure_valid_index(cur, table_name, index_name, hnsw_index_sql, "vector"):
                        # Prewarm the vector index
                        try:
                            cur.execute("SELECT pg_prewarm(%s)", (index_name,))
                            logger.info("Prewarmed vector index: %s", index_name)
                        except Exception as pwe:
                            logger.warning("Failed to prewarm index %s: %s", index_name, pwe)

                    if category in LEXICAL_INDEX_CATEGORIES:
                        if "document_tsv" in existing_cols:
                            lexical_index_name = f"{table_name}_document_tsv_gin_idx"
                            lexical_index_sql = (
                                f"CREATE INDEX CONCURRENTLY {lexical_index_name} "
                                f"ON {table_name} USING gin (document_tsv)"
                            )
                        else:
                            lexical_index_name = f"{table_name}_document_50k_simple_tsv_idx"
                            lexical_index_sql = (
                                f"CREATE INDEX CONCURRENTLY {lexical_index_name} "
                                f"ON {table_name} USING gin (to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS})))"
                            )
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
                            cur.execute(lexical_index_sql)
                            logger.info("Lexical index ready: %s", lexical_index_name)
                            _invalidate_schema_cache(table_name)

                    # Last, so these optional indexes never block the ones above.
                    _ensure_project_indexes(cur, table_name, existing_cols)
    except Exception as exc:
        logger.error("Vector index bootstrap failed: %s", exc)


db_pool = None
search_executor_lock = threading.Lock()
search_executor: Optional[ThreadPoolExecutor] = None
_parallel_lexical_slots_lock = threading.Lock()
_parallel_lexical_slots_in_use = 0


def _search_executor_workers() -> int:
    pool_max = max(1, int(DB_POOL_MAX_CONNECTIONS or 50))
    headroom = max(5, pool_max // 5)
    category_count = max(1, len(ALLOWED_CATEGORIES))
    max_workers_cap = max(1, pool_max - headroom)
    if SEARCH_EXECUTOR_MAX_WORKERS is not None and SEARCH_EXECUTOR_MAX_WORKERS > 0:
        return min(max(int(SEARCH_EXECUTOR_MAX_WORKERS), category_count), max_workers_cap)
    return min(max(category_count * 6, 20), max_workers_cap)


def _parallel_query_slot_limit() -> int:
    """Maximum concurrent extra lexical slots permitted alongside primary search tasks.

    Derived from DB_POOL_MAX_CONNECTIONS via _search_executor_workers() headroom so small
    pools (fewer than 2 search workers) always fall back to single-connection sequential
    execution and never exhaust ThreadedConnectionPool.
    """
    workers = _search_executor_workers()
    if workers < 2:
        return 0
    return workers // 2


def _try_acquire_parallel_lexical_slot() -> bool:
    global _parallel_lexical_slots_in_use
    limit = _parallel_query_slot_limit()
    if limit <= 0:
        return False
    with _parallel_lexical_slots_lock:
        if _parallel_lexical_slots_in_use >= limit:
            return False
        _parallel_lexical_slots_in_use += 1
        return True


def _release_parallel_lexical_slot() -> None:
    global _parallel_lexical_slots_in_use
    with _parallel_lexical_slots_lock:
        if _parallel_lexical_slots_in_use > 0:
            _parallel_lexical_slots_in_use -= 1


def _make_parallel_slot_releaser():
    released = False
    lock = threading.Lock()

    def _release() -> None:
        nonlocal released
        with lock:
            if released:
                return
            released = True
        _release_parallel_lexical_slot()

    return _release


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
        1, DB_POOL_MAX_CONNECTIONS,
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
    _close_embed_session()
    with search_executor_lock:
        if search_executor is not None:
            search_executor.shutdown(wait=False, cancel_futures=True)
            search_executor = None

@contextmanager
def get_db_connection():
    conn = db_pool.getconn()
    conn.autocommit = False
    committed = False
    try:
        yield conn
        conn.commit()
        committed = True
    except Exception:
        conn.rollback()
        raise
    finally:
        pg_extensions = getattr(psycopg2, "extensions", None)
        tx_status = getattr(getattr(conn, "info", None), "transaction_status", None)
        is_idle = (
            committed
            and pg_extensions is not None
            and tx_status == pg_extensions.TRANSACTION_STATUS_IDLE
        )
        if not is_idle:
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


def _get_embed_session() -> requests.Session:
    global _embed_session
    if _embed_session is None:
        with _embed_session_lock:
            if _embed_session is None:
                session = requests.Session()
                adapter = HTTPAdapter(
                    pool_connections=EMBED_HTTP_POOL_CONNECTIONS,
                    pool_maxsize=EMBED_HTTP_POOL_MAXSIZE,
                )
                session.mount("http://", adapter)
                session.mount("https://", adapter)
                session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
                _embed_session = session
    return _embed_session


def _close_embed_session() -> None:
    global _embed_session
    with _embed_session_lock:
        session = _embed_session
        _embed_session = None
    if session is not None:
        try:
            session.close()
        except Exception as exc:
            logger.warning("Failed to close embedding HTTP session: %s", exc)


def _clear_ollama_embed_capability_cache() -> None:
    with _ollama_embed_capability_lock:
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


def _is_ollama_embed_unsupported(host: str) -> bool:
    with _ollama_embed_capability_lock:
        return host in _ollama_embed_unsupported_hosts


def _mark_ollama_embed_unsupported(host: str) -> None:
    with _ollama_embed_capability_lock:
        _ollama_embed_unsupported_hosts.add(host)


def _split_overflow_chunk(text: str, chunk_size: int) -> Optional[List[str]]:
    if len(text) <= EMBED_RETRY_MIN_CHUNK:
        return None
    smaller_chunk = max(1, EMBED_RETRY_MIN_CHUNK, min(chunk_size, len(text)) // 2)
    if smaller_chunk >= len(text):
        return None
    sub_overlap = min(max(EMBED_CHUNK_OVERLAP // 2, 50), max(0, smaller_chunk // 2))
    sub_chunks = split_embedding_text(text, smaller_chunk, sub_overlap)
    if not sub_chunks or any(len(sub_chunk) >= len(text) for sub_chunk in sub_chunks):
        return None
    return sub_chunks


def _resolve_embed_request_timeout(request_timeout: Optional[float] = None):
    if request_timeout is None:
        return OLLAMA_EMBED_TIMEOUT
    read_timeout = float(request_timeout)
    return (min(2.0, read_timeout), read_timeout)


def _request_vercel_embedding_batch(
    session: requests.Session,
    chunks: List[str],
    request_timeout: Optional[float] = None,
) -> Optional[List[List[float]]]:
    try:
        vercel_resp = session.post(
            "https://ai-gateway.vercel.sh/v1/embeddings",
            headers={"Authorization": f"Bearer {VERCEL_API_KEY}", "Content-Type": "application/json"},
            json={"input": chunks, "model": "alibaba/qwen3-embedding-4b"},
            timeout=_resolve_embed_request_timeout(request_timeout),
        )
        if vercel_resp.status_code != 200:
            logger.warning(
                "Vercel Gateway failed (HTTP %s): %s. Falling back to local Ollama.",
                vercel_resp.status_code,
                vercel_resp.text,
            )
            return None
        data = vercel_resp.json()
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list) or len(items) != len(chunks):
            logger.warning(
                "Vercel Gateway returned invalid batch payload (expected %s vectors). Falling back to local Ollama.",
                len(chunks),
            )
            return None
        indexed_items: List[tuple[int, List[float]]] = []
        for item in items:
            if not isinstance(item, dict):
                return None
            idx = item.get("index")
            vec = item.get("embedding")
            if (
                not isinstance(idx, int)
                or isinstance(idx, bool)
                or not isinstance(vec, list)
                or not vec
            ):
                logger.warning("Vercel Gateway returned malformed embedding item. Falling back to local Ollama.")
                return None
            indexed_items.append((idx, vec))
        indexed_items.sort(key=lambda pair: pair[0])
        if [idx for idx, _ in indexed_items] != list(range(len(chunks))):
            logger.warning("Vercel Gateway returned non-contiguous embedding indices. Falling back to local Ollama.")
            return None
        return [vec for _, vec in indexed_items]
    except Exception as e:
        logger.warning("Vercel Gateway error: %s. Falling back to local Ollama.", e)
        return None


def _request_ollama_legacy_chunk(
    session: requests.Session,
    text: str,
    chunk_size: int = EMBED_CHUNK_SIZE,
    request_timeout: Optional[float] = None,
) -> List[float]:
    host = _ollama_base_url()
    try:
        response = session.post(
            f"{host}/api/embeddings",
            json={"model": DEFAULT_MODEL, "prompt": text, "keep_alive": -1},
            timeout=_resolve_embed_request_timeout(request_timeout),
        )
        if response.status_code == 200:
            data = response.json()
            vector = data.get("embedding", []) if isinstance(data, dict) else []
            return vector if isinstance(vector, list) else []

        body = response.text
        if "context length" in body.lower():
            sub_chunks = _split_overflow_chunk(text, chunk_size)
            if sub_chunks:
                smaller_chunk = max(1, EMBED_RETRY_MIN_CHUNK, min(chunk_size, len(text)) // 2)
                sub_vectors = [
                    _request_ollama_legacy_chunk(
                        session, sub_chunk, smaller_chunk, request_timeout=request_timeout
                    )
                    for sub_chunk in sub_chunks
                ]
                if any(not vec for vec in sub_vectors):
                    return []
                return average_embeddings(sub_vectors)

        logger.error("Ollama error %s: %s", response.status_code, body)
        return []
    except Exception as exc:
        logger.error("Ollama embedding error: %s", exc)
        return []


def _request_ollama_legacy_batch(
    session: requests.Session,
    chunks: List[str],
    chunk_size: int = EMBED_CHUNK_SIZE,
    request_timeout: Optional[float] = None,
) -> List[List[float]]:
    vectors: List[List[float]] = []
    for chunk in chunks:
        vec = _request_ollama_legacy_chunk(
            session, chunk, chunk_size=chunk_size, request_timeout=request_timeout
        )
        if not vec:
            return []
        vectors.append(vec)
    return vectors


def _request_ollama_embedding_batch(
    session: requests.Session,
    chunks: List[str],
    chunk_size: int = EMBED_CHUNK_SIZE,
    request_timeout: Optional[float] = None,
) -> List[List[float]]:
    if not chunks:
        return []

    host = _ollama_base_url()
    if _is_ollama_embed_unsupported(host):
        return _request_ollama_legacy_batch(
            session, chunks, chunk_size=chunk_size, request_timeout=request_timeout
        )

    try:
        response = session.post(
            f"{host}/api/embed",
            json={"model": DEFAULT_MODEL, "input": chunks, "keep_alive": -1},
            timeout=_resolve_embed_request_timeout(request_timeout),
        )
        if response.status_code == 200:
            data = response.json()
            embeddings = data.get("embeddings") if isinstance(data, dict) else None
            if (
                isinstance(embeddings, list)
                and len(embeddings) == len(chunks)
                and all(isinstance(vec, list) and len(vec) > 0 for vec in embeddings)
            ):
                return embeddings
            logger.error("Ollama /api/embed returned invalid or incomplete embeddings payload.")
            return []

        body = response.text
        if _is_ollama_embed_endpoint_unsupported(response.status_code, body):
            logger.info(
                "Ollama host %s returned HTTP %s on /api/embed; falling back to /api/embeddings.",
                host,
                response.status_code,
            )
            _mark_ollama_embed_unsupported(host)
            return _request_ollama_legacy_batch(
                session, chunks, chunk_size=chunk_size, request_timeout=request_timeout
            )

        if "context length" in body.lower():
            if len(chunks) > 1:
                mid = len(chunks) // 2
                left = _request_ollama_embedding_batch(
                    session, chunks[:mid], chunk_size=chunk_size, request_timeout=request_timeout
                )
                if len(left) != mid:
                    return []
                right = _request_ollama_embedding_batch(
                    session, chunks[mid:], chunk_size=chunk_size, request_timeout=request_timeout
                )
                if len(right) != len(chunks) - mid:
                    return []
                return left + right

            single_chunk = chunks[0]
            sub_chunks = _split_overflow_chunk(single_chunk, chunk_size)
            if sub_chunks:
                smaller_chunk = max(1, EMBED_RETRY_MIN_CHUNK, min(chunk_size, len(single_chunk)) // 2)
                sub_vectors = _request_ollama_embedding_batch(
                    session, sub_chunks, chunk_size=smaller_chunk, request_timeout=request_timeout
                )
                if len(sub_vectors) != len(sub_chunks):
                    return []
                averaged = average_embeddings(sub_vectors)
                return [averaged] if averaged else []

        logger.error("Ollama error %s: %s", response.status_code, body)
        return []
    except Exception as exc:
        logger.error("Ollama embedding error: %s", exc)
        return []


def request_embedding_chunks(
    chunks: List[str],
    chunk_size: int = EMBED_CHUNK_SIZE,
    request_timeout: Optional[float] = None,
) -> List[List[float]]:
    if not chunks:
        return []
    session = _get_embed_session()
    batch_size = max(1, EMBED_BATCH_SIZE)
    all_vectors: List[List[float]] = []

    for start in range(0, len(chunks), batch_size):
        batch = chunks[start : start + batch_size]
        batch_vectors: Optional[List[List[float]]] = None
        if VERCEL_API_KEY:
            batch_vectors = _request_vercel_embedding_batch(
                session, batch, request_timeout=request_timeout
            )
        if batch_vectors is None:
            batch_vectors = _request_ollama_embedding_batch(
                session, batch, chunk_size=chunk_size, request_timeout=request_timeout
            )
        if len(batch_vectors) != len(batch):
            return []
        all_vectors.extend(batch_vectors)

    return all_vectors


def request_embedding_chunk(
    text: str,
    chunk_size: int = EMBED_CHUNK_SIZE,
    request_timeout: Optional[float] = None,
) -> List[float]:
    vectors = (
        request_embedding_chunks([text], chunk_size=chunk_size)
        if request_timeout is None
        else request_embedding_chunks([text], chunk_size=chunk_size, request_timeout=request_timeout)
    )
    return vectors[0] if vectors else []


def get_embedding(text: str, request_timeout: Optional[float] = None) -> List[float]:
    chunks = split_embedding_text(text)
    if not chunks:
        return []
    vectors = (
        request_embedding_chunks(chunks)
        if request_timeout is None
        else request_embedding_chunks(chunks, request_timeout=request_timeout)
    )
    if len(vectors) != len(chunks):
        return []
    return average_embeddings(vectors)


def get_cached_embedding(text: str, request_timeout: Optional[float] = None) -> List[float]:
    key = str(text).replace("\x00", "").strip().lower()
    now = time.time()
    with embedding_cache_lock:
        cached = embedding_cache.get(key)
        if cached and now - cached[0] <= EMBED_CACHE_TTL_SECONDS:
            return cached[1]

    leader = False
    with _embedding_inflight_lock:
        entry = _embedding_inflight.get(key)
        if entry is None:
            event = threading.Event()
            holder: list[Optional[List[float]]] = [None]
            _embedding_inflight[key] = (event, holder)
            leader = True
        else:
            event, holder = entry

    if not leader:
        wait_timeout = request_timeout if request_timeout is not None else float(OLLAMA_EMBED_TIMEOUT)
        event.wait(timeout=wait_timeout)
        return holder[0] if holder[0] else []

    try:
        now = time.time()
        with embedding_cache_lock:
            cached = embedding_cache.get(key)
            if cached and now - cached[0] <= EMBED_CACHE_TTL_SECONDS:
                holder[0] = cached[1]
                return cached[1]

        embedding = (
            get_embedding(text)
            if request_timeout is None
            else get_embedding(text, request_timeout=request_timeout)
        )
        if not embedding:
            holder[0] = []
            return []

        with embedding_cache_lock:
            if len(embedding_cache) >= EMBED_CACHE_MAX_ITEMS:
                oldest_key = min(embedding_cache, key=lambda item: embedding_cache[item][0])
                embedding_cache.pop(oldest_key, None)
            embedding_cache[key] = (time.time(), embedding)
        holder[0] = embedding
        return embedding
    finally:
        with _embedding_inflight_lock:
            current = _embedding_inflight.get(key)
            if current is not None and current[0] is event:
                _embedding_inflight.pop(key, None)
        event.set()


_DEFAULT_GET_CACHED_EMBEDDING = get_cached_embedding


# Base timeout covers a single background qwen3-embedding:4b chunk (~1.52s on
# GTX 1660 Ti) plus embedding the query itself.
SEARCH_EMBED_TIMEOUT_MS = _parse_positive_int_env("SEARCH_EMBED_TIMEOUT_MS", 2500) or 2500
SEARCH_EMBED_TIMEOUT_SECONDS = SEARCH_EMBED_TIMEOUT_MS / 1000.0
# Embedding time grows with query length (about 1.3-1.7 ms per character on a
# small GPU). A flat timeout rejects every long prompt, so allow extra time per
# character up to the gateway's 1,000 character query limit.
SEARCH_EMBED_SECONDS_PER_CHAR = 0.0015
SEARCH_EMBED_SCALED_MAX_CHARS = 1000
_embed_slots = threading.BoundedSemaphore(8)
_search_embedding_executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="search-embed")


def get_cached_embedding_with_timeout(
    text: str, timeout_seconds: Optional[float] = None
) -> List[float]:
    """Return a cached embedding, giving up after ``timeout_seconds``.

    By default the timeout is a base allowance plus time for the query length.
    Search paths use this so a slow or unavailable embedding backend
    degrades to lexical-only results instead of blocking the request.
    A timed-out attempt is abandoned; its thread may still populate the
    embedding cache if it eventually succeeds. Failures are not cached.
    """
    key = str(text).replace("\x00", "").strip().lower()
    now = time.time()
    with embedding_cache_lock:
        cached = embedding_cache.get(key)
        if cached and now - cached[0] <= EMBED_CACHE_TTL_SECONDS:
            return cached[1]
    if timeout_seconds is None:
        scaled_chars = min(len(key), SEARCH_EMBED_SCALED_MAX_CHARS)
        timeout = SEARCH_EMBED_TIMEOUT_SECONDS + scaled_chars * SEARCH_EMBED_SECONDS_PER_CHAR
    else:
        timeout = timeout_seconds
    if timeout <= 0:
        return []
    # Coalesce concurrent cache misses onto an existing in-flight leader without
    # consuming another search-embedding slot.
    with _embedding_inflight_lock:
        inflight = _embedding_inflight.get(key)
    if inflight is not None:
        event, holder = inflight
        if event.wait(timeout=timeout):
            return holder[0] if holder[0] else []
        logger.warning(
            "Search embedding timed out after %.3fs; falling back to lexical search", timeout
        )
        return []
    if not _embed_slots.acquire(blocking=False):
        return []
    try:
        if get_cached_embedding is _DEFAULT_GET_CACHED_EMBEDDING:
            request_timeout = max(4.5, timeout + 1.5)
            future = _search_embedding_executor.submit(
                get_cached_embedding, text, request_timeout=request_timeout
            )
        else:
            future = _search_embedding_executor.submit(get_cached_embedding, text)
    except RuntimeError:
        _embed_slots.release()
        return []
    future.add_done_callback(lambda _: _embed_slots.release())
    try:
        return future.result(timeout=timeout) or []
    except FuturesTimeoutError:
        logger.warning(
            "Search embedding timed out after %.3fs; falling back to lexical search", timeout
        )
        return []
    except Exception as exc:
        logger.warning(
            "Search embedding failed (%s); falling back to lexical search", type(exc).__name__
        )
        return []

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

def validate_filter_key(key: str) -> str:
    if not isinstance(key, str):
        raise ValueError("Metadata filter key must be a string")
    cleaned = key.lower()
    if not cleaned or not SAFE_METADATA_KEY_PATTERN.fullmatch(cleaned):
        raise ValueError(f"Invalid metadata filter key: {key!r}")
    if cleaned in DISALLOWED_FILTER_KEYS:
        raise ValueError(f"Disallowed metadata filter key: {cleaned}")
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

def normalize_in_scalar_values(value: Any) -> list[str | int | float | bool]:
    if isinstance(value, (list, tuple, set)):
        items: list[str | int | float | bool] = []
        for item in value:
            if item is None or not isinstance(item, (str, int, float, bool)):
                raise ValueError("Filter operator 'in' values must be non-null scalars")
            if isinstance(item, str):
                text = item.strip()
                if text:
                    items.append(text)
            else:
                items.append(item)
        if not items:
            raise ValueError("Filter operator 'in' requires at least one non-empty value")
        return items
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",") if part.strip()]
        if not items:
            raise ValueError("Filter operator 'in' requires at least one non-empty value")
        return items
    raise ValueError("Filter operator 'in' requires a non-empty list of scalars or comma-separated string")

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
            self.value = normalize_in_scalar_values(self.value)
        elif self.op in ("=", "!="):
            if self.value is not None and not isinstance(self.value, (str, int, float, bool)):
                raise ValueError(f"Filter operator '{self.op}' requires a scalar or null value")
        else:
            if self.value is None or not isinstance(self.value, (str, int, float, bool)):
                raise ValueError(f"Filter operator '{self.op}' requires a non-null scalar value")
        return self

def validate_document_max_chars(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("document_max_chars must be an integer between 1 and 500000")
    if value < 1 or value > 500000:
        raise ValueError("document_max_chars must be between 1 and 500000")
    return value


def validate_recency_decay(value: Any) -> Any:
    if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise ValueError("recency_decay must be a positive number")
    # Range and finiteness are Field constraints; float() would 500 on huge ints.
    return value


class SearchQuery(BaseModel):
    query: str
    category: str
    limit: Optional[int] = 10
    metadata: Optional[Dict[str, Any]] = None
    ef_search: Optional[int] = None
    filters: Optional[List[FilterCriteria]] = None
    recency_decay: Optional[float] = Field(default=None, gt=0.0, allow_inf_nan=False)
    include_inactive: bool = True
    project: Optional[str] = None
    explain: bool = False
    document_max_chars: Optional[int] = None

    @field_validator("metadata")
    @classmethod
    def metadata_is_valid(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return validate_search_metadata(value)

    @field_validator("document_max_chars", mode="before")
    @classmethod
    def document_max_chars_is_valid(cls, value: Any) -> Optional[int]:
        return validate_document_max_chars(value)

    @field_validator("recency_decay", mode="before")
    @classmethod
    def recency_decay_is_valid(cls, value: Any) -> Any:
        return validate_recency_decay(value)

class MultiSearchQuery(BaseModel):
    query: str
    categories: Optional[List[str]] = None
    limit: Optional[int] = 10
    metadata: Optional[Dict[str, Any]] = None
    ef_search: Optional[int] = None
    filters: Optional[List[FilterCriteria]] = None
    recency_decay: Optional[float] = Field(default=None, gt=0.0, allow_inf_nan=False)
    include_inactive: bool = True
    project: Optional[str] = None
    explain: bool = False
    document_max_chars: Optional[int] = None

    @field_validator("metadata")
    @classmethod
    def metadata_is_valid(cls, value: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        return validate_search_metadata(value)

    @field_validator("document_max_chars", mode="before")
    @classmethod
    def document_max_chars_is_valid(cls, value: Any) -> Optional[int]:
        return validate_document_max_chars(value)

    @field_validator("recency_decay", mode="before")
    @classmethod
    def recency_decay_is_valid(cls, value: Any) -> Optional[float]:
        return validate_recency_decay(value)

MAIL_GUARD_FIELDS = ("account", "folder", "uid", "uidvalidity", "message_id",
                     "sender", "subject", "date", "thread_headers_version")


class MemoryUpdate(BaseModel):
    expected_mail: Optional[Dict[str, Optional[str]]] = None
    id: str
    category: str
    content: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    embedding_text: Optional[str] = None
    related_to: Optional[List[str]] = None

class MemorySupersede(BaseModel):
    previous_category: str
    previous_id: str
    content: str
    category: str
    metadata: Optional[Dict[str, Any]] = None
    previous_metadata: Optional[Dict[str, Any]] = None
    embedding_text: Optional[str] = None
    related_to: Optional[List[str]] = None
    inherit_project_scope: bool = True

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


def _mail_text_before(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        raise ValueError("Value must be text")
    return str(value).strip()


def _mail_required_text(value: Any) -> str:
    text = _mail_text_before(value)
    if not text:
        raise ValueError("Value must not be empty")
    return text


def _mail_uid_before(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("UID must be an integer")
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError("UID must be an integer")
        value = int(value)
    if isinstance(value, str):
        value = value.strip()
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("UID must be an integer") from exc


class MailLookupMessage(BaseModel):
    message_id: str
    folder: str = ""
    uid: int = 0
    uidvalidity: str = ""

    @field_validator("message_id", "folder", "uidvalidity", mode="before")
    @classmethod
    def _text_fields(cls, value: Any) -> str:
        return _mail_text_before(value)

    @field_validator("uid", mode="before")
    @classmethod
    def _uid_field(cls, value: Any) -> int:
        if value is None or value == "":
            return 0
        return _mail_uid_before(value)


class MailLookupRequest(BaseModel):
    account: str
    messages: List[MailLookupMessage] = Field(default_factory=list, max_length=50)

    @field_validator("account", mode="before")
    @classmethod
    def _account_field(cls, value: Any) -> str:
        return _mail_required_text(value)


class MailRelocateRequest(BaseModel):
    previous: Optional[MailLookupMessage] = None
    account: str
    memory_id: str
    message_id: str
    folder: str
    uid: int
    uidvalidity: str

    @field_validator("account", "message_id", "folder", "uidvalidity", mode="before")
    @classmethod
    def _required_text_fields(cls, value: Any) -> str:
        return _mail_required_text(value)

    @field_validator("memory_id", mode="before")
    @classmethod
    def _memory_id_field(cls, value: Any) -> str:
        text = _mail_required_text(value)
        if text.lower().startswith("emails:"):
            text = text[len("emails:"):].strip()
        if not text:
            raise ValueError("Value must not be empty")
        return text

    @field_validator("uid", mode="before")
    @classmethod
    def _uid_field(cls, value: Any) -> int:
        return _mail_uid_before(value)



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
    if columns:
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
            if "embedding_status" in existing_cols:
                embedding_conditions = [
                    "(embedding IS NULL AND COALESCE(LOWER(embedding_status), 'pending') != 'failed')",
                    "(LOWER(embedding_status) IN ('pending', 'retry', 'processing') OR embedding_status IS NULL)",
                ]
                embedding_where = f"{EMBEDDING_QUEUE_INDEX_PREDICATE_SQL} AND ({' OR '.join(embedding_conditions)})"
            else:
                embedding_where = "embedding IS NULL"
            embedding_expr = f"(SELECT COUNT(*) FROM {table_name} WHERE {embedding_where})"
        else:
            embedding_expr = "0"

        if "needs_enrichment" in existing_cols:
            enrichment_expr = (
                f"(SELECT COUNT(*) FROM {table_name} "
                f"WHERE LOWER(COALESCE(needs_enrichment, 'false')) IN ('true', '1', 'yes'))"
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

def _use_document_tsv_lexical_query(table_name: str, existing_cols: set[str]) -> bool:
    if "document_tsv" not in existing_cols:
        return False
    with schema_cache_lock:
        cached = schema_cache.get(table_name)
        if cached is None or not cached[1] or "document_tsv" not in cached[0]:
            return True
        return lexical_index_mode_cache.get(table_name) != "expression"


def table_search_metadata(cur, table_name: str) -> tuple[set[str], bool]:
    with schema_cache_lock:
        cached = schema_cache.get(table_name)
        cached_mode = lexical_index_mode_cache.get(table_name)
    if cached and cached[1] and not ("document_tsv" in cached[0] and cached_mode == "expression"):
        return cached
    cur.execute("SELECT to_regclass(%s) AS table_ref", (table_name,))
    if not cur.fetchone()["table_ref"]:
        return set(), False
    columns = existing_columns(cur, table_name)
    tsv_index_name = f"{table_name}_document_tsv_gin_idx"
    legacy_index_name = f"{table_name}_document_50k_simple_tsv_idx"
    lexical_ready = False
    lexical_mode = "expression"
    if "document_tsv" in columns:
        cur.execute(
            """SELECT i.indisvalid AND i.indisready AS ready
               FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
               WHERE c.relname = %s""",
            (tsv_index_name,),
        )
        row = cur.fetchone()
        if row and row["ready"]:
            lexical_ready = True
            lexical_mode = "document_tsv"
        else:
            # Partial or interrupted migration: document_tsv column exists, but its GIN index
            # is missing or invalid. Fall back to the legacy expression index if still valid
            # so lexical search remains online without falling back to a sequential scan.
            cur.execute(
                """SELECT i.indisvalid AND i.indisready AS ready
                   FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                   WHERE c.relname = %s""",
                (legacy_index_name,),
            )
            legacy_row = cur.fetchone()
            if legacy_row and legacy_row["ready"]:
                lexical_ready = True
                lexical_mode = "expression"
    else:
        cur.execute(
            """SELECT i.indisvalid AND i.indisready AS ready
               FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
               WHERE c.relname = %s""",
            (legacy_index_name,),
        )
        row = cur.fetchone()
        lexical_ready = bool(row and row["ready"])
        lexical_mode = "expression"
    value = (columns, lexical_ready)
    with schema_cache_lock:
        schema_cache[table_name] = value
        if lexical_ready:
            lexical_index_mode_cache[table_name] = lexical_mode
        else:
            lexical_index_mode_cache.pop(table_name, None)
    return value

_METADATA_JSONB_BUILD_MAX_PAIRS = 40


def metadata_projection_for_columns(columns: set[str], alias: str = "t") -> str:
    excluded = {"id", "document", "document_tsv", "embedding", *INTERNAL_METADATA_KEYS}
    included = sorted(column for column in columns if column not in excluded)
    if not included:
        return "'{}'::jsonb AS metadata"
    # Postgres FUNC_MAX_ARGS = 100 (max 50 key/value pairs per jsonb_build_object).
    objects = [
        "jsonb_build_object("
        + ", ".join(
            f"'{column}', {alias}.{column}"
            for column in included[i : i + _METADATA_JSONB_BUILD_MAX_PAIRS]
        )
        + ")"
        for i in range(0, len(included), _METADATA_JSONB_BUILD_MAX_PAIRS)
    ]
    return f"jsonb_strip_nulls({' || '.join(objects)}) AS metadata"

def _new_search_generation_token() -> str:
    return f"{time.time_ns()}-{secrets.token_hex(8)}"


def _search_generation_key(category: str) -> str:
    return f"{SEARCH_GEN_KEY_PREFIX}{category}"


def _normalize_invalidation_categories(
    categories: Optional[Union[str, Iterable[str]]] = None,
) -> list[str]:
    if categories is None:
        return sorted(ALLOWED_CATEGORIES)
    raw = [categories] if isinstance(categories, str) else list(categories)
    return list(dict.fromkeys(str(cat).strip() for cat in raw if str(cat).strip()))


def _local_search_generation_tokens_locked(categories: list[str]) -> Dict[str, Any]:
    tokens = {cat: local_search_generations.get(cat, "0") for cat in categories}
    return {"mode": "local", "generation": search_generation, "tokens": tokens}


def _local_search_generation_tokens(categories: list[str]) -> Dict[str, Any]:
    with search_cache_lock:
        return _local_search_generation_tokens_locked(categories)


def _redis_in_cooldown(now: Optional[float] = None) -> bool:
    current = time.monotonic() if now is None else now
    with search_cache_lock:
        return current < redis_cooldown_until


def _mark_redis_failure_locked(now: Optional[float] = None) -> None:
    global redis_cooldown_until, _redis_recovery_epoch
    current = time.monotonic() if now is None else now
    redis_cooldown_until = max(redis_cooldown_until, current + REDIS_FAILURE_COOLDOWN_SECONDS)
    _redis_recovery_epoch += 1


def _mark_redis_failure(now: Optional[float] = None) -> None:
    with search_cache_lock:
        _mark_redis_failure_locked(now)


def _reset_redis_cooldown() -> None:
    global redis_cooldown_until
    with search_cache_lock:
        redis_cooldown_until = 0.0


def _is_valid_dirty_category(category: str) -> bool:
    return bool(SAFE_CATEGORY.fullmatch(category)) and category in ALLOWED_CATEGORIES


def _mark_dirty_search_categories_locked(categories: Iterable[str]) -> None:
    global _redis_recovery_epoch
    marked = False
    for category in categories:
        if _is_valid_dirty_category(category):
            pending_dirty_search_categories.add(category)
            _pending_dirty_search_versions[category] = _pending_dirty_search_versions.get(category, 0) + 1
            marked = True
    if marked:
        _redis_recovery_epoch += 1


def _flush_pending_dirty_search_categories(
    extra_categories: Optional[Iterable[str]] = None,
) -> bool:
    if not redis_client:
        return False
    extra = [cat for cat in (extra_categories or ()) if _is_valid_dirty_category(cat)]
    with search_cache_lock:
        if time.monotonic() < redis_cooldown_until:
            if extra:
                _mark_dirty_search_categories_locked(extra)
            return False
        pending_snapshot = sorted(pending_dirty_search_categories)
        ordered = list(dict.fromkeys([*extra, *pending_snapshot]))
        if not ordered:
            return True
        versions = {cat: _pending_dirty_search_versions.get(cat, 0) for cat in ordered}

    for idx, category in enumerate(ordered):
        try:
            redis_client.set(_search_generation_key(category), _new_search_generation_token())
        except Exception as exc:
            with search_cache_lock:
                _mark_redis_failure_locked()
                _mark_dirty_search_categories_locked(ordered[idx:])
            logger.warning("Redis cache invalidation failed for category=%s: %s", category, exc)
            return False
        with search_cache_lock:
            if _pending_dirty_search_versions.get(category, 0) == versions[category]:
                pending_dirty_search_categories.discard(category)
                _pending_dirty_search_versions.pop(category, None)

    with search_cache_lock:
        if time.monotonic() < redis_cooldown_until or pending_dirty_search_categories:
            return False
    return True


def _get_search_generation_tokens(categories: list[str]) -> tuple[Dict[str, Any], bool]:
    unique_categories = list(dict.fromkeys(categories))
    if not redis_client or _redis_in_cooldown():
        return _local_search_generation_tokens(unique_categories), False
    if not _flush_pending_dirty_search_categories():
        return _local_search_generation_tokens(unique_categories), False

    with search_cache_lock:
        if time.monotonic() < redis_cooldown_until or pending_dirty_search_categories:
            return _local_search_generation_tokens_locked(unique_categories), False
        recovery_epoch = _redis_recovery_epoch

    if not unique_categories:
        return {"mode": "redis", "tokens": {}}, True

    gen_keys = [_search_generation_key(cat) for cat in unique_categories]
    try:
        raw_values = redis_client.mget(gen_keys)
        if raw_values is None or len(raw_values) != len(unique_categories):
            raise ValueError("Unexpected Redis MGET response length")

        tokens: dict[str, str] = {}
        for cat, gen_key, raw_val in zip(unique_categories, gen_keys, raw_values):
            if isinstance(raw_val, bytes):
                val = raw_val.decode("utf-8")
            else:
                val = raw_val
            if not val:
                candidate = _new_search_generation_token()
                created = redis_client.set(gen_key, candidate, nx=True)
                if created:
                    val = candidate
                else:
                    existing = redis_client.get(gen_key)
                    if isinstance(existing, bytes):
                        existing = existing.decode("utf-8")
                    val = existing if existing else candidate
            tokens[cat] = str(val)

        with search_cache_lock:
            if (
                time.monotonic() < redis_cooldown_until
                or pending_dirty_search_categories
                or _redis_recovery_epoch != recovery_epoch
            ):
                return _local_search_generation_tokens_locked(unique_categories), False
        return {"mode": "redis", "tokens": tokens}, True
    except Exception as exc:
        _mark_redis_failure()
        logger.warning("Redis generation token lookup failed: %s", exc)
        return _local_search_generation_tokens(unique_categories), False


def invalidate_search_cache(categories: Optional[Union[str, Iterable[str]]] = None):
    global search_generation, _queue_status_cache
    with _queue_status_cache_lock:
        _queue_status_cache = None
    target_categories = _normalize_invalidation_categories(categories)
    with search_cache_lock:
        if categories is None:
            search_generation += 1
            local_search_generations.clear()
            search_cache.clear()
        else:
            for category in target_categories:
                local_search_generations[category] = _new_search_generation_token()
            if target_categories:
                target_set = set(target_categories)
                stale_keys = [
                    cache_key
                    for cache_key, entry in search_cache.items()
                    if len(entry) >= 3 and entry[2] and not entry[2].isdisjoint(target_set)
                ]
                for stale_key in stale_keys:
                    search_cache.pop(stale_key, None)

    if redis_client:
        _flush_pending_dirty_search_categories(target_categories)


def search_cache_key(
    data: MultiSearchQuery,
    categories: list[str],
    limit: int,
    generation_tokens: Optional[Dict[str, Any]] = None,
) -> str:
    if generation_tokens is None:
        generation_tokens, _ = _get_search_generation_tokens(categories)
    payload = json.dumps(
        [
            generation_tokens,
            EPHEMERAL_RECALL_DAYS,
            data.model_dump(mode="json") if hasattr(data, "model_dump") else data.dict(),
            categories,
            limit,
        ],
        sort_keys=True,
        separators=(",", ":"),
    )
    return "memorex:search:" + hashlib.sha256(payload.encode()).hexdigest()


def get_cached_search(key: str, *, use_redis: bool = True) -> Optional[Dict[str, Any]]:
    now = time.time()
    with search_cache_lock:
        cached = search_cache.get(key)
        if cached:
            if now - cached[0] <= SEARCH_RESULT_CACHE_TTL_SECONDS:
                return cached[1]
            search_cache.pop(key, None)
    if use_redis and redis_client and not _redis_in_cooldown():
        try:
            value = redis_client.get(key)
            return json.loads(value) if value else None
        except Exception as exc:
            _mark_redis_failure()
            logger.warning("Redis cache read failed: %s", exc)
    return None


def put_cached_search(
    key: str,
    value: Dict[str, Any],
    *,
    use_redis: bool = True,
    categories: Optional[Iterable[str]] = None,
):
    entry_categories: Optional[frozenset[str]] = None
    if categories is not None:
        raw_categories = [categories] if isinstance(categories, str) else categories
        cleaned_categories = frozenset(str(cat).strip() for cat in raw_categories if str(cat).strip())
        entry_categories = cleaned_categories or None
    now = time.time()
    with search_cache_lock:
        if len(search_cache) >= SEARCH_RESULT_CACHE_MAX_ITEMS and key not in search_cache:
            expired_keys = [
                cache_key
                for cache_key, entry in search_cache.items()
                if now - entry[0] > SEARCH_RESULT_CACHE_TTL_SECONDS
            ]
            for expired_key in expired_keys:
                search_cache.pop(expired_key, None)
            if search_cache and len(search_cache) >= SEARCH_RESULT_CACHE_MAX_ITEMS:
                oldest = min(search_cache, key=lambda item: search_cache[item][0])
                search_cache.pop(oldest, None)
        search_cache[key] = (now, value, entry_categories)
    if use_redis and redis_client and not _redis_in_cooldown():
        try:
            redis_client.setex(key, SEARCH_RESULT_CACHE_TTL_SECONDS, json.dumps(value))
        except Exception as exc:
            _mark_redis_failure()
            logger.warning("Redis cache write failed: %s", exc)

def safe_metadata_key(key: str) -> Optional[str]:
    safe_key = "".join([char for char in key if char.isalnum() or char == "_"]).lower()
    if (
        not safe_key
        or safe_key in INTERNAL_METADATA_KEYS
        or safe_key in BASE_TABLE_COLUMNS
        or safe_key == "document_tsv"
    ):
        return None
    return safe_key


def normalize_lifecycle_status_write_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    cleaned = sanitize(str(value)).strip().lower()
    return cleaned or None


def _sync_response_lifecycle_status(
    response_metadata: Dict[str, Any],
    sanitized_metadata: Dict[str, Any],
) -> Dict[str, Any]:
    if "lifecycle_status" not in sanitized_metadata:
        return response_metadata
    synced = {
        k: v
        for k, v in response_metadata.items()
        if safe_metadata_key(k) != "lifecycle_status"
    }
    normalized_status = sanitized_metadata["lifecycle_status"]
    if normalized_status is not None:
        synced["lifecycle_status"] = normalized_status
    return synced


def sanitize_metadata_columns(
    metadata: Optional[Dict[str, Any]],
    *,
    category: Optional[str] = None,
) -> Dict[str, Any]:
    sanitized: Dict[str, Any] = {}
    for k, v in (metadata or {}).items():
        safe_key = safe_metadata_key(k)
        if not safe_key:
            continue
        if safe_key == "lifecycle_status":
            sanitized[safe_key] = normalize_lifecycle_status_write_value(v)
        elif category == "emails" and safe_key == "message_id":
            sanitized[safe_key] = normalize_message_id(v)
        elif category == "emails" and safe_key == "uidvalidity":
            sanitized[safe_key] = normalize_uidvalidity(v)
        else:
            sanitized[safe_key] = normalize_metadata_value(v)
    return sanitized

VALID_LIFECYCLE_STATUSES = frozenset({"active", "archived", "forgotten", "superseded", "expired"})

def normalize_lifecycle_status(lifecycle_status: Optional[str]) -> Optional[str]:
    if lifecycle_status is None:
        return None
    if not isinstance(lifecycle_status, str):
        raise ValueError("lifecycle_status must be one of: active, archived, forgotten, superseded, expired")
    normalized = lifecycle_status.strip().lower()
    if not normalized:
        return None
    if normalized not in VALID_LIFECYCLE_STATUSES:
        raise ValueError("lifecycle_status must be one of: active, archived, forgotten, superseded, expired")
    return normalized

def active_lifecycle_clause(existing_cols: set[str], include_inactive: bool, alias: str = "t") -> Optional[str]:
    if include_inactive:
        return None
    clauses: list[str] = []
    if "lifecycle_status" in existing_cols:
        clauses.append(f"({alias}.lifecycle_status IS NULL OR {alias}.lifecycle_status = 'active')")
    if "superseded_by_id" in existing_cols:
        clauses.append(f"({alias}.superseded_by_id IS NULL OR btrim({alias}.superseded_by_id) = '')")
    if not clauses:
        return None
    return " AND ".join(clauses)

def lifecycle_status_predicate(
    existing_cols: set[str],
    lifecycle_status: str,
    alias: str = "t",
) -> tuple[list[str], list[Any], bool]:
    """Translate a normalized five-state lifecycle_status into SQL clauses, params, and unsatisfiable flag."""
    clauses: list[str] = []
    vals: list[Any] = []
    if lifecycle_status == "active":
        if EPHEMERAL_RECALL_DAYS and {"retention", "created_at"} <= existing_cols:
            clauses.append(
                f"({alias}.retention IS DISTINCT FROM 'ephemeral' OR CASE "
                f"WHEN {alias}.created_at ~ '^[0-9]{{1,12}}([.][0-9]+)?$' "
                f"THEN {alias}.created_at::double precision >= extract(epoch from now()) - %s "
                "ELSE TRUE END)"
            )
            vals.append(EPHEMERAL_RECALL_DAYS * 86400)
        lifecycle_clause = active_lifecycle_clause(existing_cols, False, alias=alias)
        if lifecycle_clause:
            clauses.append(lifecycle_clause)
        return clauses, vals, False
    if lifecycle_status == "archived":
        if "lifecycle_status" not in existing_cols:
            return [], [], True
        clauses.append(f"{alias}.lifecycle_status = %s")
        vals.append("archived")
        if "superseded_by_id" in existing_cols:
            clauses.append(f"({alias}.superseded_by_id IS NULL OR btrim({alias}.superseded_by_id) = '')")
        return clauses, vals, False
    if lifecycle_status == "forgotten":
        if "lifecycle_status" not in existing_cols:
            return [], [], True
        clauses.append(f"{alias}.lifecycle_status = %s")
        vals.append("forgotten")
        return clauses, vals, False
    if lifecycle_status == "superseded":
        has_status = "lifecycle_status" in existing_cols
        has_superseded_by = "superseded_by_id" in existing_cols
        if not has_status and not has_superseded_by:
            return [], [], True
        if has_status and has_superseded_by:
            clauses.append(f"{alias}.lifecycle_status IS DISTINCT FROM 'forgotten'")
            clauses.append(
                f"(({alias}.superseded_by_id IS NOT NULL AND btrim({alias}.superseded_by_id) <> '') "
                f"OR {alias}.lifecycle_status = 'superseded')"
            )
        elif has_superseded_by:
            clauses.append(f"({alias}.superseded_by_id IS NOT NULL AND btrim({alias}.superseded_by_id) <> '')")
        else:
            clauses.append(f"{alias}.lifecycle_status = 'superseded'")
        return clauses, vals, False
    if lifecycle_status == "expired":
        if not EPHEMERAL_RECALL_DAYS or EPHEMERAL_RECALL_DAYS <= 0 or not ({"retention", "created_at"} <= existing_cols):
            return [], [], True
        lifecycle_clause = active_lifecycle_clause(existing_cols, False, alias=alias)
        if lifecycle_clause:
            clauses.append(lifecycle_clause)
        clauses.append(f"{alias}.retention = 'ephemeral'")
        clauses.append(
            f"(CASE WHEN {alias}.created_at ~ '^[0-9]{{1,12}}([.][0-9]+)?$' "
            f"THEN {alias}.created_at::double precision < extract(epoch from now()) - %s "
            "ELSE FALSE END)"
        )
        vals.append(EPHEMERAL_RECALL_DAYS * 86400)
        return clauses, vals, False
    raise ValueError("lifecycle_status must be one of: active, archived, forgotten, superseded, expired")


def _require_lifecycle_status(value: Any) -> str:
    normalized = normalize_lifecycle_status(value)
    if normalized is None:
        raise ValueError("lifecycle_status must be one of: active, archived, forgotten, superseded, expired")
    return normalized


def _compile_lifecycle_status_filter(
    existing_cols: set[str],
    op: str,
    value: Any,
    alias: str = "t",
) -> tuple[list[str], list[Any], bool]:
    if op == "=":
        normalized_status = _require_lifecycle_status(value)
        return lifecycle_status_predicate(existing_cols, normalized_status, alias=alias)
    if op == "!=":
        normalized_status = _require_lifecycle_status(value)
        status_clauses, status_vals, status_unsatisfiable = lifecycle_status_predicate(
            existing_cols, normalized_status, alias=alias
        )
        if status_unsatisfiable:
            return [], [], False
        if not status_clauses:
            return [], [], True
        return [f"(({' AND '.join(status_clauses)}) IS NOT TRUE)"], status_vals, False
    if op == "in":
        in_items = normalize_in_scalar_values(value)
        normalized_states = list(dict.fromkeys(_require_lifecycle_status(item) for item in in_items))
        or_branches: list[tuple[list[str], list[Any]]] = []
        for state in normalized_states:
            status_clauses, status_vals, status_unsatisfiable = lifecycle_status_predicate(
                existing_cols, state, alias=alias
            )
            if status_unsatisfiable:
                continue
            if not status_clauses:
                return [], [], False
            or_branches.append((status_clauses, status_vals))
        if not or_branches:
            return [], [], True
        if len(or_branches) == 1:
            return or_branches[0][0], or_branches[0][1], False
        branch_sqls = [
            f"({' AND '.join(branch_clauses)})" if len(branch_clauses) > 1 else branch_clauses[0]
            for branch_clauses, _ in or_branches
        ]
        combined_vals: list[Any] = []
        for _, branch_vals in or_branches:
            combined_vals.extend(branch_vals)
        return [f"({' OR '.join(branch_sqls)})"], combined_vals, False
    raise ValueError(
        f"Filter operator '{op}' is not supported for lifecycle_status; supported operators: =, !=, in"
    )

NUMERIC_METADATA_REGEX = r"^-?(0|[1-9][0-9]*)([.][0-9]+)?([eE][+-]?[0-9]{1,4})?$"
NUMERIC_METADATA_PATTERN = re.compile(NUMERIC_METADATA_REGEX)
CUSTOM_KEY_NUMERIC_METADATA_PATTERN = re.compile(
    r"^-?(0|[1-9][0-9]*)([.][0-9]+)?([eE][+-][0-9]{1,4})?$"
)
NUMERIC_METADATA_KEYS = frozenset({"score", "confidence", "importance", "priority", "delta"})
NUMERIC_RANGE_OPERATORS = frozenset({">", ">=", "<", "<="})

def parse_numeric_filter_value(value: Any, key: str, *, allow_any_key: bool = False) -> Optional[str]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return str(value) if math.isfinite(value) else None
    # Keep exact matches for numeric-looking string identifiers, e.g. project names,
    # while parsing canonical numeric strings for ordered range comparisons on any key.
    if isinstance(value, str):
        trimmed = value.strip()
        if not trimmed:
            return None
        if key in NUMERIC_METADATA_KEYS:
            if NUMERIC_METADATA_PATTERN.fullmatch(trimmed):
                return trimmed
        elif allow_any_key:
            if CUSTOM_KEY_NUMERIC_METADATA_PATTERN.fullmatch(trimmed):
                return trimmed
    return None

def _numeric_guarded_predicate(col_expr: str, op: str) -> str:
    trimmed_col = f"btrim({col_expr})"
    if op == "!=":
        return (
            f"(CASE WHEN {trimmed_col} ~ '{NUMERIC_METADATA_REGEX}' "
            f"THEN {trimmed_col}::numeric IS DISTINCT FROM %s::numeric ELSE TRUE END)"
        )
    if op == "in":
        return (
            f"(CASE WHEN {trimmed_col} ~ '{NUMERIC_METADATA_REGEX}' "
            f"THEN {trimmed_col}::numeric = ANY(%s::numeric[]) ELSE FALSE END)"
        )
    return (
        f"(CASE WHEN {trimmed_col} ~ '{NUMERIC_METADATA_REGEX}' "
        f"THEN {trimmed_col}::numeric {op} %s::numeric ELSE FALSE END)"
    )

def parse_boolean_filter_value(value: Any) -> Optional[str]:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        trimmed = value.strip().lower()
        if trimmed in ("true", "false"):
            return trimmed
    return None

def _expand_mixed_boolean_in_values(in_vals: list[str], bool_in_vals: list[Optional[str]]) -> list[str]:
    expanded: list[str] = []
    seen: set[str] = set()
    for raw_item, bool_item in zip(in_vals, bool_in_vals):
        candidates = (bool_item, bool_item.capitalize()) if bool_item is not None else (raw_item,)
        for candidate in candidates:
            if candidate not in seen:
                seen.add(candidate)
                expanded.append(candidate)
    return expanded

def _escape_like_pattern(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

def _project_key_sql(lowered: str) -> str:
    # Agents write the same project as "feed-me-maybe" or "Feed Me Maybe".
    # Keep in step with project_key() in agent-gateway/main.py.
    return f"translate(replace({lowered}, '&', 'and'), ' ._-', '')"


def project_key_expressions_sql(existing_cols: set[str], alias: str = "") -> Optional[tuple[str, str]]:
    """(basename, full) project-key hashes, shared by the filter and its indexes.

    md5 keeps btree entries small: project values are unbounded text.
    """
    prefix = f"{alias}." if alias else ""
    fields = [f"NULLIF(btrim({prefix}{key}), '')" for key in
              ("project", "repo", "repository", "enrichment_project") if key in existing_cols]
    if not fields:
        return None
    full_scope = f"lower(coalesce({', '.join(fields)}))"
    basename_scope = f"regexp_replace({full_scope}, '^.*/', '')"
    return f"md5({_project_key_sql(basename_scope)})", f"md5({_project_key_sql(full_scope)})"


def build_metadata_where(metadata: Optional[Dict[str, Any]], filters: Optional[List[FilterCriteria]], existing_cols: set[str], alias: str = "t", include_inactive: bool = True, project: Optional[str] = None, lifecycle_status: Optional[str] = None) -> tuple[str, list[Any]]:
    where_clauses: list[str] = []
    where_vals: list[Any] = []
    unsatisfiable = False
    has_explicit_lifecycle_filter = False
    if project is not None:
        # Prefer explicit scope over inferred enrichment. Never drop a filter
        # simply because this category has no matching metadata columns.
        project_exprs = project_key_expressions_sql(existing_cols, alias=alias)
        if project_exprs is None:
            unsatisfiable = True
        else:
            basename_expr, full_expr = project_exprs
            project_expr = full_expr if "/" in project else basename_expr
            where_clauses.append(f"{project_expr} = md5({_project_key_sql('lower(%s)')})")
            where_vals.append(project)
    if metadata:
        for key, value in metadata.items():
            safe_key = validate_filter_key(key)
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ValueError(f"Metadata filter value must be scalar: {key}")
            if safe_key == "lifecycle_status":
                has_explicit_lifecycle_filter = True
                status_clauses, status_vals, status_unsatisfiable = _compile_lifecycle_status_filter(
                    existing_cols, "=", value, alias=alias
                )
                if status_unsatisfiable:
                    unsatisfiable = True
                else:
                    where_clauses.extend(status_clauses)
                    where_vals.extend(status_vals)
                continue
            if safe_key not in existing_cols:
                if value is not None:
                    unsatisfiable = True
                continue
            if value is None:
                where_clauses.append(f"{alias}.{safe_key} IS NULL")
            else:
                numeric_val = parse_numeric_filter_value(value, safe_key)
                if numeric_val is not None:
                    where_clauses.append(_numeric_guarded_predicate(f"{alias}.{safe_key}", "="))
                    where_vals.append(numeric_val)
                else:
                    bool_val = parse_boolean_filter_value(value)
                    if bool_val is not None:
                        where_clauses.append(f"LOWER({alias}.{safe_key}) = %s")
                        where_vals.append(bool_val)
                    else:
                        where_clauses.append(f"{alias}.{safe_key} = %s")
                        where_vals.append(str(value))

    if filters:
        for f in filters:
            safe_key = validate_filter_key(f.key)
            op = validate_filter_operator(f.op)
            if safe_key == "lifecycle_status":
                has_explicit_lifecycle_filter = True
                status_clauses, status_vals, status_unsatisfiable = _compile_lifecycle_status_filter(
                    existing_cols, op, f.value, alias=alias
                )
                if status_unsatisfiable:
                    unsatisfiable = True
                else:
                    where_clauses.extend(status_clauses)
                    where_vals.extend(status_vals)
                continue
            if op == "in":
                in_vals = normalize_in_values(f.value)
                if safe_key not in existing_cols:
                    unsatisfiable = True
                    continue
                numeric_in_vals = [parse_numeric_filter_value(item, safe_key) for item in in_vals]
                if isinstance(f.value, (list, tuple, set)) and all(type(v) in (int, float) for v in f.value):
                    numeric_in_vals = [parse_numeric_filter_value(item, safe_key) for item in f.value]
                if all(item is not None for item in numeric_in_vals):
                    where_clauses.append(_numeric_guarded_predicate(f"{alias}.{safe_key}", "in"))
                    where_vals.append(numeric_in_vals)
                else:
                    bool_in_vals = [parse_boolean_filter_value(item) for item in in_vals]
                    if all(item is not None for item in bool_in_vals):
                        where_clauses.append(f"LOWER({alias}.{safe_key}) = ANY(%s)")
                        where_vals.append(list(dict.fromkeys(bool_in_vals)))
                    elif any(item is not None for item in bool_in_vals):
                        where_clauses.append(f"{alias}.{safe_key} = ANY(%s)")
                        where_vals.append(_expand_mixed_boolean_in_values(in_vals, bool_in_vals))
                    else:
                        where_clauses.append(f"{alias}.{safe_key} = ANY(%s)")
                        where_vals.append(in_vals)
            elif op == "!=":
                if f.value is not None and not isinstance(f.value, (str, int, float, bool)):
                    raise ValueError("Filter operator '!=' requires a scalar or null value")
                if safe_key not in existing_cols:
                    if f.value is None:
                        unsatisfiable = True
                    continue
                numeric_val = parse_numeric_filter_value(f.value, safe_key)
                if numeric_val is not None:
                    where_clauses.append(_numeric_guarded_predicate(f"{alias}.{safe_key}", "!="))
                    where_vals.append(numeric_val)
                else:
                    bool_val = parse_boolean_filter_value(f.value)
                    if bool_val is not None:
                        where_clauses.append(f"LOWER({alias}.{safe_key}) IS DISTINCT FROM %s")
                        where_vals.append(bool_val)
                    else:
                        where_clauses.append(f"{alias}.{safe_key} IS DISTINCT FROM %s")
                        where_vals.append(None if f.value is None else str(f.value))
            elif op == "contains":
                if f.value is None or not isinstance(f.value, (str, int, float, bool)):
                    raise ValueError("Filter operator 'contains' requires a non-null scalar value")
                if safe_key not in existing_cols:
                    unsatisfiable = True
                    continue
                where_clauses.append(f"{alias}.{safe_key} ILIKE %s ESCAPE '\\'")
                where_vals.append(f"%{_escape_like_pattern(f.value)}%")
            elif op == "=":
                if f.value is not None and not isinstance(f.value, (str, int, float, bool)):
                    raise ValueError("Filter operator '=' requires a scalar or null value")
                if safe_key not in existing_cols:
                    if f.value is not None:
                        unsatisfiable = True
                    continue
                if f.value is None:
                    where_clauses.append(f"{alias}.{safe_key} IS NULL")
                else:
                    numeric_val = parse_numeric_filter_value(f.value, safe_key)
                    if numeric_val is not None:
                        where_clauses.append(_numeric_guarded_predicate(f"{alias}.{safe_key}", "="))
                        where_vals.append(numeric_val)
                    else:
                        bool_val = parse_boolean_filter_value(f.value)
                        if bool_val is not None:
                            where_clauses.append(f"LOWER({alias}.{safe_key}) = %s")
                            where_vals.append(bool_val)
                        else:
                            where_clauses.append(f"{alias}.{safe_key} = %s")
                            where_vals.append(str(f.value))
            else:
                if f.value is None or not isinstance(f.value, (str, int, float, bool)):
                    raise ValueError(f"Filter operator '{op}' requires a non-null scalar value")
                if safe_key not in existing_cols:
                    unsatisfiable = True
                    continue
                numeric_val = parse_numeric_filter_value(
                    f.value,
                    safe_key,
                    allow_any_key=op in NUMERIC_RANGE_OPERATORS,
                )
                if numeric_val is not None:
                    where_clauses.append(_numeric_guarded_predicate(f"{alias}.{safe_key}", op))
                    where_vals.append(numeric_val)
                else:
                    where_clauses.append(f"{alias}.{safe_key} {op} %s")
                    where_vals.append(str(f.value))

    if unsatisfiable:
        return ("WHERE FALSE", [])
    normalized_lifecycle_status = normalize_lifecycle_status(lifecycle_status)
    if normalized_lifecycle_status is not None:
        status_clauses, status_vals, status_unsatisfiable = lifecycle_status_predicate(
            existing_cols, normalized_lifecycle_status, alias=alias
        )
        if status_unsatisfiable:
            return ("WHERE FALSE", [])
        where_clauses.extend(status_clauses)
        where_vals.extend(status_vals)
    elif not has_explicit_lifecycle_filter:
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

def _iter_lexical_tokens(text: str) -> Iterable[str]:
    start: Optional[int] = None
    for idx, ch in enumerate(text):
        if ch.isalnum():
            if start is None:
                start = idx
        elif start is not None:
            yield text[start:idx]
            start = None
    if start is not None:
        yield text[start:]

def build_lexical_tsquery(query_text: str) -> str:
    terms = _lexical_query_terms(query_text)
    # Short words such as "re" or "id" match much of the email table and can push
    # the whole query past its timeout, so search them only when nothing longer exists.
    terms = [term for term in terms if not _is_short_ascii_term(term)] or terms
    return " | ".join(term if _is_short_ascii_term(term) else f"{term}:*" for term in terms)

# Code identifiers: snake_case, slash paths, dotted names with letters (allowing hyphens inside
# paths/filenames like scripts/pilot-jobs.sh), or camelCase. Rejects standalone hyphenated prose
# (read-only), ISO dates (2026-12-21), numeric versions (3.12), known dotted abbreviations
# (e.g., i.e.), common prose slash pairs (read/write, CI/CD), and mixed-case tech brand names.
CODE_IDENTIFIER_PATTERN = re.compile(
    r"(?=[0-9_./-]*[A-Za-z])[A-Za-z0-9]+(?:-+[A-Za-z0-9]+)*[_./]+[A-Za-z0-9]+(?:[_./-]+[A-Za-z0-9]+)*"
    r"|[A-Za-z]*[a-z][A-Z][A-Za-z0-9]*"
)

_PROSE_DOTTED_ABBREVIATIONS = frozenset({"a.m", "e.g", "i.e", "n.b", "p.m", "u.k", "u.s"})
_PROSE_SLASH_PAIRS = frozenset(
    {"and/or", "ci/cd", "input/output", "on/off", "read/write", "true/false", "yes/no"}
)

_PROSE_MIXED_CASE_TECH_NAMES = frozenset(
    {
        "postgresql",
        "fastapi",
        "github",
        "gitlab",
        "javascript",
        "typescript",
        "graphql",
        "mysql",
        "sqlite",
        "mongodb",
        "pytorch",
        "openai",
        "macos",
        "ios",
        "devops",
        "grpc",
    }
)


def _is_code_identifier(token: str) -> bool:
    if not token:
        return False
    if "." in token and token.lower().rstrip(".") in _PROSE_DOTTED_ABBREVIATIONS:
        return False
    if token.lower() in _PROSE_SLASH_PAIRS:
        return False
    if "_" not in token and "." not in token and "/" not in token:
        if token.lower() in _PROSE_MIXED_CASE_TECH_NAMES:
            return False
    return True


def build_identifier_tsquery(query_text: str) -> str:
    """Match identifiers as exact phrases.

    Their separate words appear in too many files to rank quickly or usefully.
    """
    names = dict.fromkeys(
        match.lower()
        for match in CODE_IDENTIFIER_PATTERN.findall(query_text or "")
        if _is_code_identifier(match)
    )
    return " | ".join(f"'{name}'" for name in names)

def _finite_float_or_none(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _finite_float_or_zero(value: Any) -> float:
    parsed = _finite_float_or_none(value)
    return parsed if parsed is not None else 0.0


def vector_score(distance: Any) -> float:
    try:
        value = float(distance)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return max(0.0, min(1.0, 1.0 - (value / 1.5)))

def text_score(rank: Any, max_rank: float) -> float:
    try:
        value = float(rank)
        max_value = float(max_rank)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or not math.isfinite(max_value) or max_value <= 0:
        return 0.0
    return max(0.0, min(1.0, value / max_value))

def combine_candidates(
    category: str,
    rows: list[Dict[str, Any]],
    limit: int,
    recency_decay: Optional[float] = None,
    explain: bool = False,
) -> list[Dict[str, Any]]:
    by_id: dict[str, Dict[str, Any]] = {}
    max_rank = 0.0
    for row in rows:
        row_category = row.get("category") or category
        memory_id = f"{row_category}:{row['id']}"
        distance = _finite_float_or_none(row.get("distance"))
        lexical_rank = _finite_float_or_zero(row.get("lexical_rank"))
        if lexical_rank > max_rank:
            max_rank = lexical_rank
        current = by_id.get(memory_id)
        if current is None:
            current = {
                "id": row["id"],
                "distance": distance,
                "lexical_rank": lexical_rank,
                "category": row_category,
                "created_at": row.get("created_at"),
                "_exact_name": bool(row.get("_exact_name")),
            }
            by_id[memory_id] = current
            continue
        current["_exact_name"] = current["_exact_name"] or bool(row.get("_exact_name"))
        if distance is not None and (
            current["distance"] is None or distance < current["distance"]
        ):
            current["distance"] = distance
        current["lexical_rank"] = max(current["lexical_rank"], lexical_rank)

    results = []
    now_ts = time.time()
    for row in by_id.values():
        v_score = vector_score(row.get("distance"))
        t_score = text_score(row.get("lexical_rank"), max_rank)
        score = (SEARCH_VECTOR_WEIGHT * v_score) + (SEARCH_TEXT_WEIGHT * t_score)
        recency_multiplier = 1.0
        if (
            recency_decay is not None
            and not isinstance(recency_decay, bool)
            and isinstance(recency_decay, (int, float))
            and math.isfinite(recency_decay)
            and recency_decay > 0
        ):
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
        row["_recency_multiplier"] = recency_multiplier
        if explain:
            has_vector = row.get("distance") is not None
            has_lexical = _finite_float_or_zero(row.get("lexical_rank")) > 0 or not has_vector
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
                "rerank_score": None,
                "ranked_by": "hybrid",
            }
        results.append(row)

    def _combine_sort_key(item: Dict[str, Any]) -> tuple[float, float, float]:
        return (
            -_finite_float_or_zero(item.get("score")),
            (
                dist
                if (dist := _finite_float_or_none(item.get("distance"))) is not None
                else math.inf
            ),
            -_finite_float_or_zero(item.get("lexical_rank")),
        )

    results.sort(key=_combine_sort_key)
    selected = _pin_exact_names(results, limit)
    # Retain at least one exact-term candidate for reranking while allowing
    # strong semantic hits to compete with weak keyword matches.
    if selected and not any(row.get("lexical_rank") for row in selected):
        for row in results[limit:]:
            if _finite_float_or_zero(row.get("lexical_rank")) > 0:
                selected[-1] = row
                break
    if category == "multi" and reranker_model is not None and len(results) > limit:
        # A category with many weak keyword hits can crowd out an entire
        # source before the cross-encoder sees it. Give underrepresented
        # sources a bounded second chance without dropping the top hits.
        sources = {row["category"] for row in results}
        extra = min(limit, 16)
        quota = max(1, (limit + extra) // len(sources))
        seen = {(row["category"], row["id"]) for row in selected}
        counts = {source: sum(cat == source for cat, _ in seen) for source in sources}
        unseen_by_source: dict[str, deque[Dict[str, Any]]] = {}
        for row in results:
            source = row["category"]
            if (source, row["id"]) in seen:
                continue
            unseen_by_source.setdefault(source, deque()).append(row)
        max_selected = limit + extra
        for target_count in range(1, quota + 1):
            if len(selected) >= max_selected:
                break
            for source, queue in unseen_by_source.items():
                if len(selected) >= max_selected:
                    break
                if counts[source] < target_count and queue:
                    row = queue.popleft()
                    row["_category_backfill"] = True
                    selected.append(row)
                    seen.add((source, row["id"]))
                    counts[source] += 1
    return selected

def _remaining_deadline_ms(deadline: Optional[float]) -> Optional[int]:
    if deadline is None:
        return None
    return int((deadline - time.monotonic()) * 1000)


class _SearchBudgetExpired(Exception):
    pass


class _CategorySearchPlan:
    __slots__ = (
        "category",
        "table_name",
        "existing_cols",
        "lexical_ready",
        "where_sql",
        "where_vals",
        "vector_query",
        "vector_params",
        "lexical_query",
        "lexical_params",
        "run_lexical",
        "empty",
    )

    def __init__(
        self,
        *,
        category: str,
        table_name: str,
        existing_cols: set[str],
        lexical_ready: bool,
        where_sql: str = "",
        where_vals: Optional[list[Any]] = None,
        vector_query: Optional[str] = None,
        vector_params: Optional[list[Any]] = None,
        lexical_query: Optional[str] = None,
        lexical_params: Optional[list[Any]] = None,
        run_lexical: bool = False,
        empty: bool = False,
    ):
        self.category = category
        self.table_name = table_name
        self.existing_cols = existing_cols
        self.lexical_ready = lexical_ready
        self.where_sql = where_sql
        self.where_vals = where_vals if where_vals is not None else []
        self.vector_query = vector_query
        self.vector_params = vector_params if vector_params is not None else []
        self.lexical_query = lexical_query
        self.lexical_params = lexical_params if lexical_params is not None else []
        self.run_lexical = run_lexical
        self.empty = empty


# Ranking reads every matching document's tsvector, which PostgreSQL costs as almost
# free, so it picks a serial plan for broad matches that run about twice as fast in parallel.
LEXICAL_PARALLEL_SQL = "SET LOCAL parallel_setup_cost = 100; SET LOCAL parallel_tuple_cost = 0.01"


def _apply_local_search_settings(
    cur,
    statement_timeout_ms: Optional[int] = None,
    ef_search: Optional[int] = None,
) -> Optional[int]:
    clauses: list[str] = []
    applied_timeout: Optional[int] = None
    if statement_timeout_ms is not None:
        timeout_val = max(0, int(statement_timeout_ms))
        clauses.append(f"SET LOCAL statement_timeout = {timeout_val}")
        applied_timeout = timeout_val
    if ef_search is not None:
        clauses.append(f"SET LOCAL hnsw.ef_search = {int(ef_search)}")
    if clauses:
        cur.execute("; ".join(clauses))
    return applied_timeout


def _build_category_search_plan(
    category: str,
    table_name: str,
    existing_cols: set[str],
    lexical_ready: bool,
    query_text: str,
    emb_str: str,
    limit: int,
    metadata: Optional[Dict[str, Any]],
    filters: Optional[List[FilterCriteria]] = None,
    include_inactive: bool = True,
    project: Optional[str] = None,
    base_limit: Optional[int] = None,
    lexical_tsquery: Optional[str] = None,
) -> _CategorySearchPlan:
    try:
        where_sql, where_vals = build_metadata_where(
            metadata, filters, existing_cols, include_inactive=include_inactive, project=project
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not existing_cols or where_sql == "WHERE FALSE":
        return _CategorySearchPlan(
            category=category,
            table_name=table_name,
            existing_cols=existing_cols,
            lexical_ready=lexical_ready,
            empty=True,
        )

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
    effective_base = base_limit or limit
    vector_limit = max(effective_base * 2, limit, 20)
    lexical_limit = max(effective_base * SEARCH_LEXICAL_MULTIPLIER, limit, 20)

    vector_query = f"""
        SELECT id, created_at,
               embedding::halfvec({EMBEDDING_DIMS}) <=> CAST(%s AS halfvec({EMBEDDING_DIMS})) AS distance,
               0.0::double precision AS lexical_rank
        FROM {table_name} t
        {vector_where_sql}
        ORDER BY embedding::halfvec({EMBEDDING_DIMS}) <=> CAST(%s AS halfvec({EMBEDDING_DIMS})) ASC
        LIMIT %s
    """
    vector_params = [emb_str] + where_vals + [emb_str, vector_limit]

    resolved_tsquery = build_lexical_tsquery(query_text) if lexical_tsquery is None else lexical_tsquery
    exact_name_sql = ""
    exact_name_tsquery: Optional[str] = None
    if category == "code":
        if identifier_tsquery := build_identifier_tsquery(query_text):
            if emb_str:
                resolved_tsquery = identifier_tsquery
                exact_name_sql = ", TRUE AS _exact_name"
            else:
                fallback_tsquery = build_lexical_tsquery(
                    CODE_IDENTIFIER_PATTERN.sub(
                        lambda m: " " if _is_code_identifier(m.group(0)) else m.group(0),
                        query_text or "",
                    )
                )
                if fallback_tsquery:
                    resolved_tsquery = f"{identifier_tsquery} | {fallback_tsquery}"
                    exact_name_tsquery = identifier_tsquery
                else:
                    resolved_tsquery = identifier_tsquery
                    exact_name_sql = ", TRUE AS _exact_name"
        elif emb_str:
            # Any-word matches cover much of the code table and add little to vector results.
            resolved_tsquery = resolved_tsquery.replace(" | ", " & ")
    elif category == "emails" and emb_str and " | " in resolved_tsquery:
        # Broad OR lexical queries across memory_emails trigger parallel seq scans.
        # Hybrid search already carries vector recall; narrow lexical matching with AND.
        terms = [part for part in resolved_tsquery.split(" | ") if part]
        if len(terms) > 4:
            terms = sorted(terms, key=lambda term: len(term.removesuffix(":*")), reverse=True)[:3]
        resolved_tsquery = " & ".join(terms)
    run_lexical = bool(lexical_ready and resolved_tsquery)
    lexical_query: Optional[str] = None
    lexical_params: list[Any] = []
    if run_lexical:
        if _use_document_tsv_lexical_query(table_name, existing_cols):
            if exact_name_tsquery is not None:
                lexical_query = f"""
                    SELECT t.id, t.created_at,
                           NULL::double precision AS distance,
                           ts_rank_cd(t.document_tsv, q) AS lexical_rank,
                           (t.document_tsv @@ exact_q) AS _exact_name
                    FROM {table_name} t
                    CROSS JOIN to_tsquery('simple', %s) AS q
                    CROSS JOIN to_tsquery('simple', %s) AS exact_q
                    {where_sql}
                    {"AND" if where_sql else "WHERE"} t.document_tsv @@ q
                    ORDER BY _exact_name DESC, lexical_rank DESC
                    LIMIT %s
                """
                lexical_params = [resolved_tsquery, exact_name_tsquery] + where_vals + [lexical_limit]
            else:
                lexical_query = f"""
                    SELECT t.id, t.created_at,
                           NULL::double precision AS distance,
                           ts_rank_cd(t.document_tsv, q) AS lexical_rank{exact_name_sql}
                    FROM {table_name} t
                    CROSS JOIN to_tsquery('simple', %s) AS q
                    {where_sql}
                    {"AND" if where_sql else "WHERE"} t.document_tsv @@ q
                    ORDER BY lexical_rank DESC
                    LIMIT %s
                """
                lexical_params = [resolved_tsquery] + where_vals + [lexical_limit]
        else:
            if exact_name_tsquery is not None:
                lexical_query = f"""
                    SELECT id, created_at,
                           NULL::double precision AS distance,
                           ts_rank_cd(to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS})), to_tsquery('simple', %s)) AS lexical_rank,
                           (to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS})) @@ to_tsquery('simple', %s)) AS _exact_name
                    FROM {table_name} t
                    {where_sql}
                    {"AND" if where_sql else "WHERE"} to_tsquery('simple', %s) @@ to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS}))
                    ORDER BY _exact_name DESC, lexical_rank DESC
                    LIMIT %s
                """
                lexical_params = (
                    [resolved_tsquery, exact_name_tsquery]
                    + where_vals
                    + [resolved_tsquery, lexical_limit]
                )
            else:
                lexical_query = f"""
                    SELECT id, created_at,
                           NULL::double precision AS distance,
                           ts_rank_cd(to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS})), to_tsquery('simple', %s)) AS lexical_rank{exact_name_sql}
                    FROM {table_name} t
                    {where_sql}
                    {"AND" if where_sql else "WHERE"} to_tsquery('simple', %s) @@ to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS}))
                    ORDER BY lexical_rank DESC
                    LIMIT %s
                """
                lexical_params = [resolved_tsquery] + where_vals + [resolved_tsquery, lexical_limit]

    return _CategorySearchPlan(
        category=category,
        table_name=table_name,
        existing_cols=existing_cols,
        lexical_ready=lexical_ready,
        where_sql=where_sql,
        where_vals=where_vals,
        vector_query=vector_query,
        vector_params=vector_params,
        lexical_query=lexical_query,
        lexical_params=lexical_params,
        run_lexical=run_lexical,
        empty=False,
    )


def _resolve_table_search_metadata_for_plan(
    table_name: str,
    deadline: Optional[float] = None,
) -> tuple[set[str], bool]:
    if table_search_metadata is not _DEFAULT_TABLE_SEARCH_METADATA:
        return table_search_metadata(None, table_name)
    with schema_cache_lock:
        cached = schema_cache.get(table_name)
        cached_mode = lexical_index_mode_cache.get(table_name)
    if cached and cached[1] and not ("document_tsv" in cached[0] and cached_mode == "expression"):
        return cached
    if deadline is not None:
        remaining_ms = _remaining_deadline_ms(deadline)
        if remaining_ms <= 0:
            raise _SearchBudgetExpired()
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            if deadline is not None:
                remaining_ms = _remaining_deadline_ms(deadline)
                if remaining_ms <= 0:
                    raise _SearchBudgetExpired()
                _apply_local_search_settings(cur, statement_timeout_ms=remaining_ms)
            return table_search_metadata(cur, table_name)


def _prepare_category_search_plan(
    category: str,
    query_text: str,
    emb_str: str,
    limit: int,
    metadata: Optional[Dict[str, Any]],
    filters: Optional[List[FilterCriteria]] = None,
    include_inactive: bool = True,
    project: Optional[str] = None,
    base_limit: Optional[int] = None,
    lexical_tsquery: Optional[str] = None,
    deadline: Optional[float] = None,
) -> _CategorySearchPlan:
    table_name = table_for(category)
    existing_cols, lexical_ready = _resolve_table_search_metadata_for_plan(table_name, deadline=deadline)
    return _build_category_search_plan(
        category=category,
        table_name=table_name,
        existing_cols=existing_cols,
        lexical_ready=lexical_ready,
        query_text=query_text,
        emb_str=emb_str,
        limit=limit,
        metadata=metadata,
        filters=filters,
        include_inactive=include_inactive,
        project=project,
        base_limit=base_limit,
        lexical_tsquery=lexical_tsquery,
    )


def _execute_plan_on_cursor(
    cur,
    plan: _CategorySearchPlan,
    limit: int,
    recency_decay: Optional[float] = None,
    explain: bool = False,
    diagnostics: Optional[Dict[str, Any]] = None,
    deadline: Optional[float] = None,
    applied_timeout_ms: Optional[int] = None,
) -> list[Dict[str, Any]]:
    lexical_timed_out = False
    if plan.empty:
        return []

    if deadline is not None:
        remaining_ms = _remaining_deadline_ms(deadline)
        if remaining_ms <= 0:
            if diagnostics is not None:
                diagnostics["budget_timed_out"] = True
            logger.warning("Vector search skipped for category=%s after budget expired", plan.category)
            return []
        if remaining_ms != applied_timeout_ms:
            applied_timeout_ms = _apply_local_search_settings(cur, statement_timeout_ms=remaining_ms)

    cur.execute(plan.vector_query, plan.vector_params)
    rows = list(cur.fetchall())

    if not plan.run_lexical:
        if diagnostics is not None:
            diagnostics["lexical_timed_out"] = False
        return combine_candidates(plan.category, rows, limit, recency_decay, explain=explain)

    lexical_timeout_ms = SEARCH_LEXICAL_TIMEOUT_MS
    if deadline is not None:
        remaining_ms = _remaining_deadline_ms(deadline)
        if remaining_ms <= 0:
            if diagnostics is not None:
                diagnostics["budget_timed_out"] = True
                diagnostics["lexical_timed_out"] = False
            logger.warning("Lexical search skipped for category=%s after budget expired", plan.category)
            return combine_candidates(plan.category, rows, limit, recency_decay, explain=explain)
        lexical_timeout_ms = min(SEARCH_LEXICAL_TIMEOUT_MS, remaining_ms)

    cur.execute("SAVEPOINT lexical_search")
    try:
        cur.execute(f"SET LOCAL statement_timeout = {lexical_timeout_ms}")
        cur.execute(LEXICAL_PARALLEL_SQL)
        cur.execute(plan.lexical_query, plan.lexical_params)
        rows.extend(cur.fetchall())
        if deadline is None:
            cur.execute("SET LOCAL statement_timeout = 0")
        else:
            post_lexical_ms = _remaining_deadline_ms(deadline)
            if post_lexical_ms > 0:
                cur.execute(f"SET LOCAL statement_timeout = {post_lexical_ms}")
        cur.execute("RELEASE SAVEPOINT lexical_search")
    except psycopg2.errors.QueryCanceled:
        lexical_timed_out = True
        cur.execute("ROLLBACK TO SAVEPOINT lexical_search")
        cur.execute("RELEASE SAVEPOINT lexical_search")
        if deadline is not None and (
            lexical_timeout_ms < SEARCH_LEXICAL_TIMEOUT_MS or _remaining_deadline_ms(deadline) <= 0
        ):
            if diagnostics is not None:
                diagnostics["budget_timed_out"] = True
        logger.warning("Lexical search timed out for category=%s", plan.category)
    except psycopg2.errors.SyntaxError:
        cur.execute("ROLLBACK TO SAVEPOINT lexical_search")
        cur.execute("RELEASE SAVEPOINT lexical_search")
        logger.warning("Lexical search tsquery syntax error for category=%s", plan.category)
    if diagnostics is not None:
        diagnostics["lexical_timed_out"] = lexical_timed_out
    return combine_candidates(plan.category, rows, limit, recency_decay, explain=explain)


def _execute_vector_query_task(
    plan: _CategorySearchPlan,
    ef_search: Optional[int] = None,
    deadline: Optional[float] = None,
) -> tuple[list[Dict[str, Any]], Dict[str, Any]]:
    task_diag: Dict[str, Any] = {}
    statement_timeout_ms: Optional[int] = None
    if deadline is not None:
        remaining_ms = _remaining_deadline_ms(deadline)
        if remaining_ms <= 0:
            task_diag["budget_timed_out"] = True
            logger.warning("Vector search skipped for category=%s after budget expired", plan.category)
            return [], task_diag
        statement_timeout_ms = remaining_ms
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                if deadline is not None:
                    remaining_ms = _remaining_deadline_ms(deadline)
                    if remaining_ms <= 0:
                        task_diag["budget_timed_out"] = True
                        logger.warning("Vector search skipped for category=%s after budget expired", plan.category)
                        return [], task_diag
                    statement_timeout_ms = remaining_ms
                _apply_local_search_settings(
                    cur,
                    statement_timeout_ms=statement_timeout_ms,
                    ef_search=ef_search,
                )
                cur.execute(plan.vector_query, plan.vector_params)
                rows = list(cur.fetchall())
    except psycopg2.errors.QueryCanceled:
        if deadline is None:
            raise
        task_diag["budget_timed_out"] = True
        logger.warning("Vector search timed out for category=%s after budget expired", plan.category)
        return [], task_diag
    return rows, task_diag


def _execute_lexical_query_task(
    plan: _CategorySearchPlan,
    deadline: Optional[float] = None,
    release_slot=None,
) -> tuple[list[Dict[str, Any]], Dict[str, Any]]:
    task_diag: Dict[str, Any] = {"lexical_timed_out": False}
    lexical_timeout_ms = SEARCH_LEXICAL_TIMEOUT_MS
    try:
        if deadline is not None:
            remaining_ms = _remaining_deadline_ms(deadline)
            if remaining_ms <= 0:
                task_diag["budget_timed_out"] = True
                logger.warning("Lexical search skipped for category=%s after budget expired", plan.category)
                return [], task_diag
            lexical_timeout_ms = min(SEARCH_LEXICAL_TIMEOUT_MS, remaining_ms)
        try:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    if deadline is not None:
                        remaining_ms = _remaining_deadline_ms(deadline)
                        if remaining_ms <= 0:
                            task_diag["budget_timed_out"] = True
                            logger.warning("Lexical search skipped for category=%s after budget expired", plan.category)
                            return [], task_diag
                        lexical_timeout_ms = min(SEARCH_LEXICAL_TIMEOUT_MS, remaining_ms)
                    _apply_local_search_settings(cur, statement_timeout_ms=lexical_timeout_ms)
                    cur.execute(LEXICAL_PARALLEL_SQL)
                    cur.execute(plan.lexical_query, plan.lexical_params)
                    rows = list(cur.fetchall())
        except psycopg2.errors.QueryCanceled:
            task_diag["lexical_timed_out"] = True
            if deadline is not None and (
                lexical_timeout_ms < SEARCH_LEXICAL_TIMEOUT_MS or _remaining_deadline_ms(deadline) <= 0
            ):
                task_diag["budget_timed_out"] = True
            logger.warning("Lexical search timed out for category=%s", plan.category)
            return [], task_diag
        except psycopg2.errors.SyntaxError:
            logger.warning("Lexical search tsquery syntax error for category=%s", plan.category)
            return [], task_diag
        return rows, task_diag
    finally:
        if release_slot is not None:
            release_slot()


def _execute_category_plan_sequential(
    plan: _CategorySearchPlan,
    limit: int,
    recency_decay: Optional[float] = None,
    ef_search: Optional[int] = None,
    explain: bool = False,
    deadline: Optional[float] = None,
) -> tuple[list[Dict[str, Any]], Dict[str, Any]]:
    started_at = time.time()
    task_diag: Dict[str, Any] = {}
    statement_timeout_ms = SEARCH_TOTAL_BUDGET_MS
    if deadline is not None:
        remaining_ms = _remaining_deadline_ms(deadline)
        if remaining_ms <= 0:
            task_diag["budget_timed_out"] = True
            logger.warning("Search category %s skipped after budget expired", plan.category)
            return [], task_diag
        statement_timeout_ms = remaining_ms
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                if deadline is not None:
                    remaining_ms = _remaining_deadline_ms(deadline)
                    if remaining_ms <= 0:
                        task_diag["budget_timed_out"] = True
                        logger.warning("Search category %s skipped after budget expired", plan.category)
                        return [], task_diag
                    statement_timeout_ms = remaining_ms
                applied_timeout_ms = _apply_local_search_settings(
                    cur,
                    statement_timeout_ms=statement_timeout_ms,
                    ef_search=ef_search,
                )
                results = _execute_plan_on_cursor(
                    cur,
                    plan,
                    limit,
                    recency_decay=recency_decay,
                    explain=explain,
                    diagnostics=task_diag,
                    deadline=deadline,
                    applied_timeout_ms=applied_timeout_ms,
                )
    except psycopg2.errors.QueryCanceled:
        if deadline is None:
            raise
        task_diag["budget_timed_out"] = True
        logger.warning("Search category %s timed out after budget expired", plan.category)
        return [], task_diag
    logger.info("Search category %s completed in %.2f ms", plan.category, (time.time() - started_at) * 1000)
    return results, task_diag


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
    deadline: Optional[float] = None,
    applied_timeout_ms: Optional[int] = None,
) -> list[Dict[str, Any]]:
    if deadline is not None:
        remaining_ms = _remaining_deadline_ms(deadline)
        if remaining_ms <= 0:
            if diagnostics is not None:
                diagnostics["budget_timed_out"] = True
            logger.warning("Search category %s skipped after budget expired", category)
            return []
        if applied_timeout_ms is None or remaining_ms != applied_timeout_ms:
            applied_timeout_ms = _apply_local_search_settings(cur, statement_timeout_ms=remaining_ms)

    table_name = table_for(category)
    existing_cols, lexical_ready = table_search_metadata(cur, table_name)
    plan = _build_category_search_plan(
        category=category,
        table_name=table_name,
        existing_cols=existing_cols,
        lexical_ready=lexical_ready,
        query_text=query_text,
        emb_str=emb_str,
        limit=limit,
        metadata=metadata,
        filters=filters,
        include_inactive=include_inactive,
        project=project,
        base_limit=base_limit,
    )
    return _execute_plan_on_cursor(
        cur,
        plan,
        limit,
        recency_decay=recency_decay,
        explain=explain,
        diagnostics=diagnostics,
        deadline=deadline,
        applied_timeout_ms=applied_timeout_ms,
    )

def hydrate_candidates(
    candidates: list[Dict[str, Any]],
    cur=None,
    document_max_chars: Optional[int] = None,
    *,
    include_document: bool = True,
    include_metadata: bool = True,
) -> list[Dict[str, Any]]:
    if not candidates:
        return []
    if not include_document and not include_metadata:
        for candidate in candidates:
            candidate.pop("created_at", None)
        return candidates
    effective_max_chars = (
        min(SEARCH_DOCUMENT_MAX_CHARS, document_max_chars)
        if document_max_chars is not None
        else SEARCH_DOCUMENT_MAX_CHARS
    )
    by_category: dict[str, list[Any]] = {}
    for candidate in candidates:
        by_category.setdefault(candidate["category"], []).append(candidate["id"])
    hydrated: dict[tuple[str, str], Dict[str, Any]] = {}

    def _hydrate_with_cursor(active_cur):
        for category, ids in by_category.items():
            table_name = table_for(category)
            select_parts = ["id"]
            params: list[Any] = []
            if include_document:
                select_parts.append("left(document, %s) AS document")
                params.append(effective_max_chars)
            if include_metadata:
                columns, _ = table_search_metadata(active_cur, table_name)
                select_parts.append(metadata_projection_for_columns(columns, "t"))
            params.append(ids)
            active_cur.execute(
                f"SELECT {', '.join(select_parts)} FROM {table_name} t WHERE id = ANY(%s)",
                tuple(params),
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
            if include_document and "document" in row:
                candidate["document"] = row["document"]
            if include_metadata and "metadata" in row:
                candidate["metadata"] = row["metadata"]
            results.append(candidate)
    return results


_HYDRATE_CANDIDATES_IMPL = hydrate_candidates


def _hydrate_candidates_stage(
    candidates: list[Dict[str, Any]],
    *,
    cur=None,
    document_max_chars: Optional[int] = None,
    include_document: bool = True,
    include_metadata: bool = True,
) -> list[Dict[str, Any]]:
    target = hydrate_candidates
    if target is _HYDRATE_CANDIDATES_IMPL:
        return target(
            candidates,
            cur=cur,
            document_max_chars=document_max_chars,
            include_document=include_document,
            include_metadata=include_metadata,
        )
    sig_target = getattr(target, "side_effect", None)
    sig_target = sig_target if callable(sig_target) else target
    try:
        params = inspect.signature(sig_target).parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        accepts_var_kw = True

    candidate_kwargs: Dict[str, Any] = {}
    if cur is not None:
        candidate_kwargs["cur"] = cur
    if document_max_chars is not None:
        candidate_kwargs["document_max_chars"] = document_max_chars
    if not include_document or "include_document" in params or accepts_var_kw:
        candidate_kwargs["include_document"] = include_document
    if not include_metadata or "include_metadata" in params or accepts_var_kw:
        candidate_kwargs["include_metadata"] = include_metadata

    call_kwargs = {
        key: value
        for key, value in candidate_kwargs.items()
        if accepts_var_kw or key in params
    }
    return target(candidates, **call_kwargs)


def _hydrate_search_stage1(
    candidates: list[Dict[str, Any]],
    document_max_chars: Optional[int],
    *,
    cur=None,
    grounding_applies: bool = False,
) -> list[Dict[str, Any]]:
    if reranker_model is None:
        if grounding_applies:
            return _hydrate_candidates_stage(
                candidates,
                cur=cur,
                document_max_chars=SEARCH_DOCUMENT_MAX_CHARS,
                include_document=True,
                include_metadata=True,
            )
        if cur is not None:
            if document_max_chars is not None:
                return hydrate_candidates(candidates, cur=cur, document_max_chars=document_max_chars)
            return hydrate_candidates(candidates, cur=cur)
        if document_max_chars is not None:
            return hydrate_candidates(candidates, document_max_chars=document_max_chars)
        return hydrate_candidates(candidates)
    stage1_max_chars = _stage1_reranker_document_max_chars(grounding_applies)
    return _hydrate_candidates_stage(
        candidates,
        cur=cur,
        document_max_chars=stage1_max_chars,
        include_document=True,
        include_metadata=False,
    )


def _truncate_result_documents(
    results: list[Dict[str, Any]],
    document_max_chars: Optional[int],
) -> list[Dict[str, Any]]:
    if document_max_chars is None:
        return results
    for row in results:
        doc = row.get("document")
        if isinstance(doc, str) and len(doc) > document_max_chars:
            row["document"] = doc[:document_max_chars]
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
    deadline: Optional[float] = None,
) -> list[Dict[str, Any]]:
    started_at = time.time()
    statement_timeout_ms = SEARCH_TOTAL_BUDGET_MS
    if deadline is not None:
        remaining_ms = _remaining_deadline_ms(deadline)
        if remaining_ms <= 0:
            if diagnostics is not None:
                diagnostics["budget_timed_out"] = True
            logger.warning("Search category %s skipped after budget expired", category)
            return []
        statement_timeout_ms = remaining_ms
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                if deadline is not None:
                    remaining_ms = _remaining_deadline_ms(deadline)
                    if remaining_ms <= 0:
                        if diagnostics is not None:
                            diagnostics["budget_timed_out"] = True
                        logger.warning("Search category %s skipped after budget expired", category)
                        return []
                    statement_timeout_ms = remaining_ms
                applied_timeout_ms = _apply_local_search_settings(
                    cur,
                    statement_timeout_ms=statement_timeout_ms,
                    ef_search=ef_search,
                )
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
                    deadline=deadline,
                    applied_timeout_ms=applied_timeout_ms,
                )
    except psycopg2.errors.QueryCanceled:
        if deadline is None:
            raise
        if diagnostics is not None:
            diagnostics["budget_timed_out"] = True
        logger.warning("Search category %s timed out after budget expired", category)
        return []
    logger.info("Search category %s completed in %.2f ms", category, (time.time() - started_at) * 1000)
    return results


_DEFAULT_TABLE_SEARCH_METADATA = table_search_metadata
_DEFAULT_SEARCH_CATEGORY = search_category
_DEFAULT_SEARCH_CATEGORY_PARALLEL = search_category_parallel


BASE_TABLE_COLUMNS = frozenset({"id", "document", "embedding", "created_at", "updated_at"})
OUTBOX_TRIGGER_NAME = "hub_change_event"
OUTBOX_UPDATE_TRIGGER_NAME = "hub_change_event_update"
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
        lexical_index_mode_cache.pop(table_name, None)


def _ensure_outbox_trigger(cur, category: str, table_name: str) -> bool:
    cur.execute(
        """
        SELECT
            n.nspname AS schema_name,
            bool_or(p.proname = 'hub_notify') AS has_notify,
            bool_or(p.proname = 'hub_notify_update') AS has_notify_update,
            to_regclass(format('%I.hub_pending', n.nspname)) IS NOT NULL AS has_pending
        FROM pg_proc p
        JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.proname IN ('hub_notify', 'hub_notify_update')
          AND p.pronargs = 0
          AND n.nspname = current_schema()
        GROUP BY n.nspname
        LIMIT 1
        """
    )
    notify_row = cur.fetchone()
    if not isinstance(notify_row, dict):
        return False
    notify_schema = notify_row.get("schema_name")
    if not isinstance(notify_schema, str) or not notify_schema:
        return False

    has_notify = bool(notify_row.get("has_notify", True))
    has_notify_update = bool(notify_row.get("has_notify_update", True))
    has_pending = bool(notify_row.get("has_pending", True))
    if not (has_notify and has_notify_update and has_pending):
        missing_objects = []
        if not has_pending:
            missing_objects.append("hub_pending")
        if not has_notify:
            missing_objects.append("hub_notify()")
        if not has_notify_update:
            missing_objects.append("hub_notify_update()")
        logger.warning(
            "Skipping outbox trigger attachment for %s: partial outbox schema in %s (missing %s). "
            "Run `python3 scripts/hub-pump.py --install --limit 0` to upgrade the outbox schema.",
            table_name,
            notify_schema,
            ", ".join(missing_objects),
        )
        return False

    cur.execute(
        """
        SELECT 1 AS exists
        FROM pg_trigger t
        JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE t.tgname IN (%s, %s)
          AND NOT t.tgisinternal
          AND c.relname = %s
          AND n.nspname = %s
        HAVING count(DISTINCT t.tgname) = 2
        LIMIT 1
        """,
        (OUTBOX_TRIGGER_NAME, OUTBOX_UPDATE_TRIGGER_NAME, table_name, notify_schema),
    )
    trigger_row = cur.fetchone()
    if isinstance(trigger_row, dict) and trigger_row.get("exists"):
        return False

    quoted_schema = '"' + notify_schema.replace('"', '""') + '"'
    cur.execute(
        f"CREATE OR REPLACE TRIGGER {OUTBOX_TRIGGER_NAME} "
        f"AFTER INSERT OR DELETE ON {quoted_schema}.{table_name} "
        f"FOR EACH ROW EXECUTE FUNCTION {quoted_schema}.hub_notify('{category}')"
    )
    cur.execute(
        f"CREATE OR REPLACE TRIGGER {OUTBOX_UPDATE_TRIGGER_NAME} "
        f"AFTER UPDATE ON {quoted_schema}.{table_name} "
        f"REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows "
        f"FOR EACH STATEMENT EXECUTE FUNCTION {quoted_schema}.hub_notify_update('{category}')"
    )
    # Rows written before the triggers existed would otherwise never be delivered:
    # hub-pump only backfills tables that are still missing them.
    cur.execute(
        f"INSERT INTO {quoted_schema}.hub_pending(category, source_id, historical) "
        f"SELECT '{category}', id, true FROM {quoted_schema}.{table_name} ON CONFLICT DO NOTHING"
    )
    return True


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
        # A queued ALTER behind pg_dump would also block subsequent readers.
        cur.execute("SET LOCAL lock_timeout = '1s'")
        is_new_table = False
        if category in LEXICAL_INDEX_CATEGORIES:
            cur.execute("SELECT to_regclass(%s) AS table_ref", (table_name,))
            reg_row = cur.fetchone()
            if isinstance(reg_row, dict):
                table_ref = (
                    reg_row.get("table_ref")
                    if "table_ref" in reg_row
                    else reg_row.get("to_regclass")
                )
            elif reg_row is not None and hasattr(reg_row, "get"):
                table_ref = reg_row.get("table_ref")
            else:
                table_ref = None
            is_new_table = not bool(table_ref)
        # Create table if not exists
        document_tsv_ddl = (
            f",\n                document_tsv tsvector GENERATED ALWAYS AS "
            f"(to_tsvector('simple', left(coalesce(document, ''), {SEARCH_LEXICAL_MAX_CHARS}))) STORED"
            if category in LEXICAL_INDEX_CATEGORIES
            else ""
        )
        cur.execute(f'''
            CREATE TABLE IF NOT EXISTS {table_name} (
                id SERIAL PRIMARY KEY,
                document TEXT NOT NULL,
                embedding vector({EMBEDDING_DIMS}),
                created_at TEXT,
                updated_at TEXT{document_tsv_ddl}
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

        created_lexical_index = False
        if is_new_table and category in LEXICAL_INDEX_CATEGORIES and "document_tsv" in existing_cols:
            lexical_index_name = f"{table_name}_document_tsv_gin_idx"
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS {lexical_index_name} "
                f"ON {table_name} USING gin (document_tsv)"
            )
            created_lexical_index = True

        _ensure_outbox_trigger(cur, category, table_name)
    conn.commit()
    with schema_cache_lock:
        prior = schema_cache.get(table_name)
        prior_cols = prior[0] if prior else set()
        lexical_ready = True if created_lexical_index else (prior[1] if prior else False)
        schema_cache[table_name] = (set(prior_cols) | set(existing_cols), lexical_ready)
        if created_lexical_index:
            lexical_index_mode_cache[table_name] = "document_tsv"

def sanitize(val):
    if val is None: return None
    if isinstance(val, str):
        return val.replace('\x00', '')
    return val

def normalize_metadata_value(val: Any) -> Optional[str]:
    if val is None:
        return None
    return sanitize(str(val))

def normalize_message_id(value: Optional[str]) -> Optional[str]:
    message_id = sanitize(value)
    if not message_id:
        return None
    if not isinstance(message_id, str):
        message_id = str(message_id)
    message_id = message_id.strip()
    if message_id.startswith("<") and message_id.endswith(">") and len(message_id) > 2:
        message_id = message_id[1:-1].strip()
    return message_id or None


def normalize_uidvalidity(value: Any) -> Optional[str]:
    if value is None:
        return None
    cleaned = sanitize(value)
    if cleaned is None:
        return None
    if not isinstance(cleaned, str):
        cleaned = str(cleaned)
    cleaned = cleaned.strip()
    return cleaned or None


def normalize_thread_message_id(value: Any) -> Optional[str]:
    if value is None:
        return None
    normalized = normalize_message_id(str(value))
    return normalized.lower() if normalized else None


def thread_reference_tokens(value: Any) -> List[str]:
    if value is None:
        return []
    tokens: List[str] = []
    for raw in str(value).split():
        token = normalize_thread_message_id(raw)
        if token and token not in tokens:
            tokens.append(token)
    return tokens


def email_thread_parent_tokens_sql(alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return (
        "array_remove("
        "regexp_split_to_array("
        f"translate(lower(coalesce({prefix}in_reply_to, '') || ' ' || coalesce({prefix}references_ids, '')), '<>', '  '), "
        "'\\s+'), "
        "'')"
    )


def build_email_thread_sql(table_name: str, columns: set[str]) -> str:
    # Each ID enters the frontier once, even if every reply references all
    # earlier messages. A path-based UNION ALL would enumerate every route.
    active = active_lifecycle_clause(columns, False, alias="e")
    active_sql = f"AND {active}" if active else ""
    parent_tokens = email_thread_parent_tokens_sql("e")
    msg_expr = "lower(btrim(coalesce(e.message_id, ''), ' <>'))"
    fields = columns & {"message_id", "in_reply_to", "references_ids", "date", "sent_at_epoch",
                        "created_at", "sender", "receiver", "subject", "thread_headers_version"}
    return f"""
WITH RECURSIVE thread AS (
    SELECT e.id, e.account, {msg_expr} AS msg, {parent_tokens} AS parents
    FROM {table_name} e
    WHERE e.id = %s
      AND btrim(coalesce(e.account, '')) <> ''
      AND btrim(coalesce(e.message_id, ''), ' <>') <> ''
      {active_sql}
    UNION
    SELECT next_row.id, next_row.account, next_row.msg, next_row.parents
    FROM thread t
    CROSS JOIN LATERAL (
        SELECT e.id, e.account, {msg_expr} AS msg, {parent_tokens} AS parents
        FROM {table_name} e
        WHERE e.account = t.account
          AND {msg_expr} = ANY(t.parents)
          AND btrim(coalesce(e.message_id, ''), ' <>') <> ''
          {active_sql}
        UNION ALL
        SELECT e.id, e.account, {msg_expr} AS msg, {parent_tokens} AS parents
        FROM {table_name} e
        WHERE e.account = t.account
          AND {parent_tokens} @> ARRAY[t.msg]
          AND btrim(coalesce(e.message_id, ''), ' <>') <> ''
          {active_sql}
    ) AS next_row
), bounded AS MATERIALIZED (
    SELECT id FROM thread LIMIT %s
)
SELECT m.id, LEFT(m.document::text, %s) AS document,
       {metadata_projection_for_columns(fields, 'm')}
FROM {table_name} m
WHERE m.id = ANY(ARRAY(SELECT id FROM bounded))
ORDER BY m.id
"""


def _parse_thread_timestamp(value: Any) -> Optional[float]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"-?\d+(\.\d+)?", text):
        try:
            num = float(text)
        except ValueError:
            return None
        magnitude = abs(num)
        if magnitude >= 1_000_000_000_000_000:
            return num / 1_000_000.0
        if magnitude >= 100_000_000_000:
            return num / 1000.0
        return num
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00") if text.endswith("Z") else text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _thread_chrono_sort_key(row: Any) -> tuple[bool, float]:
    metadata = row.get("metadata") if hasattr(row, "get") else None
    if not isinstance(metadata, dict):
        metadata = {}
    timestamp = None
    for key in ("sent_at_epoch", "date", "created_at"):
        timestamp = _parse_thread_timestamp(metadata.get(key))
        if timestamp is not None:
            break
    # Stable sort: rows with equal/missing timestamps keep database order
    # (which already falls back to id order in SQL).
    return (timestamp is None, timestamp if timestamp is not None else 0.0)


def _thread_message_from_row(row: Any) -> Dict[str, Any]:
    document = row.get("document") if hasattr(row, "get") else None
    if isinstance(document, str):
        document = document[:EMAIL_THREAD_PREVIEW_CHARS]
    elif document is not None:
        document = str(document)[:EMAIL_THREAD_PREVIEW_CHARS]
    metadata = row.get("metadata") if hasattr(row, "get") else None
    if metadata is None:
        metadata = {}
    return {"id": row.get("id") if hasattr(row, "get") else None, "metadata": metadata, "document": document}


def _fetch_single_active_email(cur, table_name: str, columns: set[str], memory_id: int):
    active = active_lifecycle_clause(columns, False, alias="t")
    active_sql = f" AND {active}" if active else ""
    query = (
        f"SELECT t.id, LEFT(t.document::text, %s) AS document, "
        f"{metadata_projection_for_columns(columns, 't')} "
        f"FROM {table_name} t WHERE t.id = %s{active_sql} LIMIT 1"
    )
    cur.execute(query, (EMAIL_THREAD_PREVIEW_CHARS, memory_id))
    return cur.fetchone()

def resolve_embedding_source(content: Optional[str], embedding_text: Optional[str]) -> Optional[str]:
    if embedding_text is not None:
        return sanitize(embedding_text)
    if content is not None:
        return sanitize(content)
    return None


def email_identity(metadata: Dict[str, Any]) -> tuple[Optional[str], Optional[str], Optional[str]]:
    account = normalize_metadata_value(metadata.get("account")) if metadata else None
    folder = normalize_metadata_value(metadata.get("folder")) if metadata else None
    uid = normalize_metadata_value(metadata.get("uid")) if metadata else None
    return account, folder, uid

def email_message_id(metadata: Dict[str, Any]) -> Optional[str]:
    if not metadata:
        return None
    return normalize_message_id(metadata.get("message_id"))

def bind_legacy_mail(cur, metadata, document, has_lifecycle=True):
    """Claim only one unchanged, epoch-less row. Never infer identity from UID alone."""
    account, folder, uid = email_identity(metadata)
    validity = normalize_uidvalidity(metadata.get("uidvalidity"))
    signature = [metadata.get(k) for k in ("sender", "subject", "date")]
    if not (account and folder and uid and validity and "message_id" in metadata
            and all(isinstance(f, str) and f.strip() for f in signature)):
        return None
    active = "AND (lifecycle_status IS NULL OR lifecycle_status='active')" if has_lifecycle else ""
    cur.execute(f"""
        SELECT id FROM memory_emails
        WHERE account=%s AND folder=%s AND uid=%s AND sender=%s AND subject=%s AND date=%s
        AND NULLIF(uidvalidity,'') IS NULL AND NULLIF(message_id,'') IS NULL
        AND document=%s {active} LIMIT 2 FOR UPDATE
    """, (account,folder,uid,*signature,document))
    matches = cur.fetchall()
    if len(matches) != 1:
        return None
    mid = matches[0]["id"]
    cur.execute("UPDATE memory_emails SET uidvalidity=%s,message_id=%s WHERE id=%s",
                (validity,email_message_id(metadata) or "",mid))
    return mid


@app.post("/remember")
def remember(data: MemoryCreate, token: str = Depends(verify_token)):
    try:
        table_name = table_for(data.category)
        blocked_link_keys = _blocked_supersession_link_keys(data.metadata)
        if blocked_link_keys:
            keys_list = ", ".join(blocked_link_keys)
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Supersession link metadata cannot be set directly via /remember ({keys_list}); "
                    "use /supersede instead."
                ),
            )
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
        sanitized_metadata = sanitize_metadata_columns(metadata, category=data.category)
        with get_db_connection() as conn:
            _ensure_table(conn, data.category, metadata)

            for attempt in range(2):
                try:
                    if data.category == "emails":
                        account, folder, uid = email_identity(sanitized_metadata)
                        message_key = _mail_message_key(sanitized_metadata.get("message_id"))
                        uidvalidity = normalize_uidvalidity(sanitized_metadata.get("uidvalidity"))
                        lock_keys = []
                        if account and message_key:
                            lock_keys.append(json.dumps([account, message_key]))
                        if account and folder and uid:
                            lock_keys.append(json.dumps([account, [folder, uid]]))
                        if lock_keys:
                            with conn.cursor() as cur:
                                # Serialize concurrent replays on every present identity in deterministic order.
                                for lock_key in sorted(set(lock_keys)):
                                    cur.execute(
                                        "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                                        (lock_key,),
                                    )
                        if account and message_key:
                            with conn.cursor() as cur:
                                cur.execute(
                                    f"""
                                    SELECT id
                                    FROM {table_name}
                                    WHERE account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s AND btrim(coalesce(message_id, ''), ' <>') <> ''
                                    ORDER BY id DESC
                                    LIMIT 1
                                    """,
                                    (account, message_key),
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
                                    identity_sql += " AND NULLIF(uidvalidity, '') IS NULL"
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

                                claimed = bind_legacy_mail(
                                    cur, sanitized_metadata, clean_content,
                                    "lifecycle_status" in existing_columns(cur, table_name)
                                    if sanitized_metadata.get("date") else False,
                                )
                                if claimed is not None:
                                    conn.commit()
                                    invalidate_search_cache(data.category)
                                    return {"success": True, "memory": {
                                        "id": claimed, "document": data.content,
                                        "metadata": metadata, "deduplicated": True,
                                    }}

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

                    for safe_key, val in sanitized_metadata.items():
                        cols.append(safe_key)
                        vals.append(val)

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
        invalidate_search_cache(data.category)
        response_metadata = _sync_response_lifecycle_status(
            {k: v for k, v in metadata.items() if v is not None},
            sanitized_metadata,
        )
        return {"success": True, "memory": {"id": mem_id, "document": data.content, "metadata": response_metadata}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /remember: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

def _lexical_fallback_single(
    data: SearchQuery,
    result_limit: int,
    fetch_limit: int,
    search_diag: Dict[str, Any],
    *,
    grounding_applies: Optional[bool] = None,
) -> list[Dict[str, Any]]:
    """Lexical-only search used when the query embedding is unavailable."""
    if grounding_applies is None:
        grounding_applies = _grounding_applies_for_query(data.query)
    plan = _prepare_category_search_plan(
        category=data.category,
        query_text=data.query,
        emb_str="",
        limit=fetch_limit,
        metadata=data.metadata,
        filters=data.filters,
        include_inactive=data.include_inactive,
        project=data.project,
        base_limit=result_limit,
    )
    if plan.empty or not plan.run_lexical:
        return []
    lex_rows, lex_diag = _execute_lexical_query_task(plan, None, None)
    search_diag.update(lex_diag)
    results = combine_candidates(
        data.category, lex_rows, fetch_limit, data.recency_decay, explain=data.explain
    )
    return _hydrate_search_stage1(
        results,
        data.document_max_chars,
        grounding_applies=grounding_applies,
    )


def _lexical_fallback_multi(
    data: MultiSearchQuery,
    categories: list[str],
    result_limit: int,
    per_category_limit: int,
    deadline: float,
    executor: Optional[ThreadPoolExecutor] = None,
) -> tuple[list[Dict[str, Any]], set[str], set[str], bool, bool]:
    """Lexical-only multi-category search used when embedding is unavailable.

    Returns (combined, failed_categories, completed_categories,
    lexical_timed_out, budget_timed_out).
    """
    combined: list[Dict[str, Any]] = []
    failed_set: set[str] = set()
    completed: set[str] = set()
    lexical_timed_out = False
    budget_timed_out = False
    if executor is None:
        executor = get_search_executor()
    shared_tsquery = build_lexical_tsquery(data.query)
    task_futures: dict[Any, str] = {}
    category_rows: dict[str, list[Dict[str, Any]]] = {}

    for category in categories:
        if _remaining_deadline_ms(deadline) <= 0:
            budget_timed_out = True
            logger.warning("Search category %s skipped after budget expired", category)
            continue
        try:
            plan = _prepare_category_search_plan(
                category=category,
                query_text=data.query,
                emb_str="",
                limit=per_category_limit,
                metadata=data.metadata,
                filters=data.filters,
                include_inactive=data.include_inactive,
                project=data.project,
                base_limit=result_limit,
                lexical_tsquery=shared_tsquery,
                deadline=deadline,
            )
        except HTTPException:
            for pending_future in task_futures:
                if not pending_future.done():
                    pending_future.cancel()
            raise
        except (_SearchBudgetExpired, psycopg2.errors.QueryCanceled):
            budget_timed_out = True
            logger.warning("Search category %s timed out preparing plan", category)
            continue
        except Exception as exc:
            failed_set.add(category)
            logger.warning("Search failed for category=%s: %s", category, type(exc).__name__)
            continue

        if plan.empty or not plan.run_lexical:
            completed.add(category)
            continue

        future = executor.submit(_execute_lexical_query_task, plan, deadline, None)
        task_futures[future] = category

    if task_futures:
        remaining_wait_s = max(0.0, deadline - time.monotonic())
        try:
            for future in as_completed(task_futures, timeout=remaining_wait_s):
                category = task_futures[future]
                try:
                    lex_rows, lex_diag = future.result()
                    lex_timed_out = bool(lex_diag.get("lexical_timed_out"))
                    bud_timed_out = bool(lex_diag.get("budget_timed_out"))
                    if lex_timed_out:
                        lexical_timed_out = True
                    if bud_timed_out:
                        budget_timed_out = True
                    if lex_timed_out or bud_timed_out:
                        continue
                    if lex_rows:
                        category_rows[category] = lex_rows
                    completed.add(category)
                except HTTPException:
                    raise
                except psycopg2.errors.QueryCanceled:
                    budget_timed_out = True
                    logger.warning("Search category %s timed out after budget expired", category)
                except Exception as exc:
                    failed_set.add(category)
                    logger.warning("Search failed for category=%s: %s", category, type(exc).__name__)
        except FuturesTimeoutError:
            budget_timed_out = True
            logger.warning("Search budget exhausted after %d ms", SEARCH_TOTAL_BUDGET_MS)
        finally:
            for pending_future in task_futures:
                if not pending_future.done():
                    pending_future.cancel()

    for category in categories:
        lex_rows = category_rows.get(category)
        if lex_rows:
            combined.extend(
                combine_candidates(
                    category, lex_rows, per_category_limit, data.recency_decay, explain=False
                )
            )
    return combined, failed_set, completed, lexical_timed_out, budget_timed_out


@app.post("/search")
def search(data: SearchQuery, token: str = Depends(verify_token)):
    try:
        table_for(data.category)
        started_at = time.time()
        categories = [data.category]
        result_limit = max(1, min(int(data.limit or 10), 100))
        fetch_limit = result_limit * 2
        ef_search = min(int(data.ef_search or HNSW_EF_SEARCH), 400)
        generation_tokens, use_redis_cache = _get_search_generation_tokens(categories)
        cache_key = f"{search_cache_key(data, categories, result_limit, generation_tokens=generation_tokens)}:single"
        cached = get_cached_search(cache_key, use_redis=use_redis_cache)
        if cached:
            response = dict(cached)
            latency_ms = round((time.time() - started_at) * 1000, 2)
            response["cache_hit"] = True
            response["latency_ms"] = latency_ms
            response.setdefault("partial", False)
            if data.explain and isinstance(cached.get("explanation"), dict):
                explanation = dict(cached["explanation"])
                explanation["cache_hit"] = True
                explanation["latency_ms"] = latency_ms
                response["explanation"] = explanation
            return response

        emb = get_cached_embedding_with_timeout(data.query)
        embedding_fallback = not emb
        emb_str = f"[{','.join(map(str, emb))}]" if emb else ""

        search_diag: Dict[str, Any] = {}
        rerank_diag: Dict[str, Any] = {}
        grounding_applies = _grounding_applies_for_query(data.query)
        if embedding_fallback:
            logger.warning("Embedding unavailable for /search; using lexical-only fallback")
            results = _lexical_fallback_single(
                data,
                result_limit,
                fetch_limit,
                search_diag,
                grounding_applies=grounding_applies,
            )
        elif search_category is not _DEFAULT_SEARCH_CATEGORY:
            with get_db_connection() as conn:
                with conn.cursor() as cur:
                    _apply_local_search_settings(cur, ef_search=ef_search)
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
                    results = _hydrate_search_stage1(
                        results,
                        data.document_max_chars,
                        cur=cur,
                        grounding_applies=grounding_applies,
                    )
        else:
            plan = _prepare_category_search_plan(
                category=data.category,
                query_text=data.query,
                emb_str=emb_str,
                limit=fetch_limit,
                metadata=data.metadata,
                filters=data.filters,
                include_inactive=data.include_inactive,
                project=data.project,
                base_limit=result_limit,
            )
            if plan.empty:
                results = []
            elif plan.run_lexical and _try_acquire_parallel_lexical_slot():
                release_slot = _make_parallel_slot_releaser()
                executor = get_search_executor()
                vec_future = None
                lex_future = None
                try:
                    vec_future = executor.submit(_execute_vector_query_task, plan, ef_search, None)
                    lex_future = executor.submit(_execute_lexical_query_task, plan, None, release_slot)
                    vec_rows, _ = vec_future.result()
                    lex_rows, lex_diag = lex_future.result()
                except Exception:
                    if vec_future is not None and not vec_future.done():
                        vec_future.cancel()
                    if lex_future is None:
                        release_slot()
                    elif not lex_future.done() and lex_future.cancel():
                        release_slot()
                    raise
                search_diag.update(lex_diag)
                results = combine_candidates(
                    data.category,
                    vec_rows + lex_rows,
                    fetch_limit,
                    data.recency_decay,
                    explain=data.explain,
                )
                results = _hydrate_search_stage1(
                    results,
                    data.document_max_chars,
                    grounding_applies=grounding_applies,
                )
            else:
                with get_db_connection() as conn:
                    with conn.cursor() as cur:
                        _apply_local_search_settings(cur, ef_search=ef_search)
                        results = _execute_plan_on_cursor(
                            cur,
                            plan,
                            fetch_limit,
                            recency_decay=data.recency_decay,
                            explain=data.explain,
                            diagnostics=search_diag,
                        )
                        results = _hydrate_search_stage1(
                            results,
                            data.document_max_chars,
                            cur=cur,
                            grounding_applies=grounding_applies,
                        )
        results = rerank_candidates(
            data.query,
            results,
            result_limit,
            explain=data.explain,
            diagnostics=rerank_diag,
            recency_decay=data.recency_decay,
        )
        if reranker_model is not None and results:
            stage1_max_chars = _stage1_reranker_document_max_chars(grounding_applies)
            effective_target_max_chars = (
                min(SEARCH_DOCUMENT_MAX_CHARS, data.document_max_chars)
                if data.document_max_chars is not None
                else SEARCH_DOCUMENT_MAX_CHARS
            )
            need_stage2_document = effective_target_max_chars > stage1_max_chars
            results = _hydrate_candidates_stage(
                results,
                document_max_chars=data.document_max_chars if need_stage2_document else None,
                include_document=need_stage2_document,
                include_metadata=True,
            )
        results = _truncate_result_documents(results, data.document_max_chars)

        partial = bool(embedding_fallback or search_diag.get("lexical_timed_out"))
        response: Dict[str, Any] = {"success": True, "results": results, "partial": partial}
        if embedding_fallback:
            response["degraded"] = True
            response["embedding_fallback"] = True
            response["fallback_score_ceiling"] = SEARCH_TEXT_WEIGHT
        reranker_skipped_overloaded = bool(rerank_diag.get("reranker_skipped_overloaded", False))
        if data.explain:
            explanation: Dict[str, Any] = {
                "reranker_applied": bool(rerank_diag.get("reranker_applied", False)),
                "reranker_skipped_overloaded": reranker_skipped_overloaded,
                "lexical_timed_out": bool(search_diag.get("lexical_timed_out", False)),
                "budget_timed_out": False,
                "cache_hit": False,
                "embedding_fallback": embedding_fallback,
                "latency_ms": round((time.time() - started_at) * 1000, 2),
            }
            if (
                rerank_diag.get("grounding_coverage_ranked")
                or rerank_diag.get("grounding_partitioned")
                or rerank_diag.get("grounding_dropped", 0) > 0
            ):
                explanation["grounding_dropped"] = int(rerank_diag.get("grounding_dropped", 0))
                explanation["grounding_coverage_ranked"] = bool(
                    rerank_diag.get("grounding_coverage_ranked", False)
                )
                explanation["grounding_partitioned"] = bool(
                    rerank_diag.get("grounding_partitioned", False)
                )
            response["explanation"] = explanation
        if not partial and not embedding_fallback and not reranker_skipped_overloaded:
            put_cached_search(cache_key, response, use_redis=use_redis_cache, categories=categories)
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
        ef_search = min(int(data.ef_search or HNSW_EF_SEARCH), 400)
        started_at = time.time()
        generation_tokens, use_redis_cache = _get_search_generation_tokens(categories)
        cache_key = search_cache_key(data, categories, result_limit, generation_tokens=generation_tokens)
        cached = get_cached_search(cache_key, use_redis=use_redis_cache)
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
        emb = get_cached_embedding_with_timeout(data.query)
        embedding_fallback = not emb

        sep = ","
        emb_str = f"[{sep.join(map(str, emb))}]" if emb else ""
        combined: list[Dict[str, Any]] = []
        completed_categories: set[str] = set()
        failed_set: set[str] = set()
        lexical_timed_out = False
        budget_timed_out = False
        executor = get_search_executor()
        deadline = time.monotonic() + SEARCH_TOTAL_BUDGET_MS / 1000.0
        if embedding_fallback:
            logger.warning("Embedding unavailable for /search-multi; using lexical-only fallback")
            (
                combined,
                failed_set,
                completed_categories,
                lexical_timed_out,
                budget_timed_out,
            ) = _lexical_fallback_multi(
                data, categories, result_limit, per_category_limit, deadline, executor=executor
            )
        elif (
            search_category_parallel is not _DEFAULT_SEARCH_CATEGORY_PARALLEL
            or search_category is not _DEFAULT_SEARCH_CATEGORY
        ):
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
                    deadline=deadline,
                )
                futures[future] = (category, cat_diag)
            try:
                for future in as_completed(futures, timeout=SEARCH_TOTAL_BUDGET_MS / 1000):
                    category, cat_diag = futures[future]
                    try:
                        cat_results = future.result()
                        if cat_results:
                            combined.extend(cat_results)
                        if cat_diag.get("budget_timed_out"):
                            budget_timed_out = True
                        else:
                            completed_categories.add(category)
                    except HTTPException:
                        raise
                    except psycopg2.errors.QueryCanceled:
                        budget_timed_out = True
                        logger.warning("Search category %s timed out after budget expired", category)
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
        else:
            shared_lexical_tsquery = build_lexical_tsquery(data.query)
            task_futures: dict[Any, tuple[str, str, Any]] = {}
            category_states: dict[str, Dict[str, Any]] = {}
            for category in categories:
                if _remaining_deadline_ms(deadline) <= 0:
                    budget_timed_out = True
                    logger.warning("Search category %s skipped after budget expired", category)
                    continue
                try:
                    plan = _prepare_category_search_plan(
                        category=category,
                        query_text=data.query,
                        emb_str=emb_str,
                        limit=per_category_limit,
                        metadata=data.metadata,
                        filters=data.filters,
                        include_inactive=data.include_inactive,
                        project=data.project,
                        base_limit=result_limit,
                        lexical_tsquery=shared_lexical_tsquery,
                        deadline=deadline,
                    )
                except HTTPException:
                    for pending_future, (_, _, releaser) in task_futures.items():
                        if not pending_future.done() and pending_future.cancel() and releaser is not None:
                            releaser()
                    raise
                except (_SearchBudgetExpired, psycopg2.errors.QueryCanceled):
                    budget_timed_out = True
                    logger.warning("Search category %s timed out preparing plan", category)
                    continue
                except Exception as exc:
                    failed_set.add(category)
                    logger.warning("Search failed for category=%s: %s", category, type(exc).__name__)
                    continue

                if plan.empty:
                    completed_categories.add(category)
                    continue

                if not plan.run_lexical:
                    category_states[category] = {
                        "mode": "vector_only",
                        "rows": [],
                        "budget_timed_out": False,
                        "failed": False,
                    }
                    future = executor.submit(_execute_vector_query_task, plan, ef_search, deadline)
                    task_futures[future] = (category, "vector_only", None)
                elif _try_acquire_parallel_lexical_slot():
                    release_slot = _make_parallel_slot_releaser()
                    category_states[category] = {
                        "mode": "parallel",
                        "rows": [],
                        "vector_done": False,
                        "lexical_done": False,
                        "budget_timed_out": False,
                        "failed": False,
                    }
                    try:
                        vec_future = executor.submit(_execute_vector_query_task, plan, ef_search, deadline)
                        lex_future = executor.submit(_execute_lexical_query_task, plan, deadline, release_slot)
                    except Exception:
                        release_slot()
                        raise
                    task_futures[vec_future] = (category, "vector", None)
                    task_futures[lex_future] = (category, "lexical", release_slot)
                else:
                    category_states[category] = {"mode": "sequential"}
                    seq_future = executor.submit(
                        _execute_category_plan_sequential,
                        plan,
                        per_category_limit,
                        data.recency_decay,
                        ef_search,
                        False,
                        deadline,
                    )
                    task_futures[seq_future] = (category, "sequential", None)

            if task_futures:
                remaining_wait_s = max(0.0, deadline - time.monotonic())
                try:
                    for future in as_completed(task_futures, timeout=remaining_wait_s):
                        category, kind, _ = task_futures[future]
                        state = category_states[category]
                        try:
                            rows_or_results, task_diag = future.result()
                            if task_diag.get("lexical_timed_out"):
                                lexical_timed_out = True
                            if task_diag.get("budget_timed_out"):
                                budget_timed_out = True
                                state["budget_timed_out"] = True

                            if kind == "sequential":
                                if rows_or_results:
                                    combined.extend(rows_or_results)
                                if not task_diag.get("budget_timed_out"):
                                    completed_categories.add(category)
                            elif kind == "vector_only":
                                if rows_or_results and not state.get("failed"):
                                    state["rows"].extend(rows_or_results)
                                if not task_diag.get("budget_timed_out") and not state.get("failed"):
                                    completed_categories.add(category)
                            elif kind == "vector":
                                if rows_or_results and not state.get("failed"):
                                    state["rows"].extend(rows_or_results)
                                state["vector_done"] = True
                            elif kind == "lexical":
                                if rows_or_results and not state.get("failed"):
                                    state["rows"].extend(rows_or_results)
                                state["lexical_done"] = True
                        except HTTPException:
                            raise
                        except psycopg2.errors.QueryCanceled:
                            budget_timed_out = True
                            state["budget_timed_out"] = True
                            logger.warning("Search category %s timed out after budget expired", category)
                        except Exception as exc:
                            state["failed"] = True
                            if "rows" in state:
                                state["rows"].clear()
                            failed_set.add(category)
                            logger.warning("Search failed for category=%s: %s", category, type(exc).__name__)

                        if (
                            state.get("mode") == "parallel"
                            and state.get("vector_done")
                            and state.get("lexical_done")
                            and not state.get("failed")
                            and not state.get("budget_timed_out")
                        ):
                            completed_categories.add(category)
                except FuturesTimeoutError:
                    budget_timed_out = True
                    logger.warning("Search budget exhausted after %d ms", SEARCH_TOTAL_BUDGET_MS)
                finally:
                    for pending_future, (_, _, releaser) in task_futures.items():
                        if not pending_future.done() and pending_future.cancel() and releaser is not None:
                            releaser()

            for category in categories:
                state = category_states.get(category)
                if (
                    state
                    and state.get("mode") in {"parallel", "vector_only"}
                    and not state.get("failed")
                    and category not in failed_set
                    and state.get("rows")
                ):
                    combined.extend(
                        combine_candidates(
                            category,
                            state["rows"],
                            per_category_limit,
                            data.recency_decay,
                            explain=False,
                        )
                    )

        failed_categories = [category for category in categories if category in failed_set]
        timed_out_categories = [
            category
            for category in categories
            if category not in completed_categories and category not in failed_set
        ]
        partial = bool(
            embedding_fallback or failed_categories or timed_out_categories or lexical_timed_out
        )

        grounding_applies = _grounding_applies_for_query(data.query)
        combined = combine_candidates("multi", combined, fetch_limit, data.recency_decay, explain=data.explain)
        combined = _hydrate_search_stage1(
            combined,
            data.document_max_chars,
            grounding_applies=grounding_applies,
        )
        rerank_diag: Dict[str, Any] = {}
        final_results = rerank_candidates(
            data.query,
            combined,
            result_limit,
            explain=data.explain,
            diagnostics=rerank_diag,
            recency_decay=data.recency_decay,
        )
        if reranker_model is not None and final_results:
            stage1_max_chars = _stage1_reranker_document_max_chars(grounding_applies)
            effective_target_max_chars = (
                min(SEARCH_DOCUMENT_MAX_CHARS, data.document_max_chars)
                if data.document_max_chars is not None
                else SEARCH_DOCUMENT_MAX_CHARS
            )
            need_stage2_document = effective_target_max_chars > stage1_max_chars
            final_results = _hydrate_candidates_stage(
                final_results,
                document_max_chars=data.document_max_chars if need_stage2_document else None,
                include_document=need_stage2_document,
                include_metadata=True,
            )
        final_results = _truncate_result_documents(final_results, data.document_max_chars)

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
        if embedding_fallback:
            response["degraded"] = True
            response["embedding_fallback"] = True
            response["fallback_score_ceiling"] = SEARCH_TEXT_WEIGHT
        reranker_skipped_overloaded = bool(rerank_diag.get("reranker_skipped_overloaded", False))
        if data.explain:
            explanation = {
                "reranker_applied": bool(rerank_diag.get("reranker_applied", False)),
                "reranker_skipped_overloaded": reranker_skipped_overloaded,
                "lexical_timed_out": lexical_timed_out,
                "budget_timed_out": budget_timed_out,
                "cache_hit": False,
                "embedding_fallback": embedding_fallback,
                "latency_ms": latency_ms,
            }
            if (
                rerank_diag.get("grounding_coverage_ranked")
                or rerank_diag.get("grounding_partitioned")
                or rerank_diag.get("grounding_dropped", 0) > 0
            ):
                explanation["grounding_dropped"] = int(rerank_diag.get("grounding_dropped", 0))
                explanation["grounding_coverage_ranked"] = bool(
                    rerank_diag.get("grounding_coverage_ranked", False)
                )
                explanation["grounding_partitioned"] = bool(
                    rerank_diag.get("grounding_partitioned", False)
                )
            response["explanation"] = explanation
        if not partial and not embedding_fallback and not reranker_skipped_overloaded:
            put_cached_search(cache_key, response, use_redis=use_redis_cache, categories=categories)
        return response
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /search-multi: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/queue-status")
def queue_status(token: str = Depends(verify_token)):
    global _queue_status_cache
    now_mono = time.monotonic()
    with _queue_status_cache_lock:
        if (
            _queue_status_cache is not None
            and now_mono - _queue_status_cache[0] < QUEUE_STATUS_CACHE_TTL_SECONDS
        ):
            return dict(_queue_status_cache[1])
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
                                lexical_index_mode_cache.pop(table_name, None)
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

        payload = {
            "success": True,
            "totals": totals,
            "categories": categories,
            "generated_at": utc_now(),
        }
        with _queue_status_cache_lock:
            _queue_status_cache = (time.monotonic(), payload)
        return dict(payload)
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
        WHEN LEFT(norm.norm_text, 21) = E'Enrichment:\\nCategory:' THEN
            CASE
                WHEN STRPOS(norm.norm_text, E'\\n\\n') > 0 THEN
                    BTRIM(
                        SUBSTRING(norm.norm_text FROM STRPOS(norm.norm_text, E'\\n\\n') + 2),
                        {EMAIL_TRIM_CHARS_SQL}
                    )
                ELSE ''
            END
        ELSE norm.norm_text
    END AS body
    LIMIT 1
) stripped
""".strip()


EMAIL_NON_EMPTY_BODY_SQL = f"""(
    CASE
        WHEN t.document IS NULL OR t.document = '' THEN FALSE
        WHEN BTRIM(LEFT(t.document, 1), {EMAIL_TRIM_CHARS_SQL}) <> ''
             AND LEFT(t.document, 21) <> E'Enrichment:\\nCategory:' THEN TRUE
        ELSE (
            BTRIM(t.document, {EMAIL_TRIM_CHARS_SQL}) <> ''
            AND (
                LEFT(BTRIM(t.document, {EMAIL_TRIM_CHARS_SQL}), 21) <> E'Enrichment:\\nCategory:'
                OR STRPOS(BTRIM(t.document, {EMAIL_TRIM_CHARS_SQL}), E'\\n\\n') > 0
            )
        )
    END
)""".strip()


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

    if strategy == "off":
        return "", ["FALSE"], []

    if strategy not in {"small_only", "large_only", "no_attachments"}:
        # "all", "", and unknown strategy values fall back to matching all non-empty bodies,
        # mirroring email_matches_strategy in enricher-worker/enrich_memory.py without lateral joins.
        return "", [EMAIL_NON_EMPTY_BODY_SQL], []

    has_attachments_sql = "stripped.body ~* 'attachments:|attachment content:'"
    no_attachments_sql = "stripped.body !~* 'attachments:|attachment content:'"

    where_clauses = ["stripped.body <> ''"]
    where_vals: list[Any] = []

    if strategy == "small_only":
        if require_no_attachments:
            where_clauses.append(
                f"(CASE WHEN CHAR_LENGTH(stripped.body) <= %s THEN {no_attachments_sql} ELSE FALSE END)"
            )
        else:
            where_clauses.append("CHAR_LENGTH(stripped.body) <= %s")
        where_vals.append(max_chars)
    elif strategy == "large_only":
        if require_no_attachments:
            where_clauses.append(
                f"(CASE WHEN CHAR_LENGTH(stripped.body) > %s THEN TRUE ELSE {has_attachments_sql} END)"
            )
        else:
            where_clauses.append("CHAR_LENGTH(stripped.body) > %s")
        where_vals.append(max_chars)
    elif strategy == "no_attachments":
        where_clauses.append(no_attachments_sql)

    return EMAIL_STRIPPED_BODY_LATERAL_SQL, where_clauses, where_vals


@app.get("/memories/{category}")
def get_memories_endpoint(
    category: str,
    limit: Optional[int] = None,
    offset: int = 0,
    needs_enrichment: Optional[str] = None,
    include_inactive: bool = True,
    before_id: Optional[int] = None,
    ids: Optional[str] = None,
    include_document: bool = True,
    email_strategy: Optional[str] = None,
    email_max_chars: int = 1500,
    email_require_no_attachments: bool = True,
    document_max_chars: Optional[int] = None,
    reflected: Optional[str] = None,
    source: Optional[str] = None,
    exclude_source: Optional[str] = None,
    exclude_retention: Optional[str] = None,
    project: Optional[str] = None,
    has_scope: Optional[bool] = None,
    lifecycle_status: Optional[str] = None,
    token: str = Depends(verify_token),
):
    try:
        if not include_document and document_max_chars is not None:
            raise HTTPException(
                status_code=422,
                detail="Cannot combine include_document=false with document_max_chars",
            )
        if document_max_chars is not None:
            if (
                isinstance(document_max_chars, bool)
                or document_max_chars < 1
                or document_max_chars > 500000
            ):
                raise HTTPException(
                    status_code=422,
                    detail="document_max_chars must be between 1 and 500000",
                )
        normalized_reflected: Optional[str] = None
        if reflected is not None:
            if not isinstance(reflected, str):
                raise HTTPException(
                    status_code=422,
                    detail="reflected must be 'true' or 'false'",
                )
            normalized_reflected = reflected.strip().lower()
            if normalized_reflected not in {"true", "false"}:
                raise HTTPException(
                    status_code=422,
                    detail="reflected must be 'true' or 'false'",
                )
        try:
            normalized_lifecycle_status = normalize_lifecycle_status(lifecycle_status)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        offset = max(0, int(offset))
        table_name = table_for(category)

        parsed_ids: Optional[list[int]] = None
        if ids is not None:
            if before_id is not None or offset != 0:
                raise HTTPException(
                    status_code=422,
                    detail="Cannot combine ids with before_id or offset",
                )
            raw_tokens = [part.strip() for part in ids.split(",") if part.strip()]
            if not raw_tokens:
                return {"success": True, "memories": []}
            parsed_ids = []
            seen_ids: set[int] = set()
            for tok in raw_tokens:
                if not re.fullmatch(r"\d+", tok):
                    raise HTTPException(
                        status_code=422,
                        detail="ids must contain comma-separated positive integer IDs",
                    )
                val = int(tok)
                if val < 1:
                    raise HTTPException(
                        status_code=422,
                        detail="ids must contain comma-separated positive integer IDs",
                    )
                if val not in seen_ids:
                    seen_ids.add(val)
                    parsed_ids.append(val)
            if len(parsed_ids) > 250:
                raise HTTPException(
                    status_code=422,
                    detail="ids may contain at most 250 integer IDs",
                )
            effective_limit = (
                len(parsed_ids) if limit is None else max(1, min(int(limit), 250))
            )
        else:
            effective_limit = max(1, min(int(50 if limit is None else limit), 250))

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
                if needs_enrichment is not None:
                    if "needs_enrichment" not in existing_cols:
                        return {"success": True, "memories": []}
                    if needs_enrichment.strip().lower() in {"true", "1", "yes"}:
                        where_clauses.append(
                            "LOWER(COALESCE(t.needs_enrichment, 'false')) IN ('true', '1', 'yes')"
                        )
                    else:
                        where_clauses.append("LOWER(t.needs_enrichment) = LOWER(%s)")
                        where_vals.append(needs_enrichment)
                if normalized_reflected == "false":
                    if "reflected" in existing_cols:
                        where_clauses.append("(t.reflected IS NULL OR LOWER(t.reflected) NOT IN ('true', '1'))")
                elif normalized_reflected == "true":
                    if "reflected" not in existing_cols:
                        return {"success": True, "memories": []}
                    where_clauses.append("LOWER(COALESCE(t.reflected, '')) IN ('true', '1')")
                if source is not None:
                    if "source" not in existing_cols:
                        return {"success": True, "memories": []}
                    where_clauses.append("t.source = %s")
                    where_vals.append(source)
                if exclude_source is not None and "source" in existing_cols:
                    where_clauses.append("(t.source IS NULL OR t.source != %s)")
                    where_vals.append(exclude_source)
                if exclude_retention is not None and "retention" in existing_cols:
                    where_clauses.append("(t.retention IS NULL OR t.retention != %s)")
                    where_vals.append(exclude_retention)
                if has_scope is not None:
                    scope_fields = [
                        f"NULLIF(btrim(t.{key}), '')"
                        for key in ("project", "repo", "repository")
                        if key in existing_cols
                    ]
                    if has_scope:
                        if not scope_fields:
                            return {"success": True, "memories": []}
                        where_clauses.append(f"COALESCE({', '.join(scope_fields)}) IS NOT NULL")
                    elif scope_fields:
                        where_clauses.append(f"COALESCE({', '.join(scope_fields)}) IS NULL")
                metadata_where_sql, metadata_where_vals = build_metadata_where(
                    None,
                    None,
                    existing_cols,
                    alias="t",
                    include_inactive=include_inactive,
                    project=project,
                    lifecycle_status=normalized_lifecycle_status,
                )
                if metadata_where_sql:
                    where_clauses.append(metadata_where_sql.removeprefix("WHERE "))
                    where_vals.extend(metadata_where_vals)

                if parsed_ids is not None:
                    where_clauses.append("t.id = ANY(%s)")
                    where_vals.append(parsed_ids)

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

                if include_document:
                    if document_max_chars is not None:
                        document_select = "LEFT(t.document::text, %s) AS document, "
                        select_vals: list[Any] = [int(document_max_chars)]
                    else:
                        document_select = "t.document, "
                        select_vals = []
                else:
                    document_select = ""
                    select_vals = []

                if before_id is not None:
                    query = f"""SELECT t.id, {document_select}{metadata_projection_for_columns(existing_cols, 't')}
                                 FROM {table_name} t {join_sql} {where_sql} ORDER BY t.id DESC LIMIT %s"""
                    params = select_vals + where_vals + [effective_limit]
                else:
                    query = f"""SELECT t.id, {document_select}{metadata_projection_for_columns(existing_cols, 't')}
                                 FROM {table_name} t {join_sql} {where_sql} ORDER BY id DESC LIMIT %s OFFSET %s"""
                    params = select_vals + where_vals + [effective_limit, offset]

                cur.execute(query, params)
                rows = cur.fetchall()

                results = []
                for row in rows:
                    if include_document:
                        results.append({
                            "id": row['id'],
                            "document": row['document'],
                            "metadata": row['metadata'],
                        })
                    else:
                        results.append({
                            "id": row['id'],
                            "metadata": row['metadata'],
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
    include_document: bool = True,
    document_offset: Optional[int] = None,
    document_limit: Optional[int] = None,
    token: str = Depends(verify_token),
):
    if not include_document and (document_offset is not None or document_limit is not None):
        raise HTTPException(
            status_code=422,
            detail="Cannot combine include_document=false with document_offset or document_limit",
        )
    if (document_offset is None) != (document_limit is None):
        raise HTTPException(
            status_code=422,
            detail="document_offset and document_limit must both be provided together",
        )
    if document_offset is not None and document_limit is not None:
        if document_offset < 0 or not 1 <= document_limit <= 16000:
            raise HTTPException(
                status_code=422,
                detail="Expected document_offset >= 0 and document_limit 1-16000",
            )
    table_name = table_for(category)
    parsed_id = parse_memory_id(memory_id)
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (table_name,))
                if not cur.fetchone()['to_regclass']:
                    raise HTTPException(status_code=404, detail="Memory not found")
                columns = existing_columns(cur, table_name)
                metadata_sql = metadata_projection_for_columns(columns, 't')

                if not include_document:
                    query = f"""SELECT id,
                                 {metadata_sql}
                                 FROM {table_name} t WHERE id = %s LIMIT 1"""
                    cur.execute(query, (parsed_id,))
                elif document_offset is not None and document_limit is not None:
                    query = f"""SELECT id,
                                 SUBSTRING(COALESCE(document, '') FROM %s FOR %s) AS document,
                                 CHAR_LENGTH(COALESCE(document, '')) AS document_length,
                                 {metadata_sql}
                                 FROM {table_name} t WHERE id = %s LIMIT 1"""
                    cur.execute(query, (document_offset + 1, document_limit, parsed_id))
                else:
                    query = f"""SELECT id, document,
                                 {metadata_sql}
                                 FROM {table_name} t WHERE id = %s LIMIT 1"""
                    cur.execute(query, (parsed_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Memory not found")

                if not include_document:
                    memory_payload = {
                        "id": row['id'],
                        "metadata": row['metadata'],
                    }
                elif document_offset is not None and document_limit is not None:
                    memory_payload = {
                        "id": row['id'],
                        "document": row['document'],
                        "document_length": row['document_length'],
                        "metadata": row['metadata'],
                    }
                else:
                    memory_payload = {
                        "id": row['id'],
                        "document": row['document'],
                        "metadata": row['metadata'],
                    }

                return {
                    "success": True,
                    "memory": memory_payload,
                }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /memories/{category}/{memory_id}: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


def _history_linked_ref(
    current_category: str,
    metadata: Any,
    category_key: str,
    id_key: str,
) -> Optional[tuple[str, str]]:
    if not isinstance(metadata, dict):
        return None
    raw_id_val = metadata.get(id_key)
    raw_id = "" if raw_id_val is None else str(raw_id_val).strip()
    if not raw_id:
        return None
    raw_cat_val = metadata.get(category_key)
    raw_category = "" if raw_cat_val is None else str(raw_cat_val).strip()
    return (raw_category or current_category, raw_id)


@app.get("/memories/{category}/{memory_id}/history")
def get_memory_history_endpoint(
    category: str,
    memory_id: str,
    max_hops: int = 20,
    document_limit: int = 512,
    include_start: bool = True,
    supersedes_category: Optional[str] = None,
    supersedes_id: Optional[str] = None,
    superseded_by_category: Optional[str] = None,
    superseded_by_id: Optional[str] = None,
    allowed_categories: Optional[str] = None,
    token: str = Depends(verify_token),
):
    if isinstance(max_hops, bool) or not 1 <= max_hops <= 50:
        raise HTTPException(status_code=422, detail="max_hops must be between 1 and 50")
    if isinstance(document_limit, bool) or not 1 <= document_limit <= 16000:
        raise HTTPException(status_code=422, detail="document_limit must be between 1 and 16000")

    if allowed_categories is None:
        active_allowed_categories = set(ALLOWED_CATEGORIES)
    else:
        # The allowlist only narrows: a gateway may enable categories this backend does not.
        active_allowed_categories = ALLOWED_CATEGORIES & {
            entry.strip() for entry in allowed_categories.split(",")
        }
        if not active_allowed_categories:
            raise HTTPException(
                status_code=422,
                detail="allowed_categories must contain at least one enabled category",
            )

    table_for(category)
    if category not in active_allowed_categories:
        raise HTTPException(status_code=422, detail=f"Category is not enabled: {category}")

    resolved_supersedes_category: Optional[str] = None
    resolved_supersedes_id: Optional[str] = None
    if supersedes_category is not None or supersedes_id is not None:
        if supersedes_id is None or not str(supersedes_id).strip():
            raise HTTPException(
                status_code=422,
                detail="supersedes_id is required when supersedes_category is provided",
            )
        resolved_supersedes_id = str(supersedes_id).strip()
        resolved_supersedes_category = (
            supersedes_category if supersedes_category is not None else category
        )
        table_for(resolved_supersedes_category)
        if resolved_supersedes_category not in active_allowed_categories:
            raise HTTPException(
                status_code=422,
                detail=f"Category is not enabled: {resolved_supersedes_category}",
            )

    resolved_superseded_by_category: Optional[str] = None
    resolved_superseded_by_id: Optional[str] = None
    if superseded_by_category is not None or superseded_by_id is not None:
        if superseded_by_id is None or not str(superseded_by_id).strip():
            raise HTTPException(
                status_code=422,
                detail="superseded_by_id is required when superseded_by_category is provided",
            )
        resolved_superseded_by_id = str(superseded_by_id).strip()
        resolved_superseded_by_category = (
            superseded_by_category if superseded_by_category is not None else category
        )
        table_for(resolved_superseded_by_category)
        if resolved_superseded_by_category not in active_allowed_categories:
            raise HTTPException(
                status_code=422,
                detail=f"Category is not enabled: {resolved_superseded_by_category}",
            )

    has_link_hints = resolved_supersedes_id is not None or resolved_superseded_by_id is not None

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = '4s'")
                table_cache: Dict[str, Optional[tuple[str, str]]] = {}

                def resolve_table(cat: str) -> Optional[tuple[str, str]]:
                    if cat in table_cache:
                        return table_cache[cat]
                    table_name = table_for(cat)
                    cur.execute("SELECT to_regclass(%s)", (table_name,))
                    reg_row = cur.fetchone()
                    reg_val = (
                        reg_row.get("to_regclass")
                        if hasattr(reg_row, "get")
                        else (reg_row[0] if reg_row else None)
                    )
                    if not reg_val:
                        table_cache[cat] = None
                        return None
                    columns = existing_columns(cur, table_name)
                    metadata_sql = metadata_projection_for_columns(columns, "t")
                    entry = (table_name, metadata_sql)
                    table_cache[cat] = entry
                    return entry

                def fetch_row(cat: str, parsed_id: int) -> Optional[Dict[str, Any]]:
                    resolved = resolve_table(cat)
                    if resolved is None:
                        return None
                    table_name, metadata_sql = resolved
                    query = (
                        f"SELECT id, "
                        f"SUBSTRING(COALESCE(document, '') FROM 1 FOR %s) AS document, "
                        f"{metadata_sql} "
                        f"FROM {table_name} t WHERE id = %s LIMIT 1"
                    )
                    cur.execute(query, (document_limit, parsed_id))
                    row = cur.fetchone()
                    if not row:
                        return None
                    return {
                        "category": cat,
                        "id": str(row["id"]),
                        "document": row["document"],
                        "metadata": row["metadata"] if isinstance(row["metadata"], dict) else {},
                    }

                if include_start or not has_link_hints:
                    parsed_start_id = parse_memory_id(memory_id)
                    start_node = fetch_row(category, parsed_start_id)
                    if start_node is None:
                        raise HTTPException(status_code=404, detail="Memory not found")
                    start_id = start_node["id"]
                else:
                    try:
                        start_id = str(parse_memory_id(memory_id))
                    except HTTPException:
                        start_id = str(memory_id).strip()
                    start_meta: Dict[str, Any] = {}
                    if resolved_supersedes_id is not None:
                        start_meta["supersedes_category"] = resolved_supersedes_category
                        start_meta["supersedes_id"] = resolved_supersedes_id
                    if resolved_superseded_by_id is not None:
                        start_meta["superseded_by_category"] = resolved_superseded_by_category
                        start_meta["superseded_by_id"] = resolved_superseded_by_id
                    start_node = {
                        "category": category,
                        "id": start_id,
                        "document": "",
                        "metadata": start_meta,
                    }

                visited: set[tuple[str, str]] = {(category, start_id)}

                def walk_direction(
                    origin: Dict[str, Any],
                    category_key: str,
                    id_key: str,
                    budget: int,
                ) -> tuple[List[Dict[str, Any]], bool, bool]:
                    collected: List[Dict[str, Any]] = []
                    dir_truncated = False
                    dir_broken_link = False
                    current = origin
                    while True:
                        link = _history_linked_ref(
                            current["category"],
                            current.get("metadata"),
                            category_key,
                            id_key,
                        )
                        if not link:
                            break
                        next_cat, next_raw_id = link
                        if (next_cat, next_raw_id) in visited:
                            dir_truncated = True
                            break
                        if len(collected) >= budget:
                            dir_truncated = True
                            break
                        if next_cat not in active_allowed_categories:
                            dir_broken_link = True
                            break
                        try:
                            table_for(next_cat)
                            parsed_next_id = parse_memory_id(next_raw_id)
                        except HTTPException:
                            dir_broken_link = True
                            break
                        normalized_key = (next_cat, str(parsed_next_id))
                        if normalized_key in visited:
                            dir_truncated = True
                            break
                        nxt = fetch_row(next_cat, parsed_next_id)
                        if nxt is None:
                            dir_broken_link = True
                            break
                        resolved_key = (nxt["category"], nxt["id"])
                        if resolved_key in visited:
                            dir_truncated = True
                            break
                        visited.add(resolved_key)
                        collected.append(nxt)
                        current = nxt
                    return collected, dir_truncated, dir_broken_link

                forward, forward_truncated, forward_broken_link = walk_direction(
                    start_node,
                    "superseded_by_category",
                    "superseded_by_id",
                    max_hops,
                )
                remaining_budget = max(0, max_hops - len(forward))
                backward, backward_truncated, backward_broken_link = walk_direction(
                    start_node,
                    "supersedes_category",
                    "supersedes_id",
                    remaining_budget,
                )

                ordered = (
                    list(reversed(backward)) + [start_node] + forward
                    if include_start
                    else list(reversed(backward)) + forward
                )
                return {
                    "success": True,
                    "items": ordered,
                    "requested": {"category": category, "id": start_id},
                    "requested_index": len(backward),
                    "count": len(ordered),
                    "max_hops": max_hops,
                    "truncated": forward_truncated or backward_truncated,
                    "broken_link": forward_broken_link or backward_broken_link,
                }
    except HTTPException:
        raise
    except psycopg2.errors.QueryCanceled as exc:
        raise HTTPException(status_code=503, detail="History lookup timed out") from exc
    except Exception as exc:
        logger.exception("Memory history lookup failed")
        raise HTTPException(status_code=500, detail="History lookup failed") from exc


_RELATED_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
RELATED_STATEMENT_TIMEOUT = "4s"


def _parse_related_to_refs(current_category: str, value: Any) -> list[tuple[str, Any]]:
    """Parse a stored related_to value into unique (category, id) pairs; numeric ids become ints."""
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            pass
    refs: list[tuple[str, Any]] = []
    for entry in value if isinstance(value, list) else [value]:
        if isinstance(entry, float) and entry.is_integer():
            entry = int(entry)
        if isinstance(entry, bool) or not isinstance(entry, (str, int)):
            continue
        category, slash, ref_id = str(entry).strip().rpartition("/")
        category = category.strip().lower() if slash else current_category
        ref_id = ref_id.strip()
        if category not in ALLOWED_CATEGORIES or not _RELATED_ID_RE.fullmatch(ref_id):
            continue
        is_row_id = ref_id.isdecimal() and int(ref_id) <= 2147483647
        refs.append((category, int(ref_id) if is_row_id else ref_id))
    return list(dict.fromkeys(refs))


@app.get("/memories/{category}/{memory_id}/related")
def get_memory_related_endpoint(
    category: str,
    memory_id: str,
    categories: Optional[str] = None,
    limit: int = 20,
    document_limit: int = 240,
    include_inactive: bool = False,
    token: str = Depends(verify_token),
):
    if not 1 <= limit <= 50:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 50")
    if not 1 <= document_limit <= 16000:
        raise HTTPException(status_code=422, detail="document_limit must be between 1 and 16000")
    table_for(category)
    start_id = parse_memory_id(memory_id)
    # The list only narrows: a gateway may enable categories this backend does not.
    wanted = sorted(ALLOWED_CATEGORIES) if categories is None else [c.strip() for c in categories.split(",")]
    allowed = [c for c in dict.fromkeys(wanted) if c in ALLOWED_CATEGORIES]

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL statement_timeout = %s", (RELATED_STATEMENT_TIMEOUT,))

                def active_sql(columns: set[str]) -> tuple[str, list[Any]]:
                    where, values = build_metadata_where(None, None, columns, include_inactive=include_inactive)
                    return where.removeprefix("WHERE ") or "TRUE", values

                def load(cat: str, ids: list[int]) -> dict[int, dict]:
                    table_name = table_for(cat)
                    columns = existing_columns(cur, table_name)
                    if not ids or not columns:
                        return {}
                    active, values = active_sql(columns)
                    cur.execute(
                        f"SELECT id, ({active}) AS active, "
                        f"SUBSTRING(COALESCE(document, '') FROM 1 FOR %s) AS document, "
                        f"{metadata_projection_for_columns(columns, 't')} "
                        f"FROM {table_name} t WHERE id = ANY(%s)",
                        (*values, document_limit + 1, ids),
                    )
                    return {row["id"]: row for row in cur.fetchall()}

                def item(cat: str, row: dict) -> dict:
                    return {"category": cat, "id": str(row["id"]), "document": row["document"], "metadata": row["metadata"]}

                start = load(category, [start_id]).get(start_id)
                if not start:
                    raise HTTPException(status_code=404, detail="Memory not found")

                refs = [
                    ref for ref in _parse_related_to_refs(category, start["metadata"].get("related_to"))
                    if ref[0] in allowed
                ]
                found = {
                    cat: load(cat, [i for c, i in refs if c == cat and isinstance(i, int)])
                    for cat in dict.fromkeys(c for c, _ in refs)
                }
                related_to = []
                for cat, ref_id in refs:
                    row = found[cat].get(ref_id)
                    if row is None:
                        related_to.append({"category": cat, "id": str(ref_id), "missing": True})
                    elif not row["active"]:
                        related_to.append({"category": cat, "id": str(ref_id), "inactive": True})
                    else:
                        related_to.append(item(cat, row))

                referenced_by: list[dict] = []
                for cat in allowed:
                    room = limit + 1 - len(referenced_by)  # one extra match proves truncation
                    table_name = table_for(cat)
                    columns = existing_columns(cur, table_name)
                    if room <= 0 or "related_to" not in columns:
                        continue
                    active, values = active_sql(columns)
                    # The regex only narrows candidates to any spelling of the id. The parser
                    # decides, so there is no SQL LIMIT that false candidates could use up.
                    extra_sql, extra = (
                        ("t.id <> %s", start_id) if cat == category
                        else ("t.related_to ILIKE %s", f"%{category}%")
                    )
                    cur.execute(
                        f"SELECT id, related_to FROM {table_name} t "
                        f"WHERE t.related_to IS NOT NULL AND t.related_to ~ %s AND {active} AND {extra_sql} "
                        f"ORDER BY t.id DESC",
                        (rf"(^|[^0-9])0*{start_id}([^0-9]|$)", *values, extra),
                    )
                    ids = [
                        row["id"] for row in cur.fetchall()
                        if (category, start_id) in _parse_related_to_refs(cat, row["related_to"])
                    ][:room]
                    rows = load(cat, ids)
                    referenced_by += [item(cat, rows[i]) for i in ids if i in rows]

                return {
                    "success": True,
                    "requested": {"category": category, "id": str(start_id)},
                    "related_to": related_to,
                    "referenced_by": referenced_by[:limit],
                    "truncated": len(referenced_by) > limit,
                }
    except HTTPException:
        raise
    except psycopg2.errors.QueryCanceled as exc:
        raise HTTPException(status_code=503, detail="Related memory lookup timed out") from exc
    except Exception as exc:
        logger.exception("Related memory lookup failed")
        raise HTTPException(status_code=500, detail="Related memory lookup failed") from exc

@app.get("/memories/emails/{memory_id}/thread")
def get_email_thread_endpoint(
    memory_id: str,
    limit: int = 20,
    offset: int = 0,
    token: str = Depends(verify_token),
):
    try:
        parsed_id = parse_memory_id(memory_id)
        try:
            limit_value = max(1, min(int(limit), EMAIL_THREAD_MAX_LIMIT))
            offset_value = max(0, int(offset))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Invalid limit or offset")
        with get_db_connection() as conn:
            table_name = table_for("emails")
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (table_name,))
                regclass_row = cur.fetchone()
                regclass_value = regclass_row.get("to_regclass") if hasattr(regclass_row, "get") else None
                if not regclass_value:
                    raise HTTPException(status_code=404, detail="Memory not found")
                columns = existing_columns(cur, table_name)

                rows = []
                if EMAIL_THREAD_REQUIRED_COLUMNS.issubset(columns):
                    cur.execute("SET LOCAL statement_timeout = '4s'")
                    cur.execute(build_email_thread_sql(table_name, columns),
                                (parsed_id, EMAIL_THREAD_MAX_NODES + 1, EMAIL_THREAD_PREVIEW_CHARS))
                    rows = cur.fetchall()
                if not rows:
                    anchor = _fetch_single_active_email(cur, table_name, columns, parsed_id)
                    if not anchor:
                        raise HTTPException(404, "Memory not found")
                    return {"messages": [] if offset_value else [_thread_message_from_row(anchor)],
                            "total": 1, "partial": True}

        partial = len(rows) > EMAIL_THREAD_MAX_NODES
        rows = sorted(rows[:EMAIL_THREAD_MAX_NODES], key=_thread_chrono_sort_key)
        headers = [row["metadata"] or {} for row in rows]
        known = {normalize_thread_message_id(h.get("message_id")) for h in headers}
        for header in headers:
            parents = thread_reference_tokens(header.get("references_ids"))
            parent = normalize_thread_message_id(header.get("in_reply_to"))
            if parent:
                parents.append(parent)
            if any(p not in known for p in parents) or (
                "thread_headers_version" in columns and not header.get("thread_headers_version")
            ):
                partial = True
        page = rows[offset_value:offset_value + limit_value]
        return {"messages": [_thread_message_from_row(row) for row in page],
                "total": len(rows), "partial": partial}
    except HTTPException:
        raise
    except psycopg2.errors.QueryCanceled as exc:
        raise HTTPException(503, "Thread lookup timed out") from exc
    except Exception as exc:
        logger.exception("Email thread lookup failed")
        raise HTTPException(500, "Thread lookup failed") from exc


def _is_reactivating_lifecycle_status(sanitized_metadata: Dict[str, Any]) -> bool:
    if "lifecycle_status" not in sanitized_metadata:
        return False
    val = sanitized_metadata["lifecycle_status"]
    if val is None:
        return True
    cleaned = str(val).strip().lower()
    return cleaned == "" or cleaned == "active"


def _is_archiving_lifecycle_status(sanitized_metadata: Dict[str, Any]) -> bool:
    if "lifecycle_status" not in sanitized_metadata:
        return False
    val = sanitized_metadata["lifecycle_status"]
    if val is None:
        return False
    return str(val).strip().lower() == "archived"


_SUPERSEDED_MUTATION_ACTIONS = {
    "restore": "cannot be restored",
    "edit_content": "cannot have its content edited",
    "rearchive": "cannot be re-archived",
}


def _blocked_superseded_mutation(
    data: MemoryUpdate, sanitized_metadata: Dict[str, Any]
) -> Optional[str]:
    if _is_reactivating_lifecycle_status(sanitized_metadata):
        return "restore"
    if data.content is not None or data.embedding_text is not None:
        return "edit_content"
    if _is_archiving_lifecycle_status(sanitized_metadata):
        return "rearchive"
    return None


def _blocked_supersession_link_keys(metadata: Optional[Dict[str, Any]]) -> list[str]:
    blocked: set[str] = set()
    for key in metadata or {}:
        safe_key = safe_metadata_key(key)
        if safe_key in SUPERSESSION_LINK_METADATA_KEYS:
            blocked.add(safe_key)
            continue
        punct_normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
        if punct_normalized in SUPERSESSION_LINK_METADATA_KEYS:
            blocked.add(punct_normalized)
    return sorted(blocked)


@app.post("/update")
@app.post("/cascade-update")
def update(data: MemoryUpdate, token: str = Depends(verify_token)):
    try:
        table_name = table_for(data.category)
        memory_id = parse_memory_id(data.id)
        blocked_link_keys = _blocked_supersession_link_keys(data.metadata)
        if blocked_link_keys:
            keys_list = ", ".join(blocked_link_keys)
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Supersession link metadata cannot be modified directly via /update ({keys_list}); "
                    "use /supersede or /delete instead."
                ),
            )
        with get_db_connection() as conn:
            with schema_cache_lock:
                known_table = table_name in schema_cache
            if not known_table:
                with conn.cursor() as cur:
                    cur.execute("SELECT to_regclass(%s)", (table_name,))
                    if not cur.fetchone()['to_regclass']:
                        raise HTTPException(status_code=404, detail="Memory not found")

            metadata = dict(data.metadata or {})
            if data.related_to is not None:
                for existing_key in [k for k in list(metadata.keys()) if safe_metadata_key(k) == "related_to"]:
                    del metadata[existing_key]
                metadata["related_to"] = json.dumps(data.related_to) if data.related_to else None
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
                
            sanitized_metadata = sanitize_metadata_columns(metadata, category=data.category)
            blocked_mutation = _blocked_superseded_mutation(data, sanitized_metadata)
            for safe_key, val in sanitized_metadata.items():
                set_clauses.append(f"{safe_key} = %s")
                set_vals.append(val)
                
            set_vals.append(memory_id)
            guard = ""
            if data.expected_mail is not None:
                if data.category != "emails" or set(data.expected_mail) != set(MAIL_GUARD_FIELDS):
                    raise HTTPException(422, "Incomplete email identity")
                # Only trusted constant column names are interpolated.
                with conn.cursor() as cur:
                    columns = existing_columns(cur, table_name)
                for key in MAIL_GUARD_FIELDS:
                    if key in columns:
                        guard += f" AND {key} IS NOT DISTINCT FROM %s"
                        set_vals.append(data.expected_mail[key])
                    elif data.expected_mail[key] is not None:
                        raise HTTPException(409, "Mailbox identity changed")
                if "lifecycle_status" in columns:
                    guard += " AND coalesce(lifecycle_status,'active')='active'"
            set_sql = ", ".join(set_clauses)
            
            for attempt in range(2):
                try:
                    with conn.cursor() as cur:
                        if blocked_mutation is not None:
                            cols = existing_columns(cur, table_name)
                            if "superseded_by_id" in cols or "lifecycle_status" in cols:
                                select_cols = ", ".join(
                                    col
                                    for col in ("superseded_by_category", "superseded_by_id", "lifecycle_status")
                                    if col in cols
                                )
                                cur.execute(
                                    f"SELECT {select_cols} FROM {table_name} WHERE id = %s FOR UPDATE",
                                    (memory_id,),
                                )
                                lock_row = cur.fetchone()
                                if not lock_row:
                                    if data.expected_mail is not None:
                                        raise HTTPException(409, "Mailbox identity changed")
                                    raise HTTPException(status_code=404, detail="Memory not found")
                                existing_superseded_by_id = str(lock_row.get("superseded_by_id") or "").strip()
                                existing_lifecycle_status = (
                                    str(lock_row.get("lifecycle_status") or "").strip().lower()
                                )
                                if existing_superseded_by_id or existing_lifecycle_status == "superseded":
                                    if existing_superseded_by_id:
                                        existing_superseded_by_category = (
                                            str(lock_row.get("superseded_by_category") or "").strip()
                                            or data.category
                                        )
                                        detail = (
                                            f"Memory {data.category}/{data.id} has already been superseded by "
                                            f"{existing_superseded_by_category}/{existing_superseded_by_id} "
                                            f"and {_SUPERSEDED_MUTATION_ACTIONS[blocked_mutation]}"
                                        )
                                    else:
                                        detail = (
                                            f"Memory {data.category}/{data.id} has already been superseded "
                                            f"and {_SUPERSEDED_MUTATION_ACTIONS[blocked_mutation]}"
                                        )
                                    raise HTTPException(
                                        status_code=409,
                                        detail=detail,
                                    )
                        cur.execute(f"UPDATE {table_name} SET {set_sql} WHERE id = %s{guard}", set_vals)
                        if cur.rowcount == 0 and data.expected_mail is not None:
                            raise HTTPException(409, "Mailbox identity changed")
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
        invalidate_search_cache(data.category)
        return {"success": True, "embedding_queued": needs_embedding_refresh}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /update: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


def _inherited_related_to(value: Any, previous_category: str, category: str) -> Optional[str]:
    """Return stored links for a successor. Bare IDs are relative to the record's own category."""
    cleaned = sanitize(str(value if value is not None else "")).strip()
    try:
        links = json.loads(cleaned)
    except (ValueError, RecursionError):
        links = None
    if cleaned == "" or links == []:
        return None
    if previous_category == category:
        return cleaned
    if not isinstance(links, list):
        links = [cleaned]
    return json.dumps([
        link if "/" in link else f"{previous_category}/{link}"
        for link in (str(item).strip() for item in links)
        if link
    ])


@app.post("/supersede")
def supersede(data: MemorySupersede, token: str = Depends(verify_token)):
    try:
        prev_table_name = table_for(data.previous_category)
        table_name = table_for(data.category)
        previous_id = parse_memory_id(data.previous_id)
        blocked_link_keys = sorted(
            set(_blocked_supersession_link_keys(data.metadata))
            | set(_blocked_supersession_link_keys(data.previous_metadata))
        )
        if blocked_link_keys:
            keys_list = ", ".join(blocked_link_keys)
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Supersession link metadata cannot be set directly via /supersede ({keys_list}); "
                    "supersession links are managed automatically."
                ),
            )

        clean_content = sanitize(data.content)
        embedding_source = resolve_embedding_source(data.content, data.embedding_text)
        if not embedding_source:
            raise HTTPException(status_code=422, detail="No embedding source provided.")
        embedding_source_override = sanitize(data.embedding_text) if data.embedding_text is not None else None
        if embedding_source_override == clean_content:
            embedding_source_override = None

        now_str = str(time.time())
        metadata = dict(data.metadata or {})
        if data.related_to is not None:
            for existing_key in [k for k in list(metadata.keys()) if safe_metadata_key(k) == "related_to"]:
                del metadata[existing_key]
            if data.related_to:
                metadata["related_to"] = json.dumps(data.related_to)
        previous_metadata = dict(data.previous_metadata or {})
        resolved_lifecycle_status: Optional[str] = None
        for existing_key in [k for k in list(previous_metadata.keys()) if safe_metadata_key(k) == "lifecycle_status"]:
            raw_status = previous_metadata.pop(existing_key)
            cleaned_status = normalize_lifecycle_status_write_value(raw_status)
            if cleaned_status is not None:
                resolved_lifecycle_status = cleaned_status
        if resolved_lifecycle_status == "active":
            raise HTTPException(
                status_code=422,
                detail="Superseded memory cannot keep lifecycle_status='active'.",
            )
        previous_metadata["lifecycle_status"] = resolved_lifecycle_status or "archived"

        metadata.update(supersedes_category=data.previous_category, supersedes_id=str(previous_id))
        previous_metadata.update(superseded_by_category=data.category, superseded_by_id="")

        explicit_scope_keys = ("project", "repo", "repository")
        all_scope_keys = ("project", "repo", "repository", "enrichment_project")
        has_explicit_scope = any(
            safe_metadata_key(k) in explicit_scope_keys and v is not None and str(v).strip() != ""
            for k, v in metadata.items()
        )
        has_explicit_related_to = any(
            safe_metadata_key(k) == "related_to" and v is not None and str(v).strip() != ""
            for k, v in metadata.items()
        )
        need_project_scope = data.inherit_project_scope and not has_explicit_scope
        need_related_to = data.related_to is None and not has_explicit_related_to

        # Ensure schema columns before the write transaction because _ensure_table commits.
        with get_db_connection() as ddl_conn:
            with ddl_conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (prev_table_name,))
                if not cur.fetchone()['to_regclass']:
                    raise HTTPException(status_code=404, detail="Memory not found")
                if need_project_scope or need_related_to:
                    prev_cols = existing_columns(cur, prev_table_name)
                    select_cols: list[str] = []
                    if need_project_scope:
                        select_cols.extend(col for col in all_scope_keys if col in prev_cols)
                    if need_related_to and "related_to" in prev_cols:
                        select_cols.append("related_to")
                    if select_cols:
                        cur.execute(
                            f"SELECT {', '.join(select_cols)} FROM {prev_table_name} WHERE id = %s",
                            (previous_id,),
                        )
                        prev_row = cur.fetchone()
                        if prev_row:
                            if need_project_scope:
                                inherited_scope: dict[str, str] = {}
                                for key in explicit_scope_keys:
                                    if key in prev_row and prev_row[key] is not None:
                                        cleaned = sanitize(str(prev_row[key])).strip()
                                        if cleaned:
                                            inherited_scope[key] = cleaned
                                if not inherited_scope and "enrichment_project" in prev_row and prev_row["enrichment_project"] is not None:
                                    cleaned = sanitize(str(prev_row["enrichment_project"])).strip()
                                    if cleaned:
                                        inherited_scope["project"] = cleaned
                                for scope_key, scope_val in inherited_scope.items():
                                    for existing_key in [k for k in list(metadata.keys()) if safe_metadata_key(k) == scope_key]:
                                        del metadata[existing_key]
                                    metadata[scope_key] = scope_val
                            if need_related_to:
                                inherited_related = _inherited_related_to(
                                    prev_row.get("related_to"), data.previous_category, data.category
                                )
                                if inherited_related:
                                    for existing_key in [k for k in list(metadata.keys()) if safe_metadata_key(k) == "related_to"]:
                                        del metadata[existing_key]
                                    metadata["related_to"] = inherited_related
            if data.previous_category == data.category:
                _ensure_table(ddl_conn, data.category, {**previous_metadata, **metadata})
            else:
                _ensure_table(ddl_conn, data.previous_category, previous_metadata)
                _ensure_table(ddl_conn, data.category, metadata)

        set_clauses = ["updated_at = %s"]
        set_vals: list[Any] = [now_str]
        for safe_key, val in sanitize_metadata_columns(previous_metadata, category=data.previous_category).items():
            set_clauses.append(f"{safe_key} = %s")
            set_vals.append(val)
        set_vals.append(previous_id)
        set_sql = ", ".join(set_clauses)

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
        sanitized_metadata = sanitize_metadata_columns(metadata, category=data.category)
        for safe_key, val in sanitized_metadata.items():
            cols.append(safe_key)
            vals.append(val)

        placeholders = ", ".join(["%s"] * len(vals))
        col_str = ", ".join(cols)

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (prev_table_name,))
                if not cur.fetchone()['to_regclass']:
                    raise HTTPException(status_code=404, detail="Memory not found")

                cur.execute(
                    f"SELECT superseded_by_category, superseded_by_id, lifecycle_status FROM {prev_table_name} WHERE id = %s FOR UPDATE",
                    (previous_id,),
                )
                prev_lock_row = cur.fetchone()
                if not prev_lock_row:
                    raise HTTPException(status_code=404, detail="Memory not found")
                existing_superseded_by_id = str(prev_lock_row.get("superseded_by_id") or "").strip()
                existing_lifecycle_status = str(prev_lock_row.get("lifecycle_status") or "").strip().lower()
                if existing_superseded_by_id or existing_lifecycle_status == "superseded":
                    if existing_superseded_by_id:
                        existing_superseded_by_category = (
                            str(prev_lock_row.get("superseded_by_category") or "").strip()
                            or data.previous_category
                        )
                        detail = (
                            f"Memory {data.previous_category}/{data.previous_id} has already been superseded by "
                            f"{existing_superseded_by_category}/{existing_superseded_by_id}"
                        )
                    else:
                        detail = f"Memory {data.previous_category}/{data.previous_id} has already been superseded"
                    raise HTTPException(
                        status_code=409,
                        detail=detail,
                    )

                cur.execute(f"UPDATE {prev_table_name} SET {set_sql} WHERE id = %s", set_vals)
                if cur.rowcount == 0:
                    raise HTTPException(status_code=404, detail="Memory not found")

                cur.execute(
                    f"INSERT INTO {table_name} ({col_str}) VALUES ({placeholders}) RETURNING id",
                    vals,
                )
                mem_id = cur.fetchone()['id']
                cur.execute(
                    f"UPDATE {prev_table_name} SET superseded_by_id = %s WHERE id = %s",
                    (str(mem_id), previous_id),
                )
            conn.commit()

        invalidate_search_cache([data.previous_category, data.category])
        response_metadata = _sync_response_lifecycle_status(
            {k: v for k, v in metadata.items() if v is not None},
            sanitized_metadata,
        )
        return {
            "success": True,
            "memory": {
                "id": mem_id,
                "category": data.category,
                "document": data.content,
                "metadata": response_metadata,
            },
            "previous": {
                "id": data.previous_id,
                "category": data.previous_category,
                "status": previous_metadata["lifecycle_status"],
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

def _parse_supersession_link_ref(
    row: Dict[str, Any],
    category_key: str,
    id_key: str,
    default_category: str,
    self_key: tuple[str, int],
) -> Optional[tuple[str, str, int]]:
    raw_id = str(row.get(id_key) or "").strip()
    if not raw_id:
        return None
    category = str(row.get(category_key) or "").strip() or default_category
    try:
        table_name = table_for(category)
        parsed_id = parse_memory_id(raw_id)
    except HTTPException:
        return None
    if (category, parsed_id) == self_key:
        return None
    return (category, table_name, parsed_id)


DELETE_LINK_LOCK_MAX_ATTEMPTS = 5
SUPERSESSION_LINK_COLUMNS = (
    "supersedes_category",
    "supersedes_id",
    "superseded_by_category",
    "superseded_by_id",
)


def _supersession_link_columns(cols: set[str]) -> list[str]:
    return [col for col in SUPERSESSION_LINK_COLUMNS if col in cols]


def _delete_rows_with_supersession_repair(
    conn,
    cur,
    category: str,
    table_name: str,
    cols: set[str],
    link_cols: list[str],
    initial_rows: list[dict[str, Any]],
    *,
    require_existing: bool = True,
    target_predicates: Optional[dict[int, list[tuple[str, list[Any]]]]] = None,
) -> tuple[list[int], list[str]]:
    """Transactionally repair supersession links and delete one or more rows.

    Expects ``initial_rows`` to contain ``id`` plus ``link_cols`` from rows
    already locked ``FOR UPDATE`` in ``table_name``. If any target row carries
    supersession pointers, all targets and their referenced neighbours are
    re-locked together in canonical ``(table_name, row_id)`` order before any
    links are spliced or rows deleted.
    """
    active_target_ids: list[int] = []
    target_refs: dict[int, tuple[Optional[tuple[str, str, int]], Optional[tuple[str, str, int]]]] = {}
    has_any_links = False

    for row in initial_rows:
        row_id = row["id"]
        if row_id in target_refs:
            continue
        active_target_ids.append(row_id)
        self_key = (category, row_id)
        pred_ref = _parse_supersession_link_ref(
            row,
            "supersedes_category",
            "supersedes_id",
            category,
            self_key,
        )
        succ_ref = _parse_supersession_link_ref(
            row,
            "superseded_by_category",
            "superseded_by_id",
            category,
            self_key,
        )
        target_refs[row_id] = (pred_ref, succ_ref)
        if pred_ref is not None or succ_ref is not None:
            has_any_links = True

    if not active_target_ids:
        return [], []

    touched_categories: list[str] = []

    if has_any_links:
        neighbor_exists: dict[tuple[str, int], bool] = {}
        neighbor_rows: dict[tuple[str, int], dict[str, Any]] = {}
        neighbor_tables: dict[tuple[str, int], str] = {}
        neighbor_cols_map: dict[str, set[str]] = {table_name: cols}
        locked_target_rows: dict[int, dict[str, Any]] = {}
        locked_consistent = False

        for _ in range(DELETE_LINK_LOCK_MAX_ATTEMPTS):
            # Release the initial (or stale) target locks before acquiring
            # multi-row locks in canonical (table_name, row_id) order.
            conn.rollback()
            table_exists_cache: dict[str, bool] = {table_name: True}
            neighbor_exists = {}
            neighbor_rows = {}
            neighbor_tables = {}
            neighbor_cols_map = {table_name: cols}
            locked_target_rows = {}
            checked_neighbor_keys: set[tuple[str, int]] = set()

            active_target_key_set = {(table_name, row_id) for row_id in active_target_ids}
            lock_targets: dict[tuple[str, int], str] = {
                (table_name, row_id): category for row_id in active_target_ids
            }
            for row_id in active_target_ids:
                pred_ref, succ_ref = target_refs[row_id]
                for ref in (pred_ref, succ_ref):
                    if ref is not None:
                        lock_targets.setdefault((ref[1], ref[2]), ref[0])
            ordered_targets = sorted(lock_targets.items(), key=lambda item: item[0])

            for (row_table, row_id), row_cat in ordered_targets:
                if (row_table, row_id) in active_target_key_set:
                    predicates = target_predicates.get(row_id) if target_predicates else None
                    if predicates:
                        if len(predicates) == 1:
                            pred_sql, pred_values = predicates[0]
                            select_sql = (
                                f"SELECT {', '.join(link_cols)} FROM {table_name} "
                                f"WHERE id = %s AND ({pred_sql}) FOR UPDATE"
                            )
                            select_params: tuple[Any, ...] | list[Any] = [row_id, *pred_values]
                        else:
                            or_sql = " OR ".join(f"({pred_sql})" for pred_sql, _ in predicates)
                            flat_values = [val for _, pred_values in predicates for val in pred_values]
                            select_sql = (
                                f"SELECT {', '.join(link_cols)} FROM {table_name} "
                                f"WHERE id = %s AND ({or_sql}) FOR UPDATE"
                            )
                            select_params = [row_id, *flat_values]
                    else:
                        select_sql = (
                            f"SELECT {', '.join(link_cols)} FROM {table_name} "
                            f"WHERE id = %s FOR UPDATE"
                        )
                        select_params = (row_id,)
                    cur.execute(select_sql, select_params)
                    locked_row = cur.fetchone()
                    if not locked_row:
                        if require_existing:
                            raise HTTPException(status_code=404, detail="Memory not found")
                        continue
                    locked_target_rows[row_id] = locked_row
                    continue

                if row_table not in table_exists_cache:
                    cur.execute("SELECT to_regclass(%s)", (row_table,))
                    n_reg = cur.fetchone()
                    table_exists_cache[row_table] = bool(n_reg and n_reg["to_regclass"])
                if not table_exists_cache[row_table]:
                    neighbor_exists[(row_cat, row_id)] = False
                    checked_neighbor_keys.add((row_table, row_id))
                    continue
                if row_table not in neighbor_cols_map:
                    neighbor_cols_map[row_table] = existing_columns(cur, row_table)
                back_cols = [
                    col
                    for col in (
                        "supersedes_category",
                        "supersedes_id",
                        "superseded_by_category",
                        "superseded_by_id",
                        "lifecycle_status",
                    )
                    if col in neighbor_cols_map[row_table]
                ]
                cur.execute(
                    f"SELECT {', '.join(['id', *back_cols])} FROM {row_table} WHERE id = %s FOR UPDATE",
                    (row_id,),
                )
                neighbor_row = cur.fetchone()
                checked_neighbor_keys.add((row_table, row_id))
                if neighbor_row is not None:
                    neighbor_exists[(row_cat, row_id)] = True
                    neighbor_rows[(row_cat, row_id)] = neighbor_row
                    neighbor_tables[(row_cat, row_id)] = row_table
                else:
                    neighbor_exists[(row_cat, row_id)] = False

            surviving_target_ids = [row_id for row_id in active_target_ids if row_id in locked_target_rows]
            active_target_ids = surviving_target_ids
            if not active_target_ids:
                return [], []

            locked_or_checked_keys = {
                (table_name, row_id) for row_id in active_target_ids
            } | checked_neighbor_keys

            required_keys: set[tuple[str, int]] = set()
            next_target_refs: dict[
                int,
                tuple[Optional[tuple[str, str, int]], Optional[tuple[str, str, int]]],
            ] = {}
            for row_id in active_target_ids:
                self_key = (category, row_id)
                locked_row = locked_target_rows[row_id]
                current_pred_ref = _parse_supersession_link_ref(
                    locked_row,
                    "supersedes_category",
                    "supersedes_id",
                    category,
                    self_key,
                )
                current_succ_ref = _parse_supersession_link_ref(
                    locked_row,
                    "superseded_by_category",
                    "superseded_by_id",
                    category,
                    self_key,
                )
                next_target_refs[row_id] = (current_pred_ref, current_succ_ref)
                for ref in (current_pred_ref, current_succ_ref):
                    if ref is not None:
                        required_keys.add((ref[1], ref[2]))

            target_refs = next_target_refs
            if required_keys.issubset(locked_or_checked_keys):
                locked_consistent = True
                break

        if not locked_consistent:
            raise RuntimeError(
                "Concurrent supersession link updates prevented delete lock acquisition"
            )

        surviving_target_keys = {(category, row_id) for row_id in active_target_ids}
        all_rows: dict[tuple[str, int], dict[str, Any]] = {
            (category, row_id): dict(locked_target_rows[row_id])
            for row_id in active_target_ids
        }
        for n_key, n_row in neighbor_rows.items():
            if n_key not in all_rows:
                all_rows[n_key] = dict(n_row)

        dirty_updates: dict[tuple[str, int], dict[str, Any]] = {}

        def _points_back(
            ref: tuple[str, str, int],
            category_key: str,
            id_key: str,
            expected_key: tuple[str, int],
        ) -> bool:
            ref_key = (ref[0], ref[2])
            ref_row = all_rows.get(ref_key)
            if ref_row is None:
                return False
            back = _parse_supersession_link_ref(ref_row, category_key, id_key, ref[0], ref_key)
            return back is not None and (back[0], back[2]) == expected_key

        def _record_row_updates(row_key: tuple[str, int], updates: dict[str, Any]) -> None:
            all_rows[row_key].update(updates)
            if row_key not in surviving_target_keys:
                dirty_updates.setdefault(row_key, {}).update(updates)

        for row_id in active_target_ids:
            self_key = (category, row_id)
            target_state = all_rows.get(self_key)
            if target_state is None:
                continue

            pred_ref = _parse_supersession_link_ref(
                target_state,
                "supersedes_category",
                "supersedes_id",
                category,
                self_key,
            )
            succ_ref = _parse_supersession_link_ref(
                target_state,
                "superseded_by_category",
                "superseded_by_id",
                category,
                self_key,
            )

            pred = pred_ref if pred_ref is not None and (pred_ref[0], pred_ref[2]) in all_rows else None
            succ = succ_ref if succ_ref is not None and (succ_ref[0], succ_ref[2]) in all_rows else None

            # Only rewrite a neighbour pointer that names the deleted record. A stray
            # one-sided link on the target must not erase the neighbour's real link.
            if pred is not None and _points_back(pred, "superseded_by_category", "superseded_by_id", self_key):
                pred_cat, pred_table, pred_id = pred
                pred_key = (pred_cat, pred_id)
                pred_cols = neighbor_cols_map.get(pred_table, set())
                new_forward = succ if (succ is not None and (succ[0], succ[2]) != pred_key) else None
                if (
                    new_forward is not None
                    and new_forward[0] != pred_cat
                    and "superseded_by_category" not in pred_cols
                ):
                    new_forward = None
                pred_updates: dict[str, Any] = {}
                if "superseded_by_id" in pred_cols:
                    pred_updates["superseded_by_id"] = str(new_forward[2]) if new_forward is not None else None
                if "superseded_by_category" in pred_cols:
                    pred_updates["superseded_by_category"] = new_forward[0] if new_forward is not None else None
                if (
                    new_forward is None
                    and pred_key not in surviving_target_keys
                    and "lifecycle_status" in pred_cols
                    and normalize_lifecycle_status_write_value(
                        all_rows[pred_key].get("lifecycle_status")
                    )
                    == "superseded"
                ):
                    pred_updates["lifecycle_status"] = "archived"
                if pred_updates:
                    _record_row_updates(pred_key, pred_updates)

            if succ is not None and _points_back(succ, "supersedes_category", "supersedes_id", self_key):
                succ_cat, succ_table, succ_id = succ
                succ_key = (succ_cat, succ_id)
                succ_cols = neighbor_cols_map.get(succ_table, set())
                new_backward = pred if (pred is not None and (pred[0], pred[2]) != succ_key) else None
                if (
                    new_backward is not None
                    and new_backward[0] != succ_cat
                    and "supersedes_category" not in succ_cols
                ):
                    new_backward = None
                succ_updates: dict[str, Any] = {}
                if "supersedes_id" in succ_cols:
                    succ_updates["supersedes_id"] = str(new_backward[2]) if new_backward is not None else None
                if "supersedes_category" in succ_cols:
                    succ_updates["supersedes_category"] = new_backward[0] if new_backward is not None else None
                if succ_updates:
                    _record_row_updates(succ_key, succ_updates)

            all_rows.pop(self_key, None)

        touched_categories.append(category)
        for (n_cat, n_id), updates in dirty_updates.items():
            n_table = neighbor_tables.get((n_cat, n_id)) or table_for(n_cat)
            set_clauses = [f"{col} = %s" for col in updates]
            set_vals = [*updates.values(), n_id]
            cur.execute(
                f"UPDATE {n_table} SET {', '.join(set_clauses)} WHERE id = %s",
                set_vals,
            )
            if n_cat not in touched_categories:
                touched_categories.append(n_cat)

    deleted_ids: list[int] = []
    for row_id in active_target_ids:
        cur.execute(f"DELETE FROM {table_name} WHERE id = %s", (row_id,))
        if cur.rowcount == 0:
            if require_existing:
                raise HTTPException(status_code=404, detail="Memory not found")
            continue
        deleted_ids.append(row_id)

    if deleted_ids and category not in touched_categories:
        touched_categories.insert(0, category)
    if not deleted_ids and not has_any_links:
        touched_categories = []

    return deleted_ids, touched_categories


@app.post("/delete")
def delete_item(data: MemoryDelete, token: str = Depends(verify_token)):
    try:
        table_name = table_for(data.category)
        memory_id = parse_memory_id(data.id)
        touched_categories: list[str] = [data.category]
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s)", (table_name,))
                regclass_row = cur.fetchone()
                if not regclass_row or not regclass_row["to_regclass"]:
                    raise HTTPException(status_code=404, detail="Memory not found")

                cols = existing_columns(cur, table_name)
                link_cols = _supersession_link_columns(cols)

                if link_cols:
                    cur.execute(
                        f"SELECT {', '.join(link_cols)} FROM {table_name} WHERE id = %s FOR UPDATE",
                        (memory_id,),
                    )
                    target_row = cur.fetchone()
                    if not target_row:
                        raise HTTPException(status_code=404, detail="Memory not found")
                    target_row_with_id = dict(target_row)
                    target_row_with_id["id"] = memory_id
                    _, touched_categories = _delete_rows_with_supersession_repair(
                        conn,
                        cur,
                        data.category,
                        table_name,
                        cols,
                        link_cols,
                        [target_row_with_id],
                        require_existing=True,
                    )
                else:
                    cur.execute(f"DELETE FROM {table_name} WHERE id = %s", (memory_id,))
                    if cur.rowcount == 0:
                        raise HTTPException(status_code=404, detail="Memory not found")
            conn.commit()
        invalidate_search_cache(touched_categories)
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

        message_key = _mail_message_key(data.message_id)
        folder = sanitize(data.folder)
        uid = sanitize(data.uid)
        uidvalidity = sanitize(data.uidvalidity)
        fallback_fields = [
            ("subject", sanitize(data.subject)),
            ("sender", sanitize(data.sender)),
            ("receiver", sanitize(data.receiver)),
            ("date", sanitize(data.date)),
        ]
        matched = [(field, value) for field, value in fallback_fields if value]

        if not message_key and not (folder and uid) and len(matched) < 2:
            raise HTTPException(status_code=422, detail="Need message_id or folder+uid or at least two fallback fields")

        table_name = table_for("emails")
        touched_categories: list[str] = []
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                existing_cols = _mail_columns(cur, table_name)
                if "account" not in existing_cols:
                    return {"success": True, "deleted_count": 0, "deleted_ids": []}

                exact_attempts: list[tuple[str, list[Any]]] = []
                if message_key and "message_id" in existing_cols:
                    exact_attempts.append((
                        "account = %s AND lower(btrim(coalesce(message_id, ''), ' <>')) = %s AND btrim(coalesce(message_id, ''), ' <>') <> ''",
                        [account, message_key],
                    ))

                if folder and uid and {"folder", "uid"}.issubset(existing_cols):
                    if uidvalidity and "uidvalidity" in existing_cols:
                        exact_attempts.append((
                            "account = %s AND folder = %s AND uid = %s AND uidvalidity = %s",
                            [account, folder, uid, uidvalidity],
                        ))
                    elif not uidvalidity:
                        # Legacy clients do not know the mailbox epoch.
                        exact_attempts.append((
                            "account = %s AND folder = %s AND uid = %s",
                            [account, folder, uid],
                        ))

                fallback_attempt: Optional[tuple[str, list[Any]]] = None
                # Never drop a supplied field to fit the schema: that would delete more than was asked.
                if len(matched) >= 2 and all(field in existing_cols for field, _ in matched):
                    fallback_clauses = ["account = %s", *[f"{field} = %s" for field, _ in matched]]
                    if "message_id" in existing_cols:
                        fallback_clauses.append("btrim(coalesce(message_id, ''), ' <>') = ''")
                    fallback_attempt = (
                        " AND ".join(fallback_clauses),
                        [account, *[value for _, value in matched]],
                    )

                if not exact_attempts and fallback_attempt is None:
                    return {"success": True, "deleted_count": 0, "deleted_ids": []}

                link_cols = _supersession_link_columns(existing_cols)
                deleted_ids: list[int] = []
                if link_cols:
                    select_cols = ", ".join(["id", *link_cols])
                    matched_rows_by_id: dict[int, dict[str, Any]] = {}
                    matched_order: list[int] = []
                    matched_predicates_by_id: dict[int, list[tuple[str, list[Any]]]] = {}

                    def _collect_matches(where_sql: str, values: list[Any]) -> None:
                        cur.execute(
                            f"SELECT {select_cols} FROM {table_name} WHERE {where_sql} FOR UPDATE",
                            values,
                        )
                        for row in cur.fetchall():
                            row_id = row["id"]
                            if row_id not in matched_rows_by_id:
                                matched_rows_by_id[row_id] = row
                                matched_order.append(row_id)
                            matched_predicates_by_id.setdefault(row_id, []).append(
                                (where_sql, list(values))
                            )

                    for where_sql, values in exact_attempts:
                        _collect_matches(where_sql, values)
                    if not matched_order and fallback_attempt is not None:
                        where_sql, values = fallback_attempt
                        _collect_matches(where_sql, values)

                    if matched_order:
                        deleted_ids, touched_categories = _delete_rows_with_supersession_repair(
                            conn,
                            cur,
                            "emails",
                            table_name,
                            existing_cols,
                            link_cols,
                            [matched_rows_by_id[row_id] for row_id in matched_order],
                            require_existing=False,
                            target_predicates=matched_predicates_by_id,
                        )
                else:
                    for where_sql, values in exact_attempts:
                        cur.execute(f"DELETE FROM {table_name} WHERE {where_sql} RETURNING id", values)
                        deleted_ids.extend(row["id"] for row in cur.fetchall())
                    if not deleted_ids and fallback_attempt is not None:
                        where_sql, values = fallback_attempt
                        cur.execute(f"DELETE FROM {table_name} WHERE {where_sql} RETURNING id", values)
                        deleted_ids.extend(row["id"] for row in cur.fetchall())
                    if deleted_ids:
                        touched_categories = ["emails"]
            conn.commit()
        if deleted_ids:
            invalidate_search_cache(touched_categories)
        return {"success": True, "deleted_count": len(deleted_ids), "deleted_ids": deleted_ids}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /delete-email: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))

def _mail_message_key(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).replace("\x00", "").strip()
    return text.strip("<> \t\r\n\f\v").lower()


def _mail_columns(cur, table_name: str) -> set[str]:
    cur.execute("SELECT to_regclass(%s) AS to_regclass", (table_name,))
    if not cur.fetchone()["to_regclass"]:
        return set()
    return existing_columns(cur, table_name)


_MAIL_MESSAGE_KEY_SQL = "lower(btrim(coalesce(t.message_id, ''), ' <>'))"


@app.post("/mail/lookup")
def mail_lookup(data: MailLookupRequest, token: str = Depends(verify_token)):
    keys = [_mail_message_key(message.message_id) for message in (data.messages or [])]
    ids: List[Optional[str]] = [None] * len(keys)
    unique_keys = list(dict.fromkeys(key for key in keys if key))
    if not unique_keys:
        return {"ids": ids}
    try:
        table_name = table_for("emails")
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                columns = _mail_columns(cur, table_name)
                if not {"account", "message_id"}.issubset(columns):
                    return {"ids": ids}
                active_clause = active_lifecycle_clause(columns, False)
                active_sql = f" AND {active_clause}" if active_clause else ""
                cur.execute("SET LOCAL statement_timeout = 2000")
                cur.execute(
                    f"SELECT t.id, t.message_id, {_MAIL_MESSAGE_KEY_SQL} AS msg_key "
                    f"FROM {table_name} t "
                    f"WHERE t.account = %s AND {_MAIL_MESSAGE_KEY_SQL} = ANY(%s) "
                    f"AND btrim(coalesce(t.message_id, ''), ' <>') <> ''{active_sql}",
                    (data.account, unique_keys),
                )
                rows = cur.fetchall() or []

        by_key: dict[str, set[str]] = {}
        for row in rows:
            if not hasattr(row, "get"):
                continue
            row_id = row.get("id")
            if row_id is None:
                continue
            key = row.get("msg_key") or _mail_message_key(row.get("message_id"))
            if key:
                by_key.setdefault(str(key).strip().lower(), set()).add(str(row_id))
        for index, key in enumerate(keys):
            matches = by_key.get(key) if key else None
            if matches and len(matches) == 1:
                ids[index] = next(iter(matches))
        return {"ids": ids}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in /mail/lookup: {e}")
        logger.error(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/mail/relocate")
def mail_relocate(data: MailRelocateRequest, token: str = Depends(verify_token)):
    memory_id = parse_memory_id(data.memory_id)
    table = table_for("emails")
    msg_key = _mail_message_key(data.message_id)
    destination = (data.folder, str(data.uid), data.uidvalidity)
    with get_db_connection() as conn, conn.cursor() as cur:
        columns = _mail_columns(cur, table)
        if not {"account", "message_id", "folder", "uid", "uidvalidity"}.issubset(columns):
            raise HTTPException(404, "Memory not found")
        active = active_lifecycle_clause(columns, False) or "TRUE"
        cur.execute(
            f"SELECT t.account, t.message_id, t.folder, t.uid, t.uidvalidity FROM {table} t "
            f"WHERE t.id = %s AND t.account = %s AND {active} FOR UPDATE",
            (memory_id, data.account),
        )
        row = cur.fetchone()
        if not row or not msg_key or _mail_message_key(row["message_id"]) != msg_key:
            raise HTTPException(404, "Memory not found")
        if data.previous:
            # A delayed retry may acknowledge its own update, never overwrite a later move.
            previous = (data.previous.folder, str(data.previous.uid), data.previous.uidvalidity)
            if (row["folder"], str(row["uid"]), row["uidvalidity"]) not in (previous, destination):
                raise HTTPException(409, "Mailbox location changed")
        cur.execute(
            f"SELECT 1 FROM {table} t WHERE t.account = %s AND t.id <> %s AND {active} "
            f"AND {_MAIL_MESSAGE_KEY_SQL} = %s AND btrim(coalesce(t.message_id, ''), ' <>') <> '' LIMIT 1",
            (data.account, memory_id, msg_key),
        )
        if cur.fetchall():
            raise HTTPException(409, "Conflicting email identity")
        cur.execute(
            f"SELECT 1 FROM {table} t WHERE t.account = %s AND t.id <> %s AND {active} "
            "AND t.folder = %s AND t.uid = %s AND t.uidvalidity = %s LIMIT 1",
            (data.account, memory_id, *destination),
        )
        if cur.fetchall():
            raise HTTPException(409, "Conflicting email identity")
        cur.execute(f"UPDATE {table} SET folder = %s, uid = %s, uidvalidity = %s WHERE id = %s",
                    [*destination, memory_id])
    invalidate_search_cache("emails")
    return {"status": "relocated", "memory_id": str(memory_id)}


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
