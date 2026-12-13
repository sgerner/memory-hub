import importlib.util
import os
import re
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("memorex_api_leases_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class SyntheticMemoryDB:
    """Thread-safe in-memory PostgreSQL table simulator for enrichment lease tests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.tables: dict[str, dict] = {}
        self.indexes: set[str] = set()
        self.executed_sql: list[tuple[str, tuple]] = []

    def create_table(self, category: str, extra_columns: set[str] | None = None):
        table_name = f"memory_{category}"
        cols = {
            "id",
            "document",
            "embedding",
            "created_at",
            "updated_at",
            "embedding_source_text",
            "embedding_status",
            "embedding_queued_at",
            "embedding_started_at",
            "embedding_finished_at",
            "embedding_available_at",
            "embedding_attempts",
            "embedding_error",
            *api.ENRICHMENT_CONTROL_COLUMNS.keys(),
            "needs_enrichment",
        }
        if extra_columns:
            cols.update(extra_columns)
        self.tables[table_name] = {"columns": cols, "rows": [], "next_id": 1}

    def insert_row(self, category: str, document: str, **fields) -> int:
        table_name = f"memory_{category}"
        table = self.tables[table_name]
        row_id = fields.pop("id", None)
        if row_id is None:
            row_id = table["next_id"]
            table["next_id"] += 1
        else:
            table["next_id"] = max(table["next_id"], int(row_id) + 1)
        row = {col: None for col in table["columns"]}
        row["id"] = int(row_id)
        row["document"] = document
        row["enrichment_attempts"] = 0
        for key, value in fields.items():
            table["columns"].add(key)
            row[key] = value
        table["rows"].append(row)
        return int(row_id)

    def get_row(self, category: str, row_id: int) -> dict:
        table = self.tables[f"memory_{category}"]
        for row in table["rows"]:
            if int(row["id"]) == int(row_id):
                return row
        raise KeyError(row_id)

    def _public_metadata(self, row: dict) -> dict:
        excluded = {"id", "document", "embedding", *api.INTERNAL_METADATA_KEYS}
        return {k: v for k, v in row.items() if k not in excluded and v is not None}

    @contextmanager
    def connection(self):
        conn = _SyntheticConnection(self)
        yield conn


class _SyntheticConnection:
    def __init__(self, db: SyntheticMemoryDB):
        self.db = db
        self.autocommit = False

    @contextmanager
    def cursor(self):
        yield _SyntheticCursor(self.db)

    def commit(self):
        pass

    def rollback(self):
        pass


class _SyntheticCursor:
    def __init__(self, db: SyntheticMemoryDB):
        self.db = db
        self._result = []

    def execute(self, sql: str, params=None):
        normalized = " ".join(sql.split())
        params_tuple = tuple(params) if params is not None else ()
        self.db.executed_sql.append((normalized, params_tuple))
        self._result = []

        if normalized.startswith("CREATE EXTENSION"):
            return

        if normalized.startswith("SELECT to_regclass(%s)"):
            target = params_tuple[0]
            bare = target.removeprefix("public.")
            exists = bare in self.db.tables or bare in self.db.indexes
            self._result = [{"to_regclass": bare if exists else None}]
            return

        if normalized.startswith("SELECT column_name FROM information_schema.columns"):
            table_name = params_tuple[0]
            if "column_name='needs_enrichment'" in normalized:
                cols = self.db.tables.get(table_name, {}).get("columns", set())
                self._result = [{"column_name": "needs_enrichment"}] if "needs_enrichment" in cols else []
            else:
                cols = self.db.tables.get(table_name, {}).get("columns", set())
                self._result = [{"column_name": c} for c in sorted(cols)]
            return

        if normalized.startswith("ALTER TABLE "):
            match = re.match(r"ALTER TABLE (\S+) ADD COLUMN (?:IF NOT EXISTS )?(\S+)", normalized)
            if match:
                table_name, col_name = match.group(1), match.group(2)
                self.db.tables[table_name]["columns"].add(col_name)
                for row in self.db.tables[table_name]["rows"]:
                    row.setdefault(col_name, 0 if col_name.endswith("_attempts") else None)
            return

        if normalized.startswith("CREATE INDEX CONCURRENTLY "):
            match = re.match(r"CREATE INDEX CONCURRENTLY (\S+) ON (\S+)", normalized)
            if match:
                self.db.indexes.add(match.group(1))
            return

        if normalized.startswith("SELECT pg_prewarm"):
            return

        if "FROM pg_index i" in normalized:
            self._result = [{"ready": True}]
            return

        if normalized.startswith("WITH claimed AS ("):
            match = re.search(r"FROM (\S+) WHERE", normalized)
            table_name = match.group(1)
            stale_cutoff, now_ts, limit, worker_name, started_at = params_tuple
            with self.db.lock:
                table = self.db.tables[table_name]
                candidates = []
                for row in sorted(table["rows"], key=lambda r: int(r["id"]), reverse=True):
                    needs = str(row.get("needs_enrichment") or "false").lower()
                    if needs not in {"true", "1", "yes"}:
                        continue
                    status = str(row.get("enrichment_status") or "pending").lower()
                    started = float(row.get("enrichment_started_at") or 0)
                    available = float(row.get("enrichment_available_at") or 0)
                    if available > float(now_ts):
                        continue
                    if status in {"pending", "retry"} or (status == "processing" and started < float(stale_cutoff)):
                        candidates.append(row)
                        if len(candidates) >= int(limit):
                            break
                returned = []
                for row in candidates:
                    row["enrichment_status"] = "processing"
                    row["enrichment_claimed_by"] = worker_name
                    row["enrichment_started_at"] = started_at
                    row["enrichment_error"] = None
                    returned.append(
                        {
                            "id": row["id"],
                            "document": row["document"],
                            "metadata": self.db._public_metadata(row),
                            "enrichment_attempts": int(row.get("enrichment_attempts") or 0),
                        }
                    )
                self._result = returned
            return

        if normalized.startswith("UPDATE ") and "SET enrichment_status = 'retry'" in normalized:
            table_name = re.match(r"UPDATE (\S+) SET", normalized).group(1)
            error_text, now_ts, max_backoff, base_backoff = params_tuple[:4]
            rest = list(params_tuple[4:])
            worker_filter = None
            if "enrichment_claimed_by = %s" in normalized:
                worker_filter = rest.pop()
            target_ids = {str(item) for item in rest}
            with self.db.lock:
                returned = []
                for row in self.db.tables[table_name]["rows"]:
                    if str(row["id"]) not in target_ids:
                        continue
                    if worker_filter is not None and row.get("enrichment_claimed_by") not in (worker_filter, None):
                        continue
                    prev_attempts = int(row.get("enrichment_attempts") or 0)
                    delay = min(max_backoff, base_backoff * (2 ** min(prev_attempts, 20)))
                    row["enrichment_status"] = "retry"
                    row["enrichment_claimed_by"] = None
                    row["enrichment_started_at"] = None
                    row["enrichment_attempts"] = prev_attempts + 1
                    row["enrichment_error"] = error_text
                    row["enrichment_available_at"] = str(float(now_ts) + delay)
                    returned.append({"id": row["id"]})
                self._result = returned
            return

        if normalized.startswith("UPDATE ") and "SET enrichment_status = CASE" in normalized:
            table_name = re.match(r"UPDATE (\S+) SET", normalized).group(1)
            rest = list(params_tuple)
            worker_filter = None
            if "enrichment_claimed_by = %s" in normalized:
                worker_filter = rest.pop()
            target_ids = {str(item) for item in rest}
            with self.db.lock:
                returned = []
                for row in self.db.tables[table_name]["rows"]:
                    if str(row["id"]) not in target_ids:
                        continue
                    if str(row.get("enrichment_status") or "").lower() != "processing":
                        continue
                    if worker_filter is not None and row.get("enrichment_claimed_by") not in (worker_filter, None):
                        continue
                    attempts = int(row.get("enrichment_attempts") or 0)
                    row["enrichment_status"] = "retry" if attempts > 0 else "pending"
                    row["enrichment_claimed_by"] = None
                    row["enrichment_started_at"] = None
                    row["enrichment_available_at"] = None
                    returned.append({"id": row["id"]})
                self._result = returned
            return

        if normalized.startswith("UPDATE ") and "WHERE id = %s" in normalized:
            match = re.match(r"UPDATE (\S+) SET (.+) WHERE id = %s", normalized)
            table_name, set_part = match.group(1), match.group(2)
            assignments = [part.strip().split(" = ")[0] for part in set_part.split(",")]
            row_id = params_tuple[-1]
            values = params_tuple[:-1]
            with self.db.lock:
                for row in self.db.tables[table_name]["rows"]:
                    if str(row["id"]) == str(row_id):
                        for col, val in zip(assignments, values):
                            self.db.tables[table_name]["columns"].add(col)
                            row[col] = val
            return

        if normalized.startswith("SELECT id, document,") and "ORDER BY id DESC LIMIT %s OFFSET %s" in normalized:
            match = re.search(r"FROM (\S+) t", normalized)
            table_name = match.group(1)
            has_needs_filter = "WHERE LOWER(needs_enrichment) = LOWER(%s)" in normalized
            if has_needs_filter:
                needs_val, limit, offset = params_tuple
            else:
                needs_val = None
                limit, offset = params_tuple
            with self.db.lock:
                rows = sorted(self.db.tables[table_name]["rows"], key=lambda r: int(r["id"]), reverse=True)
                if needs_val is not None:
                    rows = [r for r in rows if str(r.get("needs_enrichment") or "").lower() == str(needs_val).lower()]
                sliced = rows[int(offset) : int(offset) + int(limit)]
                self._result = [
                    {
                        "id": r["id"],
                        "document": r["document"],
                        "metadata": self.db._public_metadata(r),
                    }
                    for r in sliced
                ]
            return

    def fetchone(self):
        return self._result[0] if self._result else None

    def fetchall(self):
        return list(self._result)


class EnrichmentLeaseApiTests(unittest.TestCase):
    def setUp(self):
        api.schema_cache.clear()
        self.db = SyntheticMemoryDB()
        self.db.create_table("emails", extra_columns={"subject", "sender"})

    def test_internal_enrichment_columns_omitted_from_metadata_projection_and_get_memories(self):
        projection = api.metadata_projection("t")
        for col in api.ENRICHMENT_CONTROL_COLUMNS:
            self.assertIn(f"'{col}'", projection)
            self.assertIsNone(api.safe_metadata_key(col))

        self.db.insert_row(
            "emails",
            "hello world",
            needs_enrichment="True",
            subject="Hello",
            sender="alice@example.test",
            enrichment_status="processing",
            enrichment_claimed_by="worker-a",
            enrichment_started_at="1700000000",
            enrichment_available_at="1700000060",
            enrichment_attempts=2,
            enrichment_error="transient",
        )

        with patch.object(api, "get_db_connection", side_effect=self.db.connection):
            resp = api.get_memories_endpoint("emails", limit=10, offset=0, needs_enrichment="true", token="test")

        self.assertTrue(resp["success"])
        self.assertEqual(len(resp["memories"]), 1)
        metadata = resp["memories"][0]["metadata"]
        self.assertEqual(metadata["subject"], "Hello")
        self.assertEqual(metadata["needs_enrichment"], "True")
        for col in api.ENRICHMENT_CONTROL_COLUMNS:
            self.assertNotIn(col, metadata)

    def test_ensure_vector_indexes_creates_enrichment_claim_index(self):
        # Start with a table that does NOT yet have the enrichment control columns.
        self.db.tables["memory_emails"]["columns"] -= set(api.ENRICHMENT_CONTROL_COLUMNS.keys())

        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api, "ALLOWED_CATEGORIES", {"emails"}):
            api.ensure_vector_indexes()

        self.assertIn("memory_emails_needs_enrichment_id_idx", self.db.indexes)
        self.assertIn("memory_emails_enrichment_claim_idx", self.db.indexes)
        for col in api.ENRICHMENT_CONTROL_COLUMNS:
            self.assertIn(col, self.db.tables["memory_emails"]["columns"])

    def test_concurrent_workers_claim_disjoint_rows_with_skip_locked(self):
        for i in range(1, 11):
            self.db.insert_row("emails", f"email body {i}", needs_enrichment="True", subject=f"Subj {i}")

        claimed_by_worker: dict[str, list[int]] = {}
        barrier = threading.Barrier(2)

        def run_claim(worker: str):
            barrier.wait()
            with patch.object(api, "get_db_connection", side_effect=self.db.connection):
                resp = api.claim_enrichment_endpoint(
                    api.EnrichmentClaimRequest(category="emails", worker_name=worker, limit=5, lease_seconds=300),
                    token="test",
                )
            claimed_by_worker[worker] = [m["id"] for m in resp["memories"]]

        t1 = threading.Thread(target=run_claim, args=("worker-a",))
        t2 = threading.Thread(target=run_claim, args=("worker-b",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        ids_a = set(claimed_by_worker["worker-a"])
        ids_b = set(claimed_by_worker["worker-b"])
        self.assertEqual(len(ids_a), 5)
        self.assertEqual(len(ids_b), 5)
        self.assertTrue(ids_a.isdisjoint(ids_b))
        self.assertEqual(ids_a | ids_b, set(range(1, 11)))

        claim_queries = [sql for sql, _ in self.db.executed_sql if "FOR UPDATE SKIP LOCKED" in sql]
        self.assertGreaterEqual(len(claim_queries), 2)

    def test_stale_lease_reclaimed_after_timeout(self):
        row_id = self.db.insert_row("emails", "crash victim", needs_enrichment="True")

        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api.time, "time", return_value=1000.0):
            first = api.claim_enrichment_endpoint(
                api.EnrichmentClaimRequest(category="emails", worker_name="worker-crashed", limit=5, lease_seconds=60),
                token="test",
            )
        self.assertEqual([m["id"] for m in first["memories"]], [row_id])

        # Before lease expires: another worker gets nothing.
        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api.time, "time", return_value=1030.0):
            mid = api.claim_enrichment_endpoint(
                api.EnrichmentClaimRequest(category="emails", worker_name="worker-b", limit=5, lease_seconds=60),
                token="test",
            )
        self.assertEqual(mid["memories"], [])

        # After lease expires: another worker reclaims the row.
        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api.time, "time", return_value=1061.0):
            reclaimed = api.claim_enrichment_endpoint(
                api.EnrichmentClaimRequest(category="emails", worker_name="worker-b", limit=5, lease_seconds=60),
                token="test",
            )
        self.assertEqual([m["id"] for m in reclaimed["memories"]], [row_id])
        row = self.db.get_row("emails", row_id)
        self.assertEqual(row["enrichment_claimed_by"], "worker-b")
        self.assertEqual(row["enrichment_status"], "processing")

    def test_retry_backoff_skips_failing_newest_row_and_serves_older_rows(self):
        older_id = self.db.insert_row("emails", "older email", needs_enrichment="True")
        newest_id = self.db.insert_row("emails", "newest failing email", needs_enrichment="True")

        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api.time, "time", return_value=2000.0):
            first = api.claim_enrichment_endpoint(
                api.EnrichmentClaimRequest(category="emails", worker_name="worker-a", limit=1, lease_seconds=60),
                token="test",
            )
            self.assertEqual([m["id"] for m in first["memories"]], [newest_id])

            api.release_enrichment_endpoint(
                api.EnrichmentReleaseRequest(
                    category="emails",
                    ids=[str(newest_id)],
                    worker_name="worker-a",
                    retry=True,
                    error="LLM timeout",
                ),
                token="test",
            )

        newest_row = self.db.get_row("emails", newest_id)
        self.assertEqual(newest_row["enrichment_status"], "retry")
        self.assertEqual(newest_row["enrichment_attempts"], 1)
        self.assertEqual(newest_row["enrichment_error"], "LLM timeout")
        self.assertEqual(float(newest_row["enrichment_available_at"]), 2060.0)

        # Next claim at t=2005 skips newest_id (in backoff) and claims older_id!
        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api.time, "time", return_value=2005.0):
            second = api.claim_enrichment_endpoint(
                api.EnrichmentClaimRequest(category="emails", worker_name="worker-a", limit=1, lease_seconds=60),
                token="test",
            )
        self.assertEqual([m["id"] for m in second["memories"]], [older_id])

        # Verify bounded exponential backoff caps at 3600s.
        newest_row["enrichment_attempts"] = 10
        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api.time, "time", return_value=5000.0):
            api.release_enrichment_endpoint(
                api.EnrichmentReleaseRequest(
                    category="emails",
                    ids=[str(newest_id)],
                    retry=True,
                    error="still failing",
                ),
                token="test",
            )
        self.assertEqual(float(newest_row["enrichment_available_at"]), 8600.0)

    def test_clean_release_without_penalty_and_update_marks_done(self):
        row_id = self.db.insert_row("emails", "large email body", needs_enrichment="True")

        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api.time, "time", return_value=3000.0):
            api.claim_enrichment_endpoint(
                api.EnrichmentClaimRequest(category="emails", worker_name="worker-remote", limit=5, lease_seconds=60),
                token="test",
            )
            api.release_enrichment_endpoint(
                api.EnrichmentReleaseRequest(
                    category="emails",
                    ids=[str(row_id)],
                    worker_name="worker-remote",
                    retry=False,
                ),
                token="test",
            )

        row = self.db.get_row("emails", row_id)
        self.assertEqual(row["enrichment_status"], "pending")
        self.assertIsNone(row["enrichment_claimed_by"])
        self.assertEqual(row["enrichment_attempts"], 0)
        self.assertIsNone(row["enrichment_available_at"])

        # Another worker immediately claims and completes via /update.
        with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
             patch.object(api, "_ensure_table"), \
             patch.object(api, "invalidate_search_cache"), \
             patch.object(api.time, "time", return_value=3001.0):
            claimed = api.claim_enrichment_endpoint(
                api.EnrichmentClaimRequest(category="emails", worker_name="worker-nim", limit=5, lease_seconds=60),
                token="test",
            )
            self.assertEqual([m["id"] for m in claimed["memories"]], [row_id])
            api.update(
                api.MemoryUpdate(
                    id=str(row_id),
                    category="emails",
                    content="Enriched content",
                    metadata={"needs_enrichment": "False", "enrichment_summary": "Done"},
                    embedding_text="Enriched content",
                ),
                token="test",
            )

        self.assertEqual(row["needs_enrichment"], "False")
        self.assertEqual(row["enrichment_status"], "done")
        self.assertIsNone(row["enrichment_claimed_by"])


if __name__ == "__main__":
    unittest.main()
