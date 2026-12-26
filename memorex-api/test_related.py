import importlib.util
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import psycopg2
from psycopg2.extras import RealDictCursor

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("api_related_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)

CATEGORIES = ("relt_a", "relt_b")
COLUMNS = ("related_to", "lifecycle_status", "superseded_by_id", "retention", "created_at")


def _connect():
    try:
        return psycopg2.connect(
            dbname=os.getenv("TEST_POSTGRES_DB", os.getenv("POSTGRES_DB", "agentmemory")),
            user=os.getenv("TEST_POSTGRES_USER", os.getenv("POSTGRES_USER", "postgres")),
            password=os.getenv("TEST_POSTGRES_PASSWORD", os.getenv("POSTGRES_PASSWORD", "test")),
            host=os.getenv("TEST_POSTGRES_HOST", "127.0.0.1"),
            port=int(os.getenv("TEST_POSTGRES_PORT", "5432")),
            connect_timeout=2,
            cursor_factory=RealDictCursor,
        )
    except Exception:
        return None


class RelatedPostgresTests(unittest.TestCase):
    def setUp(self):
        self.conn = _connect()
        if self.conn is None:
            self.skipTest("requires a live Postgres")

        @contextmanager
        def connection():
            try:
                yield self.conn
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

        for patcher in (
            patch.object(api, "get_db_connection", connection),
            patch.object(api, "ALLOWED_CATEGORIES", set(CATEGORIES)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._drop)
        self._drop()
        with connection() as conn, conn.cursor() as cur:
            for category in CATEGORIES:
                columns = ", ".join(f"{column} text" for column in COLUMNS)
                cur.execute(f"CREATE TABLE memory_{category} (id int PRIMARY KEY, document text, {columns})")

    def _drop(self):
        self.conn.rollback()
        with self.conn.cursor() as cur:
            for category in CATEGORIES:
                cur.execute(f"DROP TABLE IF EXISTS memory_{category}")
                api.schema_cache.pop(f"memory_{category}", None)
        self.conn.commit()

    def add(self, category, memory_id, **values):
        values = {"id": memory_id, "document": f"doc {memory_id}", **values}
        with self.conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO memory_{category} ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))})",
                tuple(values.values()),
            )
        self.conn.commit()

    def related(self, **overrides):
        arguments = {"categories": None, "limit": 20, "document_limit": 240, "include_inactive": False, **overrides}
        return api.get_memory_related_endpoint("relt_a", "5", token="test", **arguments)

    @staticmethod
    def refs(items):
        return [(item["category"], int(item["id"])) for item in items]

    def test_odd_spellings_are_found_and_false_candidates_do_not_hide_them(self):
        self.add("relt_a", 5)
        same = ["5", '["relt_a/5"]', "[5]", "[5.0]", '["05"]', " RELT_A / 5 "]
        for memory_id, value in enumerate(same, start=10):
            self.add("relt_a", memory_id, related_to=value)
        self.add("relt_b", 10, related_to='["relt_a/5"]')
        # Newer rows that contain the digit but do not link here.
        decoys = ["15", '["relt_a/50"]', "see 5 later", "relt_b/5", "x/relt_a/5"]
        for memory_id, value in enumerate(decoys * 8, start=100):
            self.add("relt_a", memory_id, related_to=value)
        self.add("relt_b", 100, related_to='["5"]')
        expected = [("relt_a", i) for i in (15, 14, 13, 12, 11, 10)] + [("relt_b", 10)]

        for limit, truncated in ((20, False), (7, False), (6, True), (2, True)):
            with self.subTest(limit=limit):
                result = self.related(limit=limit)
                self.assertEqual(self.refs(result["referenced_by"]), expected[:limit])
                self.assertEqual(result["truncated"], truncated)

    def test_inactive_links_carry_no_preview_and_are_not_missing(self):
        self.add("relt_a", 5, related_to='["6", "06", "relt_b/7", "8", "9", "404", "not-an-id"]')
        self.add("relt_a", 6)
        self.add("relt_b", 7, lifecycle_status="forgotten")
        self.add("relt_a", 8, superseded_by_id="6")
        self.add("relt_a", 9, retention="ephemeral", created_at="1")
        self.add("relt_b", 20, related_to="relt_a/5", lifecycle_status="archived")

        result = self.related()

        first, *rest = result["related_to"]
        self.assertEqual((first["id"], first["document"]), ("6", "doc 6"))
        self.assertEqual(
            rest,
            [
                {"category": "relt_b", "id": "7", "inactive": True},
                {"category": "relt_a", "id": "8", "inactive": True},
                {"category": "relt_a", "id": "9", "inactive": True},
                {"category": "relt_a", "id": "404", "missing": True},
                {"category": "relt_a", "id": "not-an-id", "missing": True},
            ],
        )
        self.assertEqual(result["referenced_by"], [])
        everything = self.related(include_inactive=True)
        self.assertEqual(everything["related_to"][1]["document"], "doc 7")
        self.assertEqual(self.refs(everything["referenced_by"]), [("relt_b", 20)])

    def test_category_list_only_narrows(self):
        self.add("relt_a", 5, related_to="relt_b/7")
        self.add("relt_b", 7, related_to="relt_a/5")
        for categories, found in ((None, 1), ("relt_a,relt_b,not_enabled", 1), ("relt_a", 0)):
            with self.subTest(categories=categories):
                result = self.related(categories=categories)
                self.assertEqual(len(result["related_to"]), found)
                self.assertEqual(len(result["referenced_by"]), found)

    def test_statement_timeout_returns_503_and_leaves_the_connection_usable(self):
        self.add("relt_a", 5)
        self.related()  # cache column lists before locking
        self.related(categories="relt_a,relt_b")
        blocker = _connect()
        self.addCleanup(blocker.close)
        with blocker.cursor() as cur:
            cur.execute("LOCK TABLE memory_relt_b IN ACCESS EXCLUSIVE MODE")
        with patch.object(api, "RELATED_STATEMENT_TIMEOUT", "100ms"):
            with self.assertRaises(api.HTTPException) as raised:
                self.related()
        self.assertEqual(raised.exception.status_code, 503)
        blocker.rollback()
        self.assertEqual(self.related()["related_to"], [])


class RelatedPostgresGinIndexTests(RelatedPostgresTests):
    def setUp(self):
        super().setUp()
        ddl_conn = _connect()
        if ddl_conn is None:
            self.skipTest("requires a live Postgres")
        ddl_conn.autocommit = True
        try:
            with ddl_conn.cursor() as cur:
                api._ensure_related_refs_function(cur)
                for category in CATEGORIES:
                    api._ensure_related_refs_index(cur, category, f"memory_{category}")
        finally:
            ddl_conn.close()

    def test_sql_extract_related_refs_matches_python_parser(self):
        cases = [
            # From test_odd_spellings_are_found_and_false_candidates_do_not_hide_them
            "5",
            '["relt_a/5"]',
            "[5]",
            "[5.0]",
            '["05"]',
            " RELT_A / 5 ",
            "15",
            '["relt_a/50"]',
            "see 5 later",
            "relt_b/5",
            "x/relt_a/5",
            # Additional parity edge cases
            None,
            "",
            "   ",
            "[]",
            '["6", "06", "relt_b/7", "8", "9", "404", "not-an-id"]',
            "[5, 5.0, 5.5, true, false, null, {\"a\": 1}, [5], -0.0, -5, 0, \"000\"]",
            '["0000000000000000000000000005", "2147483647", "2147483648", "02147483648", "999999999999999999999999999999"]',
            "[\n  \" RELT_B / 007 \",\n  \"relt_a/ABC_123-def\",\n  \"relt_b/7\"\n]",
            "[malformed json",
            "[relt_a/5]",
            "1.0",
            "/5",
            "relt_a/",
            "relt_a/bad id",
            "relt_a/5\n",
            "a/b/5",
            " [ 5 , \"relt_b/07\" ] ",
            f"relt_a/{'a' * 128}",
            f"relt_a/{'a' * 129}",
        ]
        with self.conn.cursor() as cur:
            for default_cat in CATEGORIES:
                for raw in cases:
                    with self.subTest(default_cat=default_cat, raw=raw):
                        py_refs = [
                            f"{cat}/{ref_id}"
                            for cat, ref_id in api._parse_related_to_refs(default_cat, raw)
                        ]
                        cur.execute(
                            "SELECT memorex_extract_related_refs(%s, %s) AS refs",
                            (default_cat, raw),
                        )
                        sql_refs = cur.fetchone()["refs"]
                        self.assertEqual(sql_refs, py_refs)

    def test_explain_uses_gin_bitmap_index_scan_with_limit_and_no_regex(self):
        self.add("relt_a", 5)
        with self.conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO memory_relt_a (id, document, related_to)
                SELECT g, 'doc ' || g,
                       CASE WHEN g IN (101, 202, 303) THEN '["relt_a/5"]'
                            ELSE '["relt_a/' || (100000 + g) || '"]'
                       END
                FROM generate_series(10, 2509) AS g
                """
            )
            cur.execute("ANALYZE memory_relt_a")
        self.conn.commit()

        # Verify the endpoint itself executes the GIN containment query with LIMIT and no regex.
        captured_sql = []

        class RecordingCursor:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, query, params=None):
                captured_sql.append((query, params))
                return self._inner.execute(query, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

        class RecordingConnection:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self, *args, **kwargs):
                return RecordingCursor(self._inner.cursor(*args, **kwargs))

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def recording_connection():
            try:
                yield RecordingConnection(self.conn)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

        with patch.object(api, "get_db_connection", recording_connection):
            result = self.related(categories="relt_a", limit=5)

        self.assertEqual(self.refs(result["referenced_by"]), [("relt_a", 303), ("relt_a", 202), ("relt_a", 101)])
        backlink_queries = [
            (sql, params)
            for sql, params in captured_sql
            if "memorex_extract_related_refs" in sql
        ]
        self.assertEqual(len(backlink_queries), 1)
        query_sql, query_params = backlink_queries[0]
        self.assertIn("LIMIT %s", query_sql)
        self.assertNotIn("related_to ~", query_sql)
        self.assertNotIn("ILIKE", query_sql)

        with self.conn.cursor() as cur:
            cur.execute(f"EXPLAIN (FORMAT TEXT) {query_sql}", query_params)
            plan_text = "\n".join(row["QUERY PLAN"] for row in cur.fetchall())
        self.assertIn("Bitmap Index Scan on memory_relt_a_related_to_refs_gin_idx", plan_text)
        self.assertIn("Limit", plan_text)
        self.assertNotIn("related_to ~", plan_text)

    def test_readiness_is_cached_and_rechecked_after_schema_cache_invalidation(self):
        self.add("relt_a", 5)
        self.related(categories="relt_a")
        with api.schema_cache_lock:
            self.assertTrue(api.related_refs_index_cache.get("memory_relt_a"))

        # Second call should not re-query pg_index.
        pg_index_calls = []

        class CountingCursor:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, query, params=None):
                if "FROM pg_index" in query:
                    pg_index_calls.append(query)
                return self._inner.execute(query, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, tb):
                return self._inner.__exit__(exc_type, exc, tb)

        class CountingConnection:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self, *args, **kwargs):
                return CountingCursor(self._inner.cursor(*args, **kwargs))

            def __getattr__(self, name):
                return getattr(self._inner, name)

        @contextmanager
        def counting_connection():
            try:
                yield CountingConnection(self.conn)
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

        with patch.object(api, "get_db_connection", counting_connection):
            self.related(categories="relt_a")
        self.assertEqual(pg_index_calls, [])

        # Evicting schema_cache forces a fresh pg_index check.
        api._invalidate_schema_cache("memory_relt_a")
        with patch.object(api, "get_db_connection", counting_connection):
            self.related(categories="relt_a")
        self.assertEqual(len(pg_index_calls), 1)


class RelatedIndexBootstrapTests(unittest.TestCase):
    def test_ensure_vector_indexes_creates_function_and_gin_index_for_related_to_tables(self):
        schema_map = {
            "memory_agent": {"id", "document", "related_to"},
            "memory_code": {"id", "document"},
        }
        executed = []

        class BootstrapCursor:
            def __init__(self):
                self._one = None
                self._all = []

            def execute(self, query, params=None):
                executed.append((query, params))
                normalized = " ".join(query.split())
                if "SELECT to_regclass(%s)" in normalized and params:
                    rel = params[0].split(".", 1)[-1]
                    self._one = {"to_regclass": rel if rel in schema_map else None}
                elif "FROM information_schema.columns" in normalized and params:
                    cols = sorted(schema_map.get(params[0], set()))
                    self._all = [{"column_name": col} for col in cols]
                elif "FROM pg_index" in normalized:
                    self._one = None

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._all)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        from unittest.mock import MagicMock

        api.schema_cache.clear()
        conn = MagicMock()
        conn.cursor.return_value = BootstrapCursor()
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "ALLOWED_CATEGORIES", {"agent", "code"}
        ):
            db.return_value.__enter__.return_value = conn
            api.ensure_vector_indexes()
        api.schema_cache.clear()

        sqls = [sql for sql, _ in executed]
        self.assertTrue(any("CREATE OR REPLACE FUNCTION memorex_extract_related_refs" in sql for sql in sqls))
        expected_gin_sql = (
            "CREATE INDEX CONCURRENTLY memory_agent_related_to_refs_gin_idx ON memory_agent "
            "USING gin (memorex_extract_related_refs('agent', related_to)) "
            "WHERE related_to IS NOT NULL"
        )
        self.assertIn(expected_gin_sql, sqls)
        self.assertFalse(any("memory_code_related_to_refs_gin_idx" in sql for sql in sqls))


if __name__ == "__main__":
    unittest.main()
