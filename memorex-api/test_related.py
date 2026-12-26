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


if __name__ == "__main__":
    unittest.main()
