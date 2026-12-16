import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import migrate_document_tsv as mig


class FakeMigrationDB:
    """Stateful fake PostgreSQL connection for testing migrate_document_tsv."""

    def __init__(
        self,
        *,
        table_exists: bool = True,
        has_document_tsv: bool = False,
        tsv_index: str = "missing",
        legacy_index: str = "ready",
        fail_on_substring: str | None = None,
        fail_exc: Exception | None = None,
        leave_tsv_index_invalid_on_create: bool = False,
    ):
        self.table_exists = table_exists
        self.has_document_tsv = has_document_tsv
        self.tsv_index = tsv_index
        self.legacy_index = legacy_index
        self.fail_on_substring = fail_on_substring
        self.fail_exc = fail_exc or RuntimeError("injected failure")
        self.leave_tsv_index_invalid_on_create = leave_tsv_index_invalid_on_create
        self.autocommit = False
        self.executed: list[tuple[str, object]] = []
        self.closed = False

    def cursor(self):
        return _FakeMigrationCursor(self)

    def close(self):
        self.closed = True


class _FakeMigrationCursor:
    def __init__(self, db: FakeMigrationDB):
        self.db = db
        self._one = None
        self._all = []

    def execute(self, sql, params=None):
        self.db.executed.append((sql, params))
        normalized = " ".join(sql.split())

        if self.db.fail_on_substring and self.db.fail_on_substring in normalized:
            if "CREATE INDEX CONCURRENTLY" in normalized and "document_tsv_gin_idx" in normalized:
                self.db.tsv_index = "invalid"
            raise self.db.fail_exc

        if "SELECT to_regclass(%s)" in normalized:
            self._one = {"table_ref": "memory_agent" if self.db.table_exists else None}
        elif "FROM information_schema.columns" in normalized:
            cols = [{"column_name": "id"}, {"column_name": "document"}]
            if self.db.has_document_tsv:
                cols.append({"column_name": "document_tsv"})
            self._all = cols
        elif "FROM pg_index i" in normalized:
            idx_name = params[0]
            state = self.db.tsv_index if idx_name.endswith("_document_tsv_gin_idx") else self.db.legacy_index
            if state == "missing":
                self._one = None
            elif state == "invalid":
                self._one = {"ready": False}
            else:
                self._one = {"ready": True}
        elif normalized.startswith("ALTER TABLE") and "ADD COLUMN IF NOT EXISTS document_tsv" in normalized:
            self.db.has_document_tsv = True
        elif normalized.startswith("DROP INDEX CONCURRENTLY IF EXISTS"):
            if "_document_tsv_gin_idx" in normalized:
                self.db.tsv_index = "missing"
            elif "_document_50k_simple_tsv_idx" in normalized:
                self.db.legacy_index = "missing"
        elif normalized.startswith("CREATE INDEX CONCURRENTLY") and "_document_tsv_gin_idx" in normalized:
            self.db.tsv_index = "invalid" if self.db.leave_tsv_index_invalid_on_create else "ready"

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._all)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class MigrateDocumentTsvTests(unittest.TestCase):
    def test_dry_run_executes_no_ddl_and_warns_about_access_exclusive_rewrite(self):
        db = FakeMigrationDB(has_document_tsv=False, tsv_index="missing", legacy_index="ready")
        res = mig.migrate_table(db, "memory_agent", apply=False, lock_timeout="5s", max_chars=50000)

        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "planned")
        self.assertEqual(res["executed_steps"], [])
        self.assertEqual(
            [s["action"] for s in res["planned_steps"]],
            ["add_document_tsv_column", "create_tsv_index", "drop_legacy_index"],
        )
        self.assertFalse(res["planned_steps"][0]["online"])
        self.assertIn("ACCESS EXCLUSIVE", res["planned_steps"][0]["warning"])
        self.assertFalse(any("ALTER TABLE" in sql for sql, _ in db.executed))
        self.assertFalse(any("CREATE INDEX" in sql for sql, _ in db.executed))
        self.assertFalse(any("DROP INDEX" in sql for sql, _ in db.executed))

    def test_full_apply_sets_lock_timeout_builds_index_concurrently_and_drops_legacy(self):
        db = FakeMigrationDB(has_document_tsv=False, tsv_index="missing", legacy_index="ready")
        res = mig.migrate_table(db, "memory_agent", apply=True, lock_timeout="5s", max_chars=50000)

        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "migrated")
        self.assertEqual(
            res["executed_steps"],
            ["add_document_tsv_column", "create_tsv_index", "drop_legacy_index"],
        )
        self.assertEqual(res["final_state"]["has_document_tsv"], True)
        self.assertEqual(res["final_state"]["tsv_index"], "ready")
        self.assertEqual(res["final_state"]["legacy_index"], "missing")

        sqls = [sql for sql, _ in db.executed]
        self.assertIn("BEGIN", sqls)
        self.assertIn("COMMIT", sqls)
        self.assertTrue(any(sql == "SET LOCAL lock_timeout = %s" and params == ("5s",) for sql, params in db.executed))
        # Verify ordering: ALTER TABLE -> CREATE INDEX CONCURRENTLY -> DROP INDEX CONCURRENTLY legacy
        alter_idx = next(i for i, sql in enumerate(sqls) if "ALTER TABLE memory_agent ADD COLUMN" in sql)
        create_idx = next(i for i, sql in enumerate(sqls) if "CREATE INDEX CONCURRENTLY memory_agent_document_tsv_gin_idx" in sql)
        drop_idx = next(i for i, sql in enumerate(sqls) if "DROP INDEX CONCURRENTLY IF EXISTS memory_agent_document_50k_simple_tsv_idx" in sql)
        self.assertLess(alter_idx, create_idx)
        self.assertLess(create_idx, drop_idx)

    def test_interrupted_alter_table_rolls_back_and_preserves_legacy_index(self):
        db = FakeMigrationDB(
            has_document_tsv=False,
            tsv_index="missing",
            legacy_index="ready",
            fail_on_substring="ALTER TABLE",
            fail_exc=RuntimeError("canceling statement due to lock timeout"),
        )
        res = mig.migrate_table(db, "memory_agent", apply=True, lock_timeout="2s", max_chars=50000)

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("lock timeout", res["error"])
        self.assertEqual(res["executed_steps"], [])
        self.assertFalse(db.has_document_tsv)
        self.assertEqual(db.legacy_index, "ready")
        sqls = [sql for sql, _ in db.executed]
        self.assertIn("ROLLBACK", sqls)
        self.assertFalse(any("CREATE INDEX" in sql for sql in sqls))
        self.assertFalse(any("DROP INDEX" in sql for sql in sqls))

    def test_interrupted_create_index_does_not_drop_legacy_index_and_is_resumable(self):
        db = FakeMigrationDB(
            has_document_tsv=False,
            tsv_index="missing",
            legacy_index="ready",
            fail_on_substring="CREATE INDEX CONCURRENTLY",
            fail_exc=RuntimeError("connection terminated during index build"),
        )
        first = mig.migrate_table(db, "memory_agent", apply=True, lock_timeout="5s", max_chars=50000)
        self.assertFalse(first["ok"])
        self.assertEqual(first["executed_steps"], ["add_document_tsv_column"])
        self.assertTrue(db.has_document_tsv)
        self.assertEqual(db.tsv_index, "invalid")
        self.assertEqual(db.legacy_index, "ready")
        self.assertFalse(any("DROP INDEX CONCURRENTLY IF EXISTS memory_agent_document_50k_simple_tsv_idx" in sql for sql, _ in db.executed))

        # Resume by re-running the exact same migration without the injected failure
        db.fail_on_substring = None
        db.executed.clear()
        resumed = mig.migrate_table(db, "memory_agent", apply=True, lock_timeout="5s", max_chars=50000)
        self.assertTrue(resumed["ok"])
        self.assertEqual(resumed["status"], "migrated")
        self.assertEqual(
            resumed["executed_steps"],
            ["drop_invalid_tsv_index", "create_tsv_index", "drop_legacy_index"],
        )
        self.assertFalse(any("ALTER TABLE" in sql for sql, _ in db.executed))
        self.assertEqual(db.tsv_index, "ready")
        self.assertEqual(db.legacy_index, "missing")

    def test_invalid_index_after_create_refuses_to_drop_legacy_index(self):
        db = FakeMigrationDB(
            has_document_tsv=True,
            tsv_index="missing",
            legacy_index="ready",
            leave_tsv_index_invalid_on_create=True,
        )
        res = mig.migrate_table(db, "memory_agent", apply=True, lock_timeout="5s", max_chars=50000)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("refusing to drop legacy index", res["error"])
        self.assertEqual(db.legacy_index, "ready")
        self.assertFalse(any("DROP INDEX CONCURRENTLY IF EXISTS memory_agent_document_50k_simple_tsv_idx" in sql for sql, _ in db.executed))

    def test_keep_legacy_index_and_drop_legacy_only_safety(self):
        db = FakeMigrationDB(has_document_tsv=False, tsv_index="missing", legacy_index="ready")

        # Stage 1: migrate while keeping legacy index
        stage1 = mig.migrate_table(db, "memory_agent", apply=True, keep_legacy_index=True, max_chars=50000)
        self.assertTrue(stage1["ok"])
        self.assertEqual(stage1["executed_steps"], ["add_document_tsv_column", "create_tsv_index"])
        self.assertEqual(db.tsv_index, "ready")
        self.assertEqual(db.legacy_index, "ready")

        # Stage 2: --drop-legacy-only refuses when tsv index is not ready
        db.tsv_index = "invalid"
        refused = mig.migrate_table(db, "memory_agent", apply=True, drop_legacy_only=True, max_chars=50000)
        self.assertTrue(refused["ok"])
        self.assertEqual(refused["status"], "skipped_tsv_index_not_ready")
        self.assertEqual(db.legacy_index, "ready")

        # Stage 3: --drop-legacy-only drops legacy index once tsv index is ready
        db.tsv_index = "ready"
        stage3 = mig.migrate_table(db, "memory_agent", apply=True, drop_legacy_only=True, max_chars=50000)
        self.assertTrue(stage3["ok"])
        self.assertEqual(stage3["executed_steps"], ["drop_legacy_index"])
        self.assertEqual(db.legacy_index, "missing")

        # Stage 4: idempotent re-run does nothing
        db.executed.clear()
        noop = mig.migrate_table(db, "memory_agent", apply=True, max_chars=50000)
        self.assertTrue(noop["ok"])
        self.assertEqual(noop["status"], "already_migrated")
        self.assertEqual(noop["executed_steps"], [])

    def test_cli_dry_run_default_and_validation(self):
        db = FakeMigrationDB(has_document_tsv=False, tsv_index="missing", legacy_index="ready")
        stdout = io.StringIO()
        with mock.patch.object(mig, "get_db_connection", return_value=db), redirect_stdout(stdout):
            code = mig.main(["--categories", "agent"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["mode"], "dry_run")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["tables"][0]["status"], "planned")
        self.assertTrue(db.closed)

        # --dry-run overrides --apply
        db2 = FakeMigrationDB(has_document_tsv=False, tsv_index="missing", legacy_index="ready")
        stdout2 = io.StringIO()
        with mock.patch.object(mig, "get_db_connection", return_value=db2), redirect_stdout(stdout2):
            code2 = mig.main(["--categories", "agent", "--apply", "--dry-run"])
        self.assertEqual(code2, 0)
        self.assertEqual(json.loads(stdout2.getvalue())["mode"], "dry_run")
        self.assertFalse(db2.has_document_tsv)

        # Invalid --lock-timeout rejected with exit code 2
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            bad_code = mig.main(["--categories", "agent", "--lock-timeout", "5s; DROP TABLE x"])
        self.assertEqual(bad_code, 2)


if __name__ == "__main__":
    unittest.main()
