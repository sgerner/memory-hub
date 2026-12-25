import math
import os
import time
import psycopg2
from psycopg2.extras import RealDictCursor


DEFAULT_CATEGORIES = [
    item.strip()
    for item in os.getenv("MEMORY_CATEGORIES", "agent,emails,obsidian,documents,code").split(",")
    if item.strip()
]


def percentile(samples_ms: list[float], pct: float) -> float:
    if not samples_ms:
        return 0.0
    ordered = sorted(samples_ms)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


def fetch_tables_columns_batched(cur, table_names: list[str]) -> dict[str, set[str]]:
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
        (table_names,),
    )
    tables_columns: dict[str, set[str]] = {}
    for row in cur.fetchall():
        cols = tables_columns.setdefault(row["table_name"], set())
        if row.get("column_name"):
            cols.add(row["column_name"])
    return tables_columns


def build_union_query(
    category_tables: list[tuple[str, str]],
    tables_columns: dict[str, set[str]],
) -> tuple[str | None, list[str]]:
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
                    "(LOWER(embedding_status) IN ('pending', 'retry', 'processing') OR LOWER(embedding_status) IS NULL)"
                )
            embedding_expr = f"(SELECT COUNT(*) FROM {table_name} WHERE {' OR '.join(embedding_conditions)})"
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


def run_baseline_queue_status(cur, category_tables: list[tuple[str, str]], cached_cols: dict[str, set[str]]) -> int:
    query_count = 0
    for _, table_name in category_tables:
        cur.execute("SELECT to_regclass(%s)", (table_name,))
        query_count += 1
        if not cur.fetchone()["to_regclass"]:
            continue

        existing_cols = cached_cols.get(table_name)
        if existing_cols is None:
            cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name=%s", (table_name,))
            query_count += 1
            existing_cols = {row["column_name"] for row in cur.fetchall()}

        if "embedding" in existing_cols:
            embedding_conditions = ["embedding IS NULL"]
            if "embedding_status" in existing_cols:
                embedding_conditions.append(
                    "(LOWER(embedding_status) IN ('pending', 'retry', 'processing') OR embedding_status IS NULL)"
                )
            cur.execute(f"SELECT COUNT(*) AS count FROM {table_name} WHERE {' OR '.join(embedding_conditions)}")
            cur.fetchone()
            query_count += 1

        if "needs_enrichment" in existing_cols:
            cur.execute(
                f"SELECT COUNT(*) AS count FROM {table_name} WHERE LOWER(COALESCE(needs_enrichment, 'false')) IN ('true', '1', 'yes')"
            )
            cur.fetchone()
            query_count += 1
    return query_count


def run_benchmark():
    conn = psycopg2.connect(
        dbname=os.getenv("POSTGRES_DB", "agentmemory"),
        user=os.getenv("POSTGRES_USER", "admin"),
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.getenv("POSTGRES_HOST", "memory-db"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
    )
    conn.autocommit = True

    iterations = int(os.getenv("BENCHMARK_ITERATIONS", "20"))
    cur = conn.cursor(cursor_factory=RealDictCursor)
    cur.execute("SET enable_seqscan = off;")

    category_tables = [(cat, f"memory_{cat}") for cat in sorted(DEFAULT_CATEGORIES)]
    candidate_tables = [table_name for _, table_name in category_tables]
    tables_columns = fetch_tables_columns_batched(cur, candidate_tables)

    if tables_columns:
        first_table = sorted(tables_columns.keys())[0]
        print(f"Using table: {first_table}")

        current_query = f"""
            EXPLAIN ANALYZE SELECT COUNT(*) AS count FROM {first_table} WHERE embedding IS NULL OR COALESCE(LOWER(embedding_status), 'pending') IN ('pending', 'retry', 'processing')
        """
        try:
            cur.execute(current_query)
            print("--- Current Query Plan ---")
            for row in cur.fetchall():
                print(row["QUERY PLAN"])
        except Exception as e:
            print(f"Error: {e}")

        optimized_query = f"""
            EXPLAIN ANALYZE SELECT COUNT(*) AS count FROM {first_table} WHERE embedding IS NULL OR LOWER(embedding_status) IN ('pending', 'retry', 'processing') OR LOWER(embedding_status) IS NULL
        """
        try:
            cur.execute(optimized_query)
            print("--- Optimized Query Plan ---")
            for row in cur.fetchall():
                print(row["QUERY PLAN"])
        except Exception as e:
            print(f"Error: {e}")

        union_sql, union_params = build_union_query(category_tables, tables_columns)
        if union_sql:
            try:
                cur.execute(f"EXPLAIN ANALYZE {union_sql}", union_params)
                print("--- Combined UNION ALL Query Plan ---")
                for row in cur.fetchall():
                    print(row["QUERY PLAN"])
            except Exception as e:
                print(f"Error: {e}")

        cur.execute("SET enable_seqscan = on;")

        baseline_latencies: list[float] = []
        baseline_queries = 0
        for _ in range(iterations):
            t0 = time.perf_counter()
            baseline_queries = run_baseline_queue_status(cur, category_tables, tables_columns)
            baseline_latencies.append((time.perf_counter() - t0) * 1000.0)

        warm_latencies: list[float] = []
        warm_queries = 0
        for _ in range(iterations):
            t0 = time.perf_counter()
            if union_sql:
                cur.execute(union_sql, union_params)
                cur.fetchall()
                warm_queries = 1
            warm_latencies.append((time.perf_counter() - t0) * 1000.0)

        cold_latencies: list[float] = []
        cold_queries = 0
        for _ in range(iterations):
            t0 = time.perf_counter()
            fetched_cols = fetch_tables_columns_batched(cur, candidate_tables)
            q, p = build_union_query(category_tables, fetched_cols)
            cold_queries = 1
            if q:
                cur.execute(q, p)
                cur.fetchall()
                cold_queries += 1
            cold_latencies.append((time.perf_counter() - t0) * 1000.0)

        print("\n--- GET /queue-status Benchmark Summary ---")
        print(f"Iterations: {iterations} | Existing tables: {len(tables_columns)}/{len(category_tables)}")
        print(
            f"Baseline (sequential): queries={baseline_queries}, "
            f"p50={percentile(baseline_latencies, 50):.2f}ms, p95={percentile(baseline_latencies, 95):.2f}ms"
        )
        print(
            f"Post-fix (cold):       queries={cold_queries}, "
            f"p50={percentile(cold_latencies, 50):.2f}ms, p95={percentile(cold_latencies, 95):.2f}ms"
        )
        print(
            f"Post-fix (warm):       queries={warm_queries}, "
            f"p50={percentile(warm_latencies, 50):.2f}ms, p95={percentile(warm_latencies, 95):.2f}ms"
        )

    cur.close()
    conn.close()


if __name__ == "__main__":
    run_benchmark()
