#!/usr/bin/env python3
"""Explicit opt-in maintenance migration for stored generated `document_tsv` columns.

Adding a PostgreSQL STORED generated column (`document_tsv`) to an existing table
rewrites the entire table while holding an `ACCESS EXCLUSIVE` lock. Therefore,
`memorex-api` startup (`ensure_vector_indexes`) intentionally preserves the legacy
expression-index path on existing tables and never runs this `ALTER TABLE`
automatically.

Use this script during a scheduled maintenance window to migrate existing lexical
category tables one or more at a time:

    # 1. Inspect current state and planned DDL (dry-run default; mutates nothing)
    python3 memorex-api/migrate_document_tsv.py --categories agent

    # 2. Apply migration with a bounded lock_timeout (keeps legacy index by default
    #    so already-running memorex-api processes keep their index until restarted)
    python3 memorex-api/migrate_document_tsv.py --categories agent --lock-timeout 5s --apply

    # 3. Restart/refresh all memorex-api processes, verify search health on document_tsv,
    #    then explicitly drop the redundant legacy expression index online
    python3 memorex-api/migrate_document_tsv.py --categories agent --drop-legacy-only --apply

All steps are idempotent and resumable after interruption.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Dict, Iterable, List, Optional

import psycopg2
from psycopg2.extras import RealDictCursor

DEFAULT_LEXICAL_CATEGORIES = "agent,emails,obsidian,documents,code"
SAFE_CATEGORY = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
SAFE_LOCK_TIMEOUT = re.compile(r"^[1-9]\d*(ms|s|min)$")


def get_lexical_max_chars() -> int:
    return int(os.getenv("SEARCH_LEXICAL_MAX_CHARS", "50000"))


def get_allowed_lexical_categories() -> List[str]:
    allowed = {
        item.strip()
        for item in os.getenv("MEMORY_CATEGORIES", DEFAULT_LEXICAL_CATEGORIES).split(",")
        if item.strip()
    }
    raw_lexical = os.getenv("LEXICAL_INDEX_CATEGORIES")
    if raw_lexical is None or not raw_lexical.strip():
        lexical = allowed
    else:
        lexical = {
            item.strip()
            for item in raw_lexical.split(",")
            if item.strip()
        }
    return sorted(allowed & lexical)


def validate_categories(requested: Optional[Iterable[str]], allowed_lexical: Iterable[str]) -> List[str]:
    allowed_set = set(allowed_lexical)
    if not requested:
        return sorted(allowed_set)
    result: List[str] = []
    seen: set[str] = set()
    for raw in requested:
        category = raw.strip()
        if not category:
            continue
        if not SAFE_CATEGORY.match(category):
            raise ValueError(f"Invalid category name: {category!r}")
        if category not in allowed_set:
            raise ValueError(
                f"Category {category!r} is not in allowed lexical categories {sorted(allowed_set)}"
            )
        if category not in seen:
            seen.add(category)
            result.append(category)
    if not result:
        raise ValueError("No valid lexical categories specified")
    return result


def validate_lock_timeout(lock_timeout: str) -> str:
    cleaned = (lock_timeout or "").strip()
    if not SAFE_LOCK_TIMEOUT.match(cleaned):
        raise ValueError(
            f"Invalid --lock-timeout {lock_timeout!r}; expected positive duration like '5s', '500ms', or '2min'"
        )
    return cleaned


def table_for(category: str) -> str:
    if not SAFE_CATEGORY.match(category):
        raise ValueError(f"Invalid category name: {category!r}")
    return f"memory_{category}"


def tsv_index_name_for(table_name: str) -> str:
    return f"{table_name}_document_tsv_gin_idx"


def legacy_index_name_for(table_name: str) -> str:
    return f"{table_name}_document_50k_simple_tsv_idx"


def add_column_sql(table_name: str, max_chars: int) -> str:
    return (
        f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS document_tsv tsvector "
        f"GENERATED ALWAYS AS (to_tsvector('simple', left(coalesce(document, ''), {max_chars}))) STORED"
    )


def create_tsv_index_sql(table_name: str) -> str:
    return f"CREATE INDEX CONCURRENTLY {tsv_index_name_for(table_name)} ON {table_name} USING gin (document_tsv)"


def drop_index_sql(index_name: str) -> str:
    return f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"


def get_index_state(cur, index_name: str) -> str:
    cur.execute(
        """
        SELECT i.indisvalid AND i.indisready AS ready
        FROM pg_index i
        JOIN pg_class c ON c.oid = i.indexrelid
        WHERE c.relname = %s
        """,
        (index_name,),
    )
    row = cur.fetchone()
    if not row:
        return "missing"
    return "ready" if row["ready"] else "invalid"


def inspect_table_state(cur, table_name: str) -> Dict[str, Any]:
    cur.execute("SELECT to_regclass(%s) AS table_ref", (f"public.{table_name}",))
    row = cur.fetchone()
    if not row or not row["table_ref"]:
        return {
            "table_name": table_name,
            "table_exists": False,
            "has_document_tsv": False,
            "tsv_index": "missing",
            "legacy_index": "missing",
        }
    cur.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = %s",
        (table_name,),
    )
    columns = {col["column_name"] for col in cur.fetchall()}
    return {
        "table_name": table_name,
        "table_exists": True,
        "has_document_tsv": "document_tsv" in columns,
        "tsv_index": get_index_state(cur, tsv_index_name_for(table_name)),
        "legacy_index": get_index_state(cur, legacy_index_name_for(table_name)),
    }


def plan_table_steps(
    state: Dict[str, Any],
    *,
    max_chars: int,
    drop_legacy_only: bool = False,
) -> List[Dict[str, Any]]:
    table_name = state["table_name"]
    if not state["table_exists"]:
        return []

    tsv_index_name = tsv_index_name_for(table_name)
    legacy_index_name = legacy_index_name_for(table_name)
    steps: List[Dict[str, Any]] = []

    if drop_legacy_only:
        if (
            state["has_document_tsv"]
            and state["tsv_index"] == "ready"
            and state["legacy_index"] != "missing"
        ):
            steps.append(
                {
                    "action": "drop_legacy_index",
                    "online": True,
                    "sql": drop_index_sql(legacy_index_name),
                }
            )
        return steps

    if not state["has_document_tsv"]:
        steps.append(
            {
                "action": "add_document_tsv_column",
                "online": False,
                "warning": (
                    "Rewrites the entire table under an ACCESS EXCLUSIVE lock; "
                    "reads and writes to this table are blocked until complete."
                ),
                "sql": add_column_sql(table_name, max_chars),
            }
        )

    if state["tsv_index"] == "invalid":
        steps.append(
            {
                "action": "drop_invalid_tsv_index",
                "online": True,
                "sql": drop_index_sql(tsv_index_name),
            }
        )

    if state["tsv_index"] != "ready":
        steps.append(
            {
                "action": "create_tsv_index",
                "online": True,
                "sql": create_tsv_index_sql(table_name),
            }
        )

    # Intentionally keep the legacy expression index during migration so already-running
    # memorex-api processes (which may cache the old schema/index mode) do not issue
    # unindexed expression queries before they restart/refresh. Dropping it requires a
    # separate explicit --drop-legacy-only --apply run after API restart/refresh.
    return steps


def migrate_table(
    conn,
    table_name: str,
    *,
    apply: bool = False,
    lock_timeout: str = "5s",
    max_chars: Optional[int] = None,
    drop_legacy_only: bool = False,
) -> Dict[str, Any]:
    validated_timeout = validate_lock_timeout(lock_timeout)
    lexical_max_chars = get_lexical_max_chars() if max_chars is None else int(max_chars)
    conn.autocommit = True

    with conn.cursor() as cur:
        initial_state = inspect_table_state(cur, table_name)
        planned_steps = plan_table_steps(
            initial_state,
            max_chars=lexical_max_chars,
            drop_legacy_only=drop_legacy_only,
        )

        result: Dict[str, Any] = {
            "table_name": table_name,
            "initial_state": initial_state,
            "planned_steps": planned_steps,
            "executed_steps": [],
            "warnings": [],
            "ok": True,
        }

        if not initial_state["table_exists"]:
            result["status"] = "skipped_missing_table"
            return result

        if drop_legacy_only and not planned_steps:
            if initial_state["legacy_index"] != "missing" and (
                not initial_state["has_document_tsv"] or initial_state["tsv_index"] != "ready"
            ):
                result["status"] = "skipped_tsv_index_not_ready"
                result["warnings"].append(
                    f"Refusing to drop legacy index {legacy_index_name_for(table_name)} "
                    f"because {tsv_index_name_for(table_name)} is {initial_state['tsv_index']} "
                    f"and has_document_tsv={initial_state['has_document_tsv']}."
                )
            else:
                result["status"] = "already_clean"
            return result

        if not planned_steps:
            result["status"] = "already_migrated"
            if initial_state["legacy_index"] != "missing":
                result["next_step"] = (
                    "Restart/refresh all memorex-api processes so schema caches pick up document_tsv, "
                    "then run with --drop-legacy-only --apply to remove the legacy expression index."
                )
            return result

        if not apply:
            result["status"] = "planned"
            return result

        try:
            for step in planned_steps:
                action = step["action"]
                sql = step["sql"]
                if action == "add_document_tsv_column":
                    cur.execute("BEGIN")
                    try:
                        cur.execute("SET LOCAL lock_timeout = %s", (validated_timeout,))
                        # The rewrite rebuilds every index. A parallel HNSW build needs shared
                        # memory the size of maintenance_work_mem, which exceeds the 64 MB
                        # /dev/shm Docker gives containers by default.
                        cur.execute("SET LOCAL max_parallel_maintenance_workers = 0")
                        cur.execute(sql)
                        cur.execute("COMMIT")
                    except Exception:
                        try:
                            cur.execute("ROLLBACK")
                        except Exception:
                            pass
                        raise
                    result["executed_steps"].append(action)
                elif action == "drop_invalid_tsv_index":
                    cur.execute(sql)
                    result["executed_steps"].append(action)
                elif action == "create_tsv_index":
                    cur.execute(sql)
                    result["executed_steps"].append(action)
                    verified_state = get_index_state(cur, tsv_index_name_for(table_name))
                    if verified_state != "ready":
                        raise RuntimeError(
                            f"Index {tsv_index_name_for(table_name)} is {verified_state!r} after creation; "
                            f"legacy index {legacy_index_name_for(table_name)} was left untouched."
                        )
                    # Without statistics on the new column the planner misjudges match counts.
                    cur.execute(f"ANALYZE {table_name}")
                elif action == "drop_legacy_index":
                    verified_state = get_index_state(cur, tsv_index_name_for(table_name))
                    if verified_state != "ready":
                        raise RuntimeError(
                            f"Index {tsv_index_name_for(table_name)} is {verified_state!r}; "
                            f"refusing to drop legacy index {legacy_index_name_for(table_name)}."
                        )
                    cur.execute(sql)
                    result["executed_steps"].append(action)
        except Exception as exc:
            result["ok"] = False
            result["status"] = "failed"
            result["error"] = f"{type(exc).__name__}: {exc}"
            try:
                result["final_state"] = inspect_table_state(cur, table_name)
            except Exception:
                pass
            return result

        result["final_state"] = inspect_table_state(cur, table_name)
        result["status"] = "migrated"
        if not drop_legacy_only and result["final_state"]["legacy_index"] != "missing":
            result["next_step"] = (
                "Restart/refresh all memorex-api processes so schema caches pick up document_tsv, "
                "then run with --drop-legacy-only --apply to remove the legacy expression index."
            )
        return result


def get_db_connection():
    return psycopg2.connect(
        dbname=os.getenv("POSTGRES_DB", "agentmemory"),
        user=os.getenv("POSTGRES_USER", "admin"),
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.getenv("POSTGRES_HOST", "memory-db"),
        port=os.getenv("POSTGRES_PORT", "5432"),
        cursor_factory=RealDictCursor,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Explicit opt-in maintenance migration for adding stored generated document_tsv "
            "columns and column GIN indexes to existing lexical tables."
        )
    )
    parser.add_argument(
        "--categories",
        default=None,
        help="Comma-separated list of lexical categories to migrate (default: all allowed lexical categories).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute the planned migration DDL. Without --apply, prints a dry-run plan only.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Force dry-run mode (overrides --apply).",
    )
    parser.add_argument(
        "--lock-timeout",
        default="5s",
        help="PostgreSQL lock_timeout for the ALTER TABLE rewrite step (default: 5s).",
    )
    parser.add_argument(
        "--drop-legacy-only",
        action="store_true",
        help=(
            "Explicitly drop legacy expression GIN indexes on tables where document_tsv_gin_idx "
            "is already ready. Run this only after all memorex-api processes have restarted/refreshed."
        ),
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        lock_timeout = validate_lock_timeout(args.lock_timeout)
        allowed_lexical = get_allowed_lexical_categories()
        requested = args.categories.split(",") if args.categories is not None else None
        categories = validate_categories(requested, allowed_lexical)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        return 2

    apply = bool(args.apply and not args.dry_run)
    max_chars = get_lexical_max_chars()

    conn = get_db_connection()
    try:
        table_results = []
        all_ok = True
        for category in categories:
            table_name = table_for(category)
            res = migrate_table(
                conn,
                table_name,
                apply=apply,
                lock_timeout=lock_timeout,
                max_chars=max_chars,
                drop_legacy_only=args.drop_legacy_only,
            )
            res["category"] = category
            table_results.append(res)
            if not res["ok"]:
                all_ok = False
    finally:
        conn.close()

    summary = {
        "mode": "apply" if apply else "dry_run",
        "ok": all_ok,
        "lock_timeout": lock_timeout,
        "drop_legacy_only": bool(args.drop_legacy_only),
        "search_lexical_max_chars": max_chars,
        "tables": table_results,
    }
    print(json.dumps(summary, indent=2))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
