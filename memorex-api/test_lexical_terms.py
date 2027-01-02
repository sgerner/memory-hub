import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

import psycopg2


os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")

spec = importlib.util.spec_from_file_location("memorex_api_main", Path(__file__).with_name("main.py"))
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


class _SyntaxErrorFakeCursor:
    def __init__(self, vector_rows):
        self.vector_rows = vector_rows
        self.executed = []
        self._last_rows = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if "ts_rank_cd" in sql:
            raise psycopg2.errors.SyntaxError("syntax error in tsquery")
        if "ORDER BY embedding" in sql:
            self._last_rows = list(self.vector_rows)
        else:
            self._last_rows = []

    def fetchall(self):
        return list(self._last_rows)


class SearchPipelineTests(unittest.TestCase):
    def test_build_lexical_tsquery_keeps_technical_terms(self):
        technical_terms = [
            "api",
            "config",
            "configuration",
            "credential",
            "credentials",
            "decision",
            "decisions",
            "key",
            "keys",
            "password",
            "secret",
            "secrets",
            "token",
            "tokens",
        ]
        for term in technical_terms:
            with self.subTest(term=term):
                self.assertEqual(main.build_lexical_tsquery(term), f"{term}:*")

        self.assertEqual(
            main.build_lexical_tsquery("API key rotation and token config"),
            "api:* | key:* | rotation:* | token:* | config:*",
        )

    def test_build_lexical_tsquery_drops_english_stop_words(self):
        self.assertEqual(
            main.build_lexical_tsquery("How can our secret password be rotated after this?"),
            "secret:* | password:* | rotated:*",
        )

    def test_build_lexical_tsquery_keeps_readme_recall_query_decisions(self):
        self.assertEqual(
            main.build_lexical_tsquery("What decisions did I make about authentication?"),
            "decisions:* | make:* | authentication:*",
        )

    def test_build_lexical_tsquery_returns_empty_for_stop_words_only(self):
        self.assertEqual(
            main.build_lexical_tsquery("What did our about and for from with the this?"),
            "",
        )

    def test_build_lexical_tsquery_preserves_accented_latin_and_eszett(self):
        self.assertEqual(
            main.build_lexical_tsquery("Café naïve résumé Straße"),
            "café:* | naïve:* | résumé:* | straße:*",
        )

    def test_build_lexical_tsquery_normalizes_nfd_input_and_deduplicates(self):
        # "cafe\u0301" (NFD) should normalize to NFC "café" and deduplicate with NFC "café".
        self.assertEqual(
            main.build_lexical_tsquery("cafe\u0301 Café re\u0301sume\u0301"),
            "café:* | résumé:*",
        )

    def test_build_lexical_tsquery_preserves_japanese_and_two_char_cjk_terms(self):
        self.assertEqual(
            main.build_lexical_tsquery("東京 データベース 検索"),
            "東京:* | データベース:* | 検索:*",
        )
        # Single characters and stop words are dropped; 2-char ASCII is not searched beside longer terms.
        self.assertEqual(
            main.build_lexical_tsquery("本 東京 go to api"),
            "東京:* | api:*",
        )

    def test_build_lexical_tsquery_retains_two_char_technical_terms_as_exact_lexemes(self):
        cases = {
            "go db": "go | db",
            "ci cd": "ci | cd",
            "ci/cd": "ci | cd",
            "s3 ip": "s3 | ip",
            "pr 42": "pr | 42",
            "v2 db": "v2 | db",
            "ai ml": "ai | ml",
            "deploy go v2 to s3": "deploy:*",
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(main.build_lexical_tsquery(query), expected)

    def test_build_lexical_tsquery_drops_two_char_stop_words_and_single_char_tokens(self):
        self.assertEqual(main.build_lexical_tsquery("is it in to of"), "")
        self.assertEqual(
            main.build_lexical_tsquery(
                "am an as at be by do he if in is it me my no of on or so to up us we"
            ),
            "",
        )
        self.assertEqual(
            main.build_lexical_tsquery("How can our secret password be rotated after this?"),
            "secret:* | password:* | rotated:*",
        )
        # Single-character tokens and symbol-suffixed 1-char names remain dropped.
        self.assertEqual(main.build_lexical_tsquery("a i c++"), "")

    def test_build_lexical_tsquery_preserves_russian_cyrillic(self):
        self.assertEqual(
            main.build_lexical_tsquery("Привет мир аутентификация"),
            "привет:* | мир:* | аутентификация:*",
        )

    def test_build_identifier_tsquery_matches_code_names_as_phrases(self):
        cases = {
            "where is embedding_available_at set": "'embedding_available_at'",
            "SEARCH_TOTAL_BUDGET_MS": "'search_total_budget_ms'",
            "getUserName or getUserName in main.py": "'getusername' | 'main.py'",
            "scripts/pilot-jobs.sh": "'scripts/pilot-jobs.sh'",
            "pilot-jobs.sh in memorex-api/main.py": "'pilot-jobs.sh' | 'memorex-api/main.py'",
            "main.search_multi(limit=5)": "'main.search_multi'",
            "x.y": "'x.y'",
            "Retry when GPU is down.": "",
            "read-only multi-category cross-encoder": "",
            "This mode is read-only.": "",
            "release on 2026-12-21 with python 3.12 and 3.12.1": "",
            "date 2026/12/21 and count 1_000": "",
            "e.g. retry logic": "",
            "i.e. fallback path": "",
            "read/write permissions": "",
            "CI/CD pipeline": "",
            "PostgreSQL connection pool": "",
            "FastAPI dependency injection": "",
            "GitHub Actions workflow": "",
            "GitLab JavaScript TypeScript GraphQL MySQL SQLite MongoDB PyTorch OpenAI macOS iOS DevOps gRPC": "",
            "src/auth": "'src/auth'",
            "PostgreSQL embedding_available_at": "'embedding_available_at'",
            "src/getUserName and src/auth/login and v1/users and main.c": (
                "'src/getusername' | 'src/auth/login' | 'v1/users' | 'main.c'"
            ),
            "x_y'); DROP TABLE memory_code; --": "'x_y' | 'memory_code'",
            "": "",
        }
        for query, expected in cases.items():
            with self.subTest(query=query):
                self.assertEqual(main.build_identifier_tsquery(query), expected)

    def test_only_code_plans_use_identifier_phrases(self):
        def plan_for(category, query, embedding="[0.1]", cols=None, metadata=None):
            return main._build_category_search_plan(
                category,
                f"memory_{category}",
                cols or {"id", "document", "created_at"},
                True,
                query,
                embedding,
                5,
                metadata,
            )

        def tsquery(category, query, embedding="[0.1]"):
            return plan_for(category, query, embedding).lexical_params[0]

        self.assertEqual(tsquery("code", "find user_auth_token"), "'user_auth_token'")
        self.assertEqual(tsquery("agent", "user_auth_token"), "user:* | auth:* | token:*")
        self.assertEqual(tsquery("agent", "retry policy"), "retry:* | policy:*")
        self.assertEqual(tsquery("code", "retry policy"), "retry:* & policy:*")
        self.assertEqual(tsquery("code", "retry policy", embedding=""), "retry:* | policy:*")

        # Hyphenated prose, dates, and numeric versions do not trigger identifier override or _exact_name.
        prose_plan = plan_for("code", "read-only multi-category 2026-12-21 python 3.12")
        self.assertEqual(
            prose_plan.lexical_params[0],
            "read:* & only:* & multi:* & category:* & 2026:* & python:*",
        )
        self.assertNotIn("_exact_name", prose_plan.lexical_query)

        prose_fallback = plan_for("code", "read-only multi-category 2026-12-21 python 3.12", embedding="")
        self.assertEqual(
            prose_fallback.lexical_params[0],
            "read:* | only:* | multi:* | category:* | 2026:* | python:*",
        )
        self.assertNotIn("_exact_name", prose_fallback.lexical_query)

        # Known dotted abbreviations, common prose slash pairs, and mixed-case brand names keep
        # normal lexical terms and never trigger _exact_name.
        for query, expected_emb, expected_fallback in (
            ("e.g. retry policy", "retry:* & policy:*", "retry:* | policy:*"),
            ("i.e. fallback queue", "fallback:* & queue:*", "fallback:* | queue:*"),
            ("read/write lock", "read:* & write:* & lock:*", "read:* | write:* | lock:*"),
            ("and/or fallback", "fallback:*", "fallback:*"),
            ("CI/CD deploy", "deploy:*", "deploy:*"),
            ("PostgreSQL pool", "postgresql:* & pool:*", "postgresql:* | pool:*"),
            ("FastAPI router", "fastapi:* & router:*", "fastapi:* | router:*"),
            ("GitHub webhook", "github:* & webhook:*", "github:* | webhook:*"),
        ):
            with self.subTest(prose_query=query):
                emb_prose_plan = plan_for("code", query, embedding="[0.1]")
                self.assertEqual(emb_prose_plan.lexical_params[0], expected_emb)
                self.assertNotIn("_exact_name", emb_prose_plan.lexical_query)

                fb_prose_plan = plan_for("code", query, embedding="")
                self.assertEqual(fb_prose_plan.lexical_params[0], expected_fallback)
                self.assertNotIn("_exact_name", fb_prose_plan.lexical_query)

        # Mixed brand + real symbol keeps the real symbol as exact phrase and retains the brand in
        # lexical-only fallback.
        mixed_emb_plan = plan_for(
            "code",
            "PostgreSQL embedding_available_at",
            embedding="[0.1]",
            cols={"id", "document", "document_tsv", "created_at"},
        )
        self.assertEqual(mixed_emb_plan.lexical_params[0], "'embedding_available_at'")
        self.assertIn("TRUE AS _exact_name", mixed_emb_plan.lexical_query)

        mixed_fallback_plan = plan_for(
            "code",
            "PostgreSQL embedding_available_at",
            embedding="",
            cols={"id", "document", "document_tsv", "created_at"},
        )
        self.assertEqual(
            mixed_fallback_plan.lexical_params[0],
            "'embedding_available_at' | postgresql:*",
        )
        self.assertEqual(mixed_fallback_plan.lexical_params[1], "'embedding_available_at'")
        self.assertNotIn("TRUE AS _exact_name", mixed_fallback_plan.lexical_query)
        self.assertIn("(t.document_tsv @@ exact_q) AS _exact_name", mixed_fallback_plan.lexical_query)

        # With embeddings present, identifier queries keep narrow identifier-only scan and TRUE AS _exact_name.
        emb_id_plan = plan_for(
            "code",
            "retry policy in main.py",
            embedding="[0.1]",
            cols={"id", "document", "document_tsv", "created_at"},
        )
        self.assertEqual(emb_id_plan.lexical_params[0], "'main.py'")
        self.assertIn("TRUE AS _exact_name", emb_id_plan.lexical_query)

        # Lexical-only fallback preserves non-identifier terms and computes _exact_name via PostgreSQL match.
        fallback_tsv = plan_for(
            "code",
            "retry policy in main.py",
            embedding="",
            cols={"id", "document", "document_tsv", "created_at", "project"},
            metadata={"project": "alpha"},
        )
        self.assertEqual(fallback_tsv.lexical_params[0], "'main.py' | retry:* | policy:*")
        self.assertEqual(fallback_tsv.lexical_params[1], "'main.py'")
        self.assertEqual(fallback_tsv.lexical_params[2], "alpha")
        self.assertNotIn("TRUE AS _exact_name", fallback_tsv.lexical_query)
        self.assertIn("CROSS JOIN to_tsquery('simple', %s) AS exact_q", fallback_tsv.lexical_query)
        self.assertIn("(t.document_tsv @@ exact_q) AS _exact_name", fallback_tsv.lexical_query)
        self.assertIn("ORDER BY _exact_name DESC, lexical_rank DESC", fallback_tsv.lexical_query)

        fallback_inline = plan_for(
            "code",
            "retry policy in main.py",
            embedding="",
            cols={"id", "document", "created_at", "project"},
            metadata={"project": "alpha"},
        )
        self.assertEqual(fallback_inline.lexical_params[0], "'main.py' | retry:* | policy:*")
        self.assertEqual(fallback_inline.lexical_params[1], "'main.py'")
        self.assertEqual(fallback_inline.lexical_params[2], "alpha")
        self.assertEqual(fallback_inline.lexical_params[3], "'main.py' | retry:* | policy:*")
        self.assertNotIn("TRUE AS _exact_name", fallback_inline.lexical_query)
        self.assertIn("@@ to_tsquery('simple', %s)) AS _exact_name", fallback_inline.lexical_query)
        self.assertIn("ORDER BY _exact_name DESC, lexical_rank DESC", fallback_inline.lexical_query)

        # Identifier-only fallback without extra terms keeps identifier_tsquery and TRUE AS _exact_name.
        id_only_fallback = plan_for(
            "code",
            "where is user_auth_token",
            embedding="",
            cols={"id", "document", "document_tsv", "created_at"},
        )
        self.assertEqual(id_only_fallback.lexical_params[0], "'user_auth_token'")
        self.assertIn("TRUE AS _exact_name", id_only_fallback.lexical_query)

    def test_build_lexical_tsquery_splits_snake_case(self):
        self.assertEqual(
            main.build_lexical_tsquery("user_auth_token café_menu"),
            "user:* | auth:* | token:* | café:* | menu:*",
        )

    def test_build_lexical_tsquery_strips_tsquery_operators_and_punctuation(self):
        self.assertEqual(
            main.build_lexical_tsquery("café & !東京 | (привет:* <-> 'secret')"),
            "café:* | 東京:* | привет:* | secret:*",
        )
        self.assertEqual(
            main.build_lexical_tsquery("& | ! ( ) : * ' <->"),
            "",
        )

    def test_search_category_rolls_back_savepoint_on_tsquery_syntax_error(self):
        cur = _SyntaxErrorFakeCursor(
            vector_rows=[{"id": 42, "created_at": None, "distance": 0.15, "lexical_rank": 0.0}],
        )
        diag = {}
        with mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)):
            results = main.search_category(
                cur,
                "agent",
                "café 東京",
                "[0.1,0.2]",
                5,
                None,
                explain=True,
                diagnostics=diag,
            )

        self.assertFalse(diag["lexical_timed_out"])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], 42)
        self.assertEqual(results[0]["explanation"]["matched_via"], "vector")
        self.assertTrue(any("SAVEPOINT lexical_search" == sql for sql, _ in cur.executed))
        self.assertTrue(any("ROLLBACK TO SAVEPOINT lexical_search" == sql for sql, _ in cur.executed))
        self.assertTrue(any("RELEASE SAVEPOINT lexical_search" == sql for sql, _ in cur.executed))

    def test_search_category_uses_stored_document_tsv_without_inline_to_tsvector(self):
        class _RecordingCursor:
            def __init__(self):
                self.executed = []
                self._last_rows = []

            def execute(self, sql, params=None):
                self.executed.append((sql, params))
                if "ORDER BY embedding" in sql:
                    self._last_rows = [{"id": 1, "created_at": None, "distance": 0.2, "lexical_rank": 0.0}]
                elif "ts_rank_cd" in sql:
                    self._last_rows = [{"id": 2, "created_at": None, "distance": None, "lexical_rank": 0.75}]
                else:
                    self._last_rows = []

            def fetchall(self):
                return list(self._last_rows)

        cur = _RecordingCursor()
        with mock.patch.object(
            main,
            "table_search_metadata",
            return_value=({"id", "document", "document_tsv", "project"}, True),
        ):
            results = main.search_category(
                cur,
                "agent",
                "postgres index tuning",
                "[0.1,0.2]",
                5,
                {"project": "alpha"},
            )

        lexical_calls = [(sql, params) for sql, params in cur.executed if "ts_rank_cd" in sql]
        self.assertEqual(len(lexical_calls), 1)
        lexical_sql, lexical_params = lexical_calls[0]
        self.assertNotIn("to_tsvector(", lexical_sql)
        self.assertIn("CROSS JOIN to_tsquery('simple', %s) AS q", lexical_sql)
        self.assertIn("ts_rank_cd(t.document_tsv, q) AS lexical_rank", lexical_sql)
        self.assertIn("AND t.document_tsv @@ q", lexical_sql)
        self.assertEqual(lexical_params[0], "postgres:* | index:* | tuning:*")
        self.assertEqual(lexical_params[1], "alpha")
        self.assertEqual(len(lexical_params), 3)
        self.assertEqual({row["id"] for row in results}, {1, 2})

    def test_search_category_falls_back_to_inline_to_tsvector_when_document_tsv_absent(self):
        class _RecordingCursor:
            def __init__(self):
                self.executed = []
                self._last_rows = []

            def execute(self, sql, params=None):
                self.executed.append((sql, params))
                if "ORDER BY embedding" in sql:
                    self._last_rows = []
                elif "ts_rank_cd" in sql:
                    self._last_rows = [{"id": 7, "created_at": None, "distance": None, "lexical_rank": 0.5}]
                else:
                    self._last_rows = []

            def fetchall(self):
                return list(self._last_rows)

        cur = _RecordingCursor()
        with mock.patch.object(main, "table_search_metadata", return_value=({"id", "document"}, True)):
            results = main.search_category(
                cur,
                "agent",
                "postgres index",
                "[0.1,0.2]",
                5,
                None,
            )

        lexical_calls = [(sql, params) for sql, params in cur.executed if "ts_rank_cd" in sql]
        self.assertEqual(len(lexical_calls), 1)
        lexical_sql, lexical_params = lexical_calls[0]
        self.assertIn("to_tsvector('simple', left(coalesce(document, ''),", lexical_sql)
        self.assertNotIn("t.document_tsv", lexical_sql)
        self.assertEqual(lexical_params[0], "postgres:* | index:*")
        self.assertEqual(lexical_params[1], "postgres:* | index:*")
        self.assertEqual(len(lexical_params), 3)
        self.assertEqual([row["id"] for row in results], [7])

    def test_document_tsv_excluded_from_metadata_projection_safe_key_and_filters(self):
        self.assertIn("document_tsv", main.DISALLOWED_FILTER_KEYS)
        self.assertIsNone(main.safe_metadata_key("document_tsv"))
        self.assertIsNone(main.safe_metadata_key("DOCUMENT_TSV"))

        projection = main.metadata_projection_for_columns(
            {"id", "document", "document_tsv", "embedding", "project", "source"},
            alias="t",
        )
        self.assertNotIn("document_tsv", projection)
        self.assertIn("project", projection)
        self.assertIn("source", projection)

        with self.assertRaises(ValueError):
            main.build_metadata_where(
                {"document_tsv": "foo"},
                None,
                {"id", "document", "document_tsv", "project"},
            )
        with self.assertRaises(ValueError):
            main.build_metadata_where(
                None,
                [main.FilterCriteria(key="document_tsv", op="=", value="foo")],
                {"id", "document", "document_tsv", "project"},
            )

    def test_table_search_metadata_selects_index_based_on_document_tsv_presence(self):
        class _MetaCursor:
            def __init__(self, columns, ready):
                self.columns = list(columns)
                self.ready = ready
                self.checked_indexes = []
                self._one = None
                self._all = []

            def execute(self, sql, params=None):
                if "SELECT to_regclass" in sql:
                    self._one = {"table_ref": "memory_agent"}
                elif "FROM information_schema.columns" in sql:
                    self._all = [{"column_name": c} for c in self.columns]
                elif "FROM pg_index" in sql:
                    self.checked_indexes.append(params[0])
                    self._one = {"ready": self.ready}

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._all)

        with main.schema_cache_lock:
            main.schema_cache.clear()
        cur_with_col = _MetaCursor(["id", "document", "document_tsv"], ready=True)
        cols, ready = main.table_search_metadata(cur_with_col, "memory_agent")
        self.assertEqual(cur_with_col.checked_indexes, ["memory_agent_document_tsv_gin_idx"])
        self.assertIn("document_tsv", cols)
        self.assertTrue(ready)

        with main.schema_cache_lock:
            main.schema_cache.clear()
        cur_without_col = _MetaCursor(["id", "document"], ready=True)
        cols, ready = main.table_search_metadata(cur_without_col, "memory_agent")
        self.assertEqual(cur_without_col.checked_indexes, ["memory_agent_document_50k_simple_tsv_idx"])
        self.assertNotIn("document_tsv", cols)
        self.assertTrue(ready)

    def test_ensure_table_includes_generated_document_tsv_for_lexical_categories_only(self):
        class _TableCursor:
            def __init__(self):
                self.executed = []

            def execute(self, sql, params=None):
                self.executed.append((sql, params))

            def fetchone(self):
                return None

            def fetchall(self):
                return [{"column_name": c} for c in (set(main.BASE_TABLE_COLUMNS) | set(main.CONTROL_COLUMNS.keys()))]

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        with main.schema_cache_lock:
            main.schema_cache.clear()
        cur_lexical = _TableCursor()
        conn_lexical = mock.MagicMock()
        conn_lexical.cursor.return_value = cur_lexical
        main._ensure_table(conn_lexical, "agent", {})
        create_sql = next(sql for sql, _ in cur_lexical.executed if "CREATE TABLE IF NOT EXISTS" in sql)
        self.assertIn("document_tsv tsvector GENERATED ALWAYS AS", create_sql)
        self.assertIn("STORED", create_sql)

        with main.schema_cache_lock:
            main.schema_cache.clear()
        cur_non_lexical = _TableCursor()
        conn_non_lexical = mock.MagicMock()
        conn_non_lexical.cursor.return_value = cur_non_lexical
        with mock.patch.object(main, "LEXICAL_INDEX_CATEGORIES", set()):
            main._ensure_table(conn_non_lexical, "agent", {})
        create_sql_non_lexical = next(
            sql for sql, _ in cur_non_lexical.executed if "CREATE TABLE IF NOT EXISTS" in sql
        )
        self.assertNotIn("document_tsv", create_sql_non_lexical)

    def test_partial_migration_falls_back_to_legacy_expression_index_until_tsv_gin_ready(self):
        class _PartialMigrationCursor:
            def __init__(self, index_ready_map):
                self.index_ready_map = dict(index_ready_map)
                self.executed = []
                self._one = None
                self._all = []

            def execute(self, sql, params=None):
                self.executed.append((sql, params))
                if "SELECT to_regclass" in sql:
                    self._one = {"table_ref": "memory_agent"}
                elif "FROM information_schema.columns" in sql:
                    self._all = [
                        {"column_name": "id"},
                        {"column_name": "document"},
                        {"column_name": "document_tsv"},
                    ]
                elif "FROM pg_index" in sql:
                    ready = self.index_ready_map.get(params[0])
                    self._one = None if ready is None else {"ready": ready}
                elif "ORDER BY embedding" in sql:
                    self._all = []
                elif "ts_rank_cd" in sql:
                    self._all = [{"id": 11, "created_at": None, "distance": None, "lexical_rank": 0.6}]
                else:
                    self._all = []

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._all)

        # Partial migration state: document_tsv column exists, its GIN index is invalid (or missing),
        # while the legacy expression index is still valid.
        main._invalidate_schema_cache("memory_agent")
        cur = _PartialMigrationCursor(
            {
                "memory_agent_document_tsv_gin_idx": False,
                "memory_agent_document_50k_simple_tsv_idx": True,
            }
        )
        results = main.search_category(cur, "agent", "postgres index", "[0.1,0.2]", 5, None)
        self.assertEqual([r["id"] for r in results], [11])
        lexical_calls = [sql for sql, _ in cur.executed if "ts_rank_cd" in sql]
        self.assertEqual(len(lexical_calls), 1)
        self.assertIn("to_tsvector('simple', left(coalesce(document, ''),", lexical_calls[0])
        self.assertNotIn("t.document_tsv", lexical_calls[0])

        # Once the new GIN index finishes building, subsequent searches automatically switch
        # to t.document_tsv without requiring a manual restart.
        cur.index_ready_map["memory_agent_document_tsv_gin_idx"] = True
        cur.executed.clear()
        results_after = main.search_category(cur, "agent", "postgres index", "[0.1,0.2]", 5, None)
        self.assertEqual([r["id"] for r in results_after], [11])
        lexical_calls_after = [sql for sql, _ in cur.executed if "ts_rank_cd" in sql]
        self.assertEqual(len(lexical_calls_after), 1)
        self.assertNotIn("to_tsvector(", lexical_calls_after[0])
        self.assertIn("t.document_tsv @@ q", lexical_calls_after[0])

    def test_partial_migration_skips_lexical_when_neither_index_is_ready(self):
        class _NoIndexCursor:
            def __init__(self):
                self.executed = []
                self._one = None
                self._all = []

            def execute(self, sql, params=None):
                self.executed.append((sql, params))
                if "SELECT to_regclass" in sql:
                    self._one = {"table_ref": "memory_agent"}
                elif "FROM information_schema.columns" in sql:
                    self._all = [
                        {"column_name": "id"},
                        {"column_name": "document"},
                        {"column_name": "document_tsv"},
                    ]
                elif "FROM pg_index" in sql:
                    self._one = {"ready": False}
                elif "ORDER BY embedding" in sql:
                    self._all = [{"id": 3, "created_at": None, "distance": 0.1, "lexical_rank": 0.0}]
                else:
                    self._all = []

            def fetchone(self):
                return self._one

            def fetchall(self):
                return list(self._all)

        main._invalidate_schema_cache("memory_agent")
        cur = _NoIndexCursor()
        results = main.search_category(cur, "agent", "postgres index", "[0.1,0.2]", 5, None)
        self.assertEqual([r["id"] for r in results], [3])
        self.assertFalse(any("ts_rank_cd" in sql for sql, _ in cur.executed))

    def test_prepare_category_search_plan_enables_lexical_for_short_technical_queries(self):
        import contextlib

        class _PlanCursor:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        class _PlanConn:
            def cursor(self):
                return _PlanCursor()

        short_queries = ["go db", "ci/cd", "s3 ip", "pr 42", "v2 db", "ai ml"]
        with (
            mock.patch.object(
                main, "get_db_connection", side_effect=lambda: contextlib.nullcontext(_PlanConn())
            ),
            mock.patch.object(
                main,
                "table_search_metadata",
                return_value=({"id", "document", "document_tsv"}, True),
            ),
        ):
            for query in short_queries:
                with self.subTest(query=query):
                    plan = main._prepare_category_search_plan(
                        category="agent",
                        query_text=query,
                        emb_str="",
                        limit=5,
                        metadata=None,
                        filters=None,
                    )
                    self.assertFalse(plan.empty)
                    self.assertTrue(plan.run_lexical)
                    self.assertIsNotNone(plan.lexical_query)
                    self.assertEqual(plan.lexical_params[0], main.build_lexical_tsquery(query))

            stop_plan = main._prepare_category_search_plan(
                category="agent",
                query_text="is it in to of",
                emb_str="",
                limit=5,
                metadata=None,
                filters=None,
            )
            self.assertFalse(stop_plan.run_lexical)

    def test_lexical_fallback_single_and_multi_return_rows_for_short_technical_queries(self):
        import contextlib
        import time

        executed: list[tuple[str, object]] = []

        class _FallbackCursor:
            def __init__(self):
                self._rows = []

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def execute(self, sql, params=None):
                executed.append((sql, params))
                if "ts_rank_cd" in sql:
                    self._rows = [
                        {"id": 101, "created_at": None, "distance": None, "lexical_rank": 0.75}
                    ]
                else:
                    self._rows = []

            def fetchall(self):
                return list(self._rows)

        class _FallbackConn:
            def cursor(self):
                return _FallbackCursor()

        def fake_hydrate(candidates, cur=None, document_max_chars=None, **kwargs):
            for cand in candidates:
                cand.pop("created_at", None)
                cand["document"] = "Go db connection pool settings for ci/cd deploys."
                cand["metadata"] = {}
            return candidates

        with (
            mock.patch.object(
                main, "get_db_connection", side_effect=lambda: contextlib.nullcontext(_FallbackConn())
            ),
            mock.patch.object(
                main,
                "table_search_metadata",
                return_value=({"id", "document", "document_tsv"}, True),
            ),
            mock.patch.object(main, "hydrate_candidates", side_effect=fake_hydrate),
        ):
            single_diag: dict = {}
            single_query = main.SearchQuery(query="go db", category="agent", limit=5)
            single_results = main._lexical_fallback_single(
                single_query, result_limit=5, fetch_limit=5, search_diag=single_diag
            )
            self.assertEqual([row["id"] for row in single_results], [101])
            single_lex_calls = [(sql, params) for sql, params in executed if "ts_rank_cd" in sql]
            self.assertEqual(len(single_lex_calls), 1)
            self.assertEqual(single_lex_calls[0][1][0], "go | db")

            executed.clear()
            multi_query = main.MultiSearchQuery(query="ci/cd", categories=["agent", "code"], limit=5)
            combined, failed, completed, lex_timed_out, budget_timed_out = main._lexical_fallback_multi(
                multi_query,
                categories=["agent", "code"],
                result_limit=5,
                per_category_limit=5,
                deadline=time.monotonic() + 5.0,
            )
            self.assertEqual(failed, set())
            self.assertEqual(completed, {"agent", "code"})
            self.assertFalse(lex_timed_out)
            self.assertFalse(budget_timed_out)
            self.assertEqual(len(combined), 2)
            self.assertEqual({row["category"] for row in combined}, {"agent", "code"})
            multi_lex_calls = [(sql, params) for sql, params in executed if "ts_rank_cd" in sql]
            self.assertEqual(len(multi_lex_calls), 2)
            # Plain slash pairs like ci/cd use normal lexical terms in both agent and code search.
            self.assertEqual([params[0] for _, params in multi_lex_calls], ["ci | cd", "ci | cd"])

    def test_parse_lexical_index_categories_defaults_to_allowed_and_respects_override(self):
        allowed = {"agent", "notes"}
        for raw in (None, "", "   ", "\t\n"):
            with self.subTest(raw=raw):
                self.assertEqual(main._parse_lexical_index_categories(raw, allowed), allowed)

        self.assertEqual(
            main._parse_lexical_index_categories("agent, notes ", allowed),
            {"agent", "notes"},
        )
        self.assertEqual(
            main._parse_lexical_index_categories("agent", allowed),
            {"agent"},
        )

    def test_custom_category_ensure_table_vector_indexes_and_search_plan(self):
        class _CustomTableCursor:
            def __init__(self):
                self.executed = []

            def execute(self, sql, params=None):
                self.executed.append((sql, params))

            def fetchall(self):
                return [
                    {"column_name": c}
                    for c in (set(main.BASE_TABLE_COLUMNS) | set(main.CONTROL_COLUMNS.keys()))
                ]

            def fetchone(self):
                return None

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        allowed = {"agent", "notes"}
        derived_lexical = main._parse_lexical_index_categories("", allowed)
        explicit_override = main._parse_lexical_index_categories("agent", allowed)

        # 1. _ensure_table includes document_tsv for custom category by default
        with main.schema_cache_lock:
            main.schema_cache.clear()
        cur_default = _CustomTableCursor()
        conn_default = mock.MagicMock()
        conn_default.cursor.return_value = cur_default
        with (
            mock.patch.object(main, "ALLOWED_CATEGORIES", allowed),
            mock.patch.object(main, "LEXICAL_INDEX_CATEGORIES", derived_lexical),
        ):
            main._ensure_table(conn_default, "notes", {})
        create_sql = next(sql for sql, _ in cur_default.executed if "CREATE TABLE IF NOT EXISTS" in sql)
        self.assertIn("memory_notes", create_sql)
        self.assertIn("document_tsv tsvector GENERATED ALWAYS AS", create_sql)
        self.assertIn("STORED", create_sql)

        # Explicit override excluding "notes" omits document_tsv
        with main.schema_cache_lock:
            main.schema_cache.clear()
        cur_override = _CustomTableCursor()
        conn_override = mock.MagicMock()
        conn_override.cursor.return_value = cur_override
        with (
            mock.patch.object(main, "ALLOWED_CATEGORIES", allowed),
            mock.patch.object(main, "LEXICAL_INDEX_CATEGORIES", explicit_override),
        ):
            main._ensure_table(conn_override, "notes", {})
        create_sql_override = next(
            sql for sql, _ in cur_override.executed if "CREATE TABLE IF NOT EXISTS" in sql
        )
        self.assertNotIn("document_tsv", create_sql_override)

        # 2. ensure_vector_indexes creates GIN index for custom category (with or without document_tsv)
        def run_bootstrap(cols, lexical_categories):
            executed = []

            class _BootstrapCursor:
                def __init__(self):
                    self._one = None
                    self._all = []

                def execute(self, sql, params=None):
                    executed.append((sql, params))
                    normalized = " ".join(sql.split())
                    if "SELECT to_regclass(%s)" in normalized and params:
                        rel = params[0].split(".", 1)[-1]
                        self._one = {"to_regclass": rel if rel == "memory_notes" else None}
                    elif "FROM information_schema.columns" in normalized:
                        self._all = [{"column_name": c} for c in sorted(cols)]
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

            conn = mock.MagicMock()
            conn.cursor.return_value = _BootstrapCursor()
            with main.schema_cache_lock:
                main.schema_cache.clear()
            with (
                mock.patch.object(main, "ALLOWED_CATEGORIES", {"notes"}),
                mock.patch.object(main, "LEXICAL_INDEX_CATEGORIES", lexical_categories),
                mock.patch.object(main, "get_db_connection") as db,
            ):
                db.return_value.__enter__.return_value = conn
                main.ensure_vector_indexes()
            with main.schema_cache_lock:
                main.schema_cache.clear()
            return [sql for sql, _ in executed]

        sql_with_tsv = run_bootstrap({"id", "document", "document_tsv"}, derived_lexical)
        self.assertTrue(
            any("CREATE INDEX CONCURRENTLY memory_notes_document_tsv_gin_idx" in sql for sql in sql_with_tsv)
        )

        sql_without_tsv = run_bootstrap({"id", "document"}, derived_lexical)
        self.assertTrue(
            any("CREATE INDEX CONCURRENTLY memory_notes_document_50k_simple_tsv_idx" in sql for sql in sql_without_tsv)
        )

        sql_excluded = run_bootstrap({"id", "document", "document_tsv"}, explicit_override)
        self.assertFalse(any("memory_notes_document_tsv_gin_idx" in sql for sql in sql_excluded))
        self.assertFalse(any("memory_notes_document_50k_simple_tsv_idx" in sql for sql in sql_excluded))

        # 3. _build_category_search_plan enables run_lexical for custom category when lexical_ready=True
        plan = main._build_category_search_plan(
            "notes",
            "memory_notes",
            {"id", "document", "created_at", "document_tsv"},
            True,
            "deployment checklist",
            "[0.1,0.2]",
            5,
            None,
        )
        self.assertTrue(plan.run_lexical)
        self.assertIsNotNone(plan.lexical_query)

    def test_iter_lexical_tokens_matches_char_loop_reference(self):
        def reference_iter_lexical_tokens(text: str) -> list[str]:
            tokens: list[str] = []
            start = None
            for idx, ch in enumerate(text):
                if ch.isalnum():
                    if start is None:
                        start = idx
                elif start is not None:
                    tokens.append(text[start:idx])
                    start = None
            if start is not None:
                tokens.append(text[start:])
            return tokens

        samples = [
            "",
            "   \t\n  ",
            "___",
            "hello world 123",
            "snake_case_identifier __dunder__ foo_bar_42",
            "a.b/c-d:e;f,g!h?i(j)[k]{l}<m>n@o#p$q%r^s&t*u+v=w~x`y|z",
            "Café naïve résumé Straße",
            "cafe\u0301 re\u0301sume\u0301",
            "東京 データベース_検索 ２０２６",
            "Привет, мир! аутентификация_v2",
            "مرحبا بالعالم ١٢٣",
            "emoji🚀test🔥_123—dash…ellipsis",
            "REFLECTION_WORKER_PLAYBOOK v2.1 (2026-12-21)",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertEqual(
                    list(main._iter_lexical_tokens(sample)),
                    reference_iter_lexical_tokens(sample),
                )


if __name__ == "__main__":
    unittest.main()
