import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")

import main as api


EXPECTED_EMAIL_OPERATIONAL_INDEXES = {
    "memory_emails_account_date_idx": (
        "CREATE INDEX CONCURRENTLY memory_emails_account_date_idx ON memory_emails (account, date)"
    ),
    "memory_emails_embedding_queue_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_emails_embedding_queue_id_idx ON memory_emails (id DESC) "
        f"WHERE {api.EMBEDDING_QUEUE_INDEX_PREDICATE_SQL}"
    ),
    "memory_emails_needs_enrichment_active_idx": (
        "CREATE INDEX CONCURRENTLY memory_emails_needs_enrichment_active_idx ON memory_emails (id DESC) "
        "WHERE (LOWER(COALESCE(needs_enrichment, 'false')) IN ('true', '1', 'yes'))"
    ),
    "memory_emails_lifecycle_status_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_emails_lifecycle_status_id_idx "
        "ON memory_emails (lifecycle_status, id DESC)"
    ),
    "memory_emails_related_to_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_emails_related_to_id_idx ON memory_emails (id DESC) "
        "WHERE related_to IS NOT NULL"
    ),
}

EXPECTED_AGENT_OPERATIONAL_INDEXES = {
    "memory_agent_embedding_queue_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_agent_embedding_queue_id_idx ON memory_agent (id DESC) "
        f"WHERE {api.EMBEDDING_QUEUE_INDEX_PREDICATE_SQL}"
    ),
    "memory_agent_needs_enrichment_active_idx": (
        "CREATE INDEX CONCURRENTLY memory_agent_needs_enrichment_active_idx ON memory_agent (id DESC) "
        "WHERE (LOWER(COALESCE(needs_enrichment, 'false')) IN ('true', '1', 'yes'))"
    ),
    "memory_agent_lifecycle_status_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_agent_lifecycle_status_id_idx "
        "ON memory_agent (lifecycle_status, id DESC)"
    ),
    "memory_agent_related_to_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_agent_related_to_id_idx ON memory_agent (id DESC) "
        "WHERE related_to IS NOT NULL"
    ),
    "memory_agent_unreflected_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_agent_unreflected_id_idx ON memory_agent (id DESC) "
        "WHERE (reflected IS NULL OR LOWER(reflected) NOT IN ('true', '1'))"
    ),
    "memory_agent_source_id_idx": (
        "CREATE INDEX CONCURRENTLY memory_agent_source_id_idx ON memory_agent (source, id DESC)"
    ),
}

EXPECTED_HNSW_INDEXES = {
    "memory_emails_embedding_halfvec_hnsw_idx": (
        "CREATE INDEX CONCURRENTLY memory_emails_embedding_halfvec_hnsw_idx ON memory_emails "
        f"USING hnsw ((embedding::halfvec({api.EMBEDDING_DIMS})) halfvec_cosine_ops) "
        "WITH (m=32, ef_construction=128)"
    ),
    "memory_agent_embedding_halfvec_hnsw_idx": (
        "CREATE INDEX CONCURRENTLY memory_agent_embedding_halfvec_hnsw_idx ON memory_agent "
        f"USING hnsw ((embedding::halfvec({api.EMBEDDING_DIMS})) halfvec_cosine_ops) "
        "WITH (m=32, ef_construction=128)"
    ),
}

ALL_EXPECTED_INDEXES = {
    **EXPECTED_EMAIL_OPERATIONAL_INDEXES,
    **EXPECTED_AGENT_OPERATIONAL_INDEXES,
    **EXPECTED_HNSW_INDEXES,
}

FULL_SCHEMA_MAP = {
    "memory_emails": {
        "id",
        "document",
        "account",
        "date",
        "embedding",
        "embedding_status",
        "needs_enrichment",
        "lifecycle_status",
        "related_to",
    },
    "memory_agent": {
        "id",
        "document",
        "embedding",
        "embedding_status",
        "needs_enrichment",
        "lifecycle_status",
        "related_to",
        "reflected",
        "source",
    },
}


class VectorAndOperationalIndexBootstrapTests(unittest.TestCase):
    def _run_bootstrap(self, schema_map, index_ready_map=None, fail_on=()):
        index_ready_map = index_ready_map or {}
        executed_sql = []

        class BootstrapCursor:
            def __init__(self):
                self._one = None
                self._all = []

            def execute(self, query, params=None):
                executed_sql.append((query, params))
                if any(fragment in query for fragment in fail_on):
                    raise RuntimeError(f"simulated failure for: {query}")
                normalized = " ".join(query.split())
                if "SELECT to_regclass(%s)" in normalized and params:
                    rel = params[0].split(".", 1)[-1]
                    self._one = {"to_regclass": rel if rel in schema_map else None}
                elif "FROM information_schema.columns" in normalized and params:
                    cols = sorted(schema_map.get(params[0], set()))
                    self._all = [{"column_name": col} for col in cols]
                elif "FROM pg_index i" in normalized and params:
                    name = params[0]
                    if name in index_ready_map and index_ready_map[name] is not None:
                        self._one = {"ready": index_ready_map[name]}
                    else:
                        self._one = None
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

        with api.schema_cache_lock:
            api.schema_cache.clear()
        conn = MagicMock()
        conn.cursor.return_value = BootstrapCursor()
        with patch.object(api, "get_db_connection") as db:
            db.return_value.__enter__.return_value = conn
            api.ensure_vector_indexes()
        with api.schema_cache_lock:
            api.schema_cache.clear()
        return executed_sql

    def test_creates_missing_operational_and_hnsw_indexes_and_prewarms(self):
        executed = self._run_bootstrap(FULL_SCHEMA_MAP)

        for index_name, expected_sql in ALL_EXPECTED_INDEXES.items():
            checks = [
                (sql, params)
                for sql, params in executed
                if "i.indisvalid AND i.indisready AS ready" in sql
                and "i.indexrelid = to_regclass(%s)" in sql
                and "i.indrelid = to_regclass(%s)" in sql
                and params == (index_name, expected_sql.split(" ON ")[1].split()[0])
            ]
            self.assertEqual(len(checks), 1, f"expected pg_index validity check for {index_name}")
            drops = [sql for sql, _ in executed if f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}" in sql]
            self.assertEqual(drops, [], f"missing index {index_name} should not be dropped")
            creates = [sql for sql, _ in executed if f"CREATE INDEX CONCURRENTLY {index_name} " in sql]
            self.assertEqual(creates, [expected_sql])

        prewarms = [params for sql, params in executed if "SELECT pg_prewarm(%s)" in sql]
        self.assertEqual(
            set(prewarms),
            {(name,) for name in EXPECTED_HNSW_INDEXES},
        )

    def test_recovers_invalid_operational_and_hnsw_indexes(self):
        executed = self._run_bootstrap(
            FULL_SCHEMA_MAP,
            index_ready_map={name: False for name in ALL_EXPECTED_INDEXES},
        )
        sql_list = [sql for sql, _ in executed]

        for index_name, expected_sql in ALL_EXPECTED_INDEXES.items():
            drop_sql = f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"
            drop_positions = [i for i, sql in enumerate(sql_list) if sql == drop_sql]
            create_positions = [i for i, sql in enumerate(sql_list) if sql == expected_sql]
            self.assertEqual(len(drop_positions), 1, f"expected drop for invalid {index_name}")
            self.assertEqual(len(create_positions), 1, f"expected recreate for invalid {index_name}")
            self.assertLess(
                drop_positions[0],
                create_positions[0],
                f"expected drop before create for {index_name}",
            )

        for index_name, expected_sql in EXPECTED_HNSW_INDEXES.items():
            create_pos = sql_list.index(expected_sql)
            prewarm_positions = [
                i
                for i, (sql, params) in enumerate(executed)
                if sql == "SELECT pg_prewarm(%s)" and params == (index_name,)
            ]
            self.assertEqual(len(prewarm_positions), 1, f"expected pg_prewarm after rebuilding {index_name}")
            self.assertLess(create_pos, prewarm_positions[0])

    def test_preserves_ready_operational_and_hnsw_indexes_and_still_prewarms_hnsw(self):
        executed = self._run_bootstrap(
            FULL_SCHEMA_MAP,
            index_ready_map={name: True for name in ALL_EXPECTED_INDEXES},
        )

        for index_name in ALL_EXPECTED_INDEXES:
            mutations = [
                sql
                for sql, _ in executed
                if index_name in sql and ("CREATE INDEX" in sql or "DROP INDEX" in sql)
            ]
            self.assertEqual(mutations, [], f"ready index {index_name} should not be dropped or recreated")

        prewarms = [params for sql, params in executed if "SELECT pg_prewarm(%s)" in sql]
        self.assertEqual(
            set(prewarms),
            {(name,) for name in EXPECTED_HNSW_INDEXES},
        )

    def test_skips_pg_prewarm_when_hnsw_recovery_fails_and_continues(self):
        failed_hnsw = "memory_agent_embedding_halfvec_hnsw_idx"
        healthy_hnsw = "memory_emails_embedding_halfvec_hnsw_idx"

        for failure_fragment in (
            f"DROP INDEX CONCURRENTLY IF EXISTS {failed_hnsw}",
            f"CREATE INDEX CONCURRENTLY {failed_hnsw} ",
        ):
            with self.subTest(failure_fragment=failure_fragment):
                executed = self._run_bootstrap(
                    FULL_SCHEMA_MAP,
                    index_ready_map={name: False for name in ALL_EXPECTED_INDEXES},
                    fail_on=(failure_fragment,),
                )
                prewarms = [params for sql, params in executed if "SELECT pg_prewarm(%s)" in sql]
                self.assertNotIn((failed_hnsw,), prewarms)
                self.assertIn((healthy_hnsw,), prewarms)

                # Remaining indexes on memory_emails still recover after memory_agent HNSW failure
                self.assertIn(
                    EXPECTED_HNSW_INDEXES[healthy_hnsw],
                    [sql for sql, _ in executed],
                )

    def test_operational_index_failure_logs_and_continues_bootstrap(self):
        failing_op = "memory_agent_embedding_queue_id_idx"
        executed = self._run_bootstrap(
            FULL_SCHEMA_MAP,
            index_ready_map={name: False for name in ALL_EXPECTED_INDEXES},
            fail_on=(f"CREATE INDEX CONCURRENTLY {failing_op} ",),
        )
        sql_list = [sql for sql, _ in executed]

        # Other operational indexes on the same table and the HNSW index still recover
        for index_name, expected_sql in EXPECTED_AGENT_OPERATIONAL_INDEXES.items():
            if index_name == failing_op:
                continue
            self.assertIn(expected_sql, sql_list)

        self.assertIn(
            EXPECTED_HNSW_INDEXES["memory_agent_embedding_halfvec_hnsw_idx"],
            sql_list,
        )
        prewarms = [params for sql, params in executed if "SELECT pg_prewarm(%s)" in sql]
        self.assertIn(("memory_agent_embedding_halfvec_hnsw_idx",), prewarms)


if __name__ == "__main__":
    unittest.main()
