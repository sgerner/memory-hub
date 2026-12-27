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
            ["add_document_tsv_column", "create_tsv_index"],
        )
        self.assertFalse(res["planned_steps"][0]["online"])
        self.assertIn("ACCESS EXCLUSIVE", res["planned_steps"][0]["warning"])
        self.assertFalse(any("ALTER TABLE" in sql for sql, _ in db.executed))
        self.assertFalse(any("CREATE INDEX" in sql for sql, _ in db.executed))
        self.assertFalse(any("DROP INDEX" in sql for sql, _ in db.executed))

    def test_default_apply_keeps_legacy_index_and_requires_explicit_drop(self):
        # Regression test: default --apply must keep the legacy expression index intact so
        # already-running API processes with cached schema/index mode are not left issuing
        # unindexed expression queries until they restart/refresh.
        db = FakeMigrationDB(has_document_tsv=False, tsv_index="missing", legacy_index="ready")
        res = mig.migrate_table(db, "memory_agent", apply=True, lock_timeout="5s", max_chars=50000)

        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "migrated")
        self.assertEqual(
            res["executed_steps"],
            ["add_document_tsv_column", "create_tsv_index"],
        )
        self.assertEqual(res["final_state"]["has_document_tsv"], True)
        self.assertEqual(res["final_state"]["tsv_index"], "ready")
        self.assertEqual(res["final_state"]["legacy_index"], "ready")
        self.assertIn("drop-legacy-only", res.get("next_step", ""))

        sqls = [sql for sql, _ in db.executed]
        self.assertIn("BEGIN", sqls)
        self.assertIn("COMMIT", sqls)
        self.assertTrue(any(sql == "SET LOCAL lock_timeout = %s" and params == ("5s",) for sql, params in db.executed))
        statements = [sql for sql, _ in db.executed]
        serial = statements.index("SET LOCAL max_parallel_maintenance_workers = 0")
        alter = next(i for i, sql in enumerate(statements) if sql.startswith("ALTER TABLE"))
        self.assertLess(serial, alter)
        self.assertIn("ANALYZE memory_agent", statements)
        alter_idx = next(i for i, sql in enumerate(sqls) if "ALTER TABLE memory_agent ADD COLUMN" in sql)
        create_idx = next(i for i, sql in enumerate(sqls) if "CREATE INDEX CONCURRENTLY memory_agent_document_tsv_gin_idx" in sql)
        self.assertLess(alter_idx, create_idx)
        self.assertFalse(any("DROP INDEX CONCURRENTLY IF EXISTS memory_agent_document_50k_simple_tsv_idx" in sql for sql in sqls))

        # Re-running default apply (without drop_legacy_only) is a no-op and still keeps legacy index
        db.executed.clear()
        rerun = mig.migrate_table(db, "memory_agent", apply=True, lock_timeout="5s", max_chars=50000)
        self.assertTrue(rerun["ok"])
        self.assertEqual(rerun["status"], "already_migrated")
        self.assertEqual(rerun["executed_steps"], [])
        self.assertEqual(db.legacy_index, "ready")
        self.assertFalse(any("DROP INDEX" in sql for sql, _ in db.executed))

        # Also verify the CLI default --apply keeps the legacy index until --drop-legacy-only --apply
        cli_db = FakeMigrationDB(has_document_tsv=False, tsv_index="missing", legacy_index="ready")
        stdout = io.StringIO()
        with mock.patch.object(mig, "get_db_connection", return_value=cli_db), redirect_stdout(stdout):
            code = mig.main(["--categories", "agent", "--apply"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["mode"], "apply")
        self.assertEqual(payload["tables"][0]["executed_steps"], ["add_document_tsv_column", "create_tsv_index"])
        self.assertEqual(cli_db.legacy_index, "ready")

        stdout_drop = io.StringIO()
        with mock.patch.object(mig, "get_db_connection", return_value=cli_db), redirect_stdout(stdout_drop):
            drop_code = mig.main(["--categories", "agent", "--drop-legacy-only", "--apply"])
        self.assertEqual(drop_code, 0)
        drop_payload = json.loads(stdout_drop.getvalue())
        self.assertEqual(drop_payload["tables"][0]["executed_steps"], ["drop_legacy_index"])
        self.assertEqual(cli_db.legacy_index, "missing")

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
            ["drop_invalid_tsv_index", "create_tsv_index"],
        )
        self.assertFalse(any("ALTER TABLE" in sql for sql, _ in db.executed))
        self.assertEqual(db.tsv_index, "ready")
        # Legacy index remains intact until explicit --drop-legacy-only after API refresh
        self.assertEqual(db.legacy_index, "ready")

    def test_invalid_index_after_create_fails_and_preserves_legacy_index(self):
        db = FakeMigrationDB(
            has_document_tsv=True,
            tsv_index="missing",
            legacy_index="ready",
            leave_tsv_index_invalid_on_create=True,
        )
        res = mig.migrate_table(db, "memory_agent", apply=True, lock_timeout="5s", max_chars=50000)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("left untouched", res["error"])
        self.assertEqual(db.legacy_index, "ready")
        self.assertFalse(any("DROP INDEX CONCURRENTLY IF EXISTS memory_agent_document_50k_simple_tsv_idx" in sql for sql, _ in db.executed))

    def test_drop_legacy_only_safety_and_idempotency(self):
        db = FakeMigrationDB(has_document_tsv=False, tsv_index="missing", legacy_index="ready")

        # Stage 1: migrate (keeps legacy index by default)
        stage1 = mig.migrate_table(db, "memory_agent", apply=True, max_chars=50000)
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

        # Stage 3: --drop-legacy-only dry-run plans drop without executing
        db.tsv_index = "ready"
        planned_drop = mig.migrate_table(db, "memory_agent", apply=False, drop_legacy_only=True, max_chars=50000)
        self.assertTrue(planned_drop["ok"])
        self.assertEqual(planned_drop["status"], "planned")
        self.assertEqual([s["action"] for s in planned_drop["planned_steps"]], ["drop_legacy_index"])
        self.assertEqual(db.legacy_index, "ready")

        # Stage 4: --drop-legacy-only --apply drops legacy index once tsv index is ready
        stage4 = mig.migrate_table(db, "memory_agent", apply=True, drop_legacy_only=True, max_chars=50000)
        self.assertTrue(stage4["ok"])
        self.assertEqual(stage4["executed_steps"], ["drop_legacy_index"])
        self.assertEqual(db.legacy_index, "missing")

        # Stage 5: idempotent re-run does nothing
        db.executed.clear()
        noop = mig.migrate_table(db, "memory_agent", apply=True, max_chars=50000)
        self.assertTrue(noop["ok"])
        self.assertEqual(noop["status"], "already_migrated")
        self.assertEqual(noop["executed_steps"], [])

        noop_drop = mig.migrate_table(db, "memory_agent", apply=True, drop_legacy_only=True, max_chars=50000)
        self.assertTrue(noop_drop["ok"])
        self.assertEqual(noop_drop["status"], "already_clean")
        self.assertEqual(noop_drop["executed_steps"], [])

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

    def test_get_allowed_lexical_categories_defaults_to_memory_categories(self):
        # Unset LEXICAL_INDEX_CATEGORIES inherits custom MEMORY_CATEGORIES
        with mock.patch.dict("os.environ", {"MEMORY_CATEGORIES": "agent,notes"}, clear=False):
            with mock.patch.dict("os.environ", {}, clear=False) as env:
                env.pop("LEXICAL_INDEX_CATEGORIES", None)
                allowed = mig.get_allowed_lexical_categories()
                self.assertEqual(allowed, ["agent", "notes"])
                self.assertEqual(mig.validate_categories(None, allowed), ["agent", "notes"])

        # Empty or whitespace-only LEXICAL_INDEX_CATEGORIES inherits custom MEMORY_CATEGORIES
        for blank in ("", "   ", "\t\n"):
            with self.subTest(blank=blank):
                with mock.patch.dict(
                    "os.environ",
                    {"MEMORY_CATEGORIES": "agent,notes", "LEXICAL_INDEX_CATEGORIES": blank},
                    clear=False,
                ):
                    self.assertEqual(mig.get_allowed_lexical_categories(), ["agent", "notes"])

        # Explicit LEXICAL_INDEX_CATEGORIES override is respected and intersected with MEMORY_CATEGORIES
        with mock.patch.dict(
            "os.environ",
            {"MEMORY_CATEGORIES": "agent,notes", "LEXICAL_INDEX_CATEGORIES": "notes"},
            clear=False,
        ):
            self.assertEqual(mig.get_allowed_lexical_categories(), ["notes"])

        with mock.patch.dict(
            "os.environ",
            {"MEMORY_CATEGORIES": "agent,notes", "LEXICAL_INDEX_CATEGORIES": "agent,other"},
            clear=False,
        ):
            self.assertEqual(mig.get_allowed_lexical_categories(), ["agent"])


if __name__ == "__main__":
    unittest.main()
