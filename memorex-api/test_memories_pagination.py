import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
from psycopg2 import sql as pg_sql
from psycopg2.extras import RealDictCursor


def _render_sql(node) -> str:
    if isinstance(node, str):
        return node
    if isinstance(node, pg_sql.Composed):
        return "".join(_render_sql(part) for part in node)
    if isinstance(node, pg_sql.SQL):
        return node.string
    if isinstance(node, pg_sql.Identifier):
        return ".".join(f'"{part}"' for part in node.strings)
    if isinstance(node, pg_sql.Literal):
        return repr(node.wrapped)
    if isinstance(node, pg_sql.Placeholder):
        return "%s" if node.name is None else f"%({node.name})s"
    return str(node)

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

API_PATH = Path(__file__).with_name("main.py")
api_spec = importlib.util.spec_from_file_location("api_memories_under_test", API_PATH)
api = importlib.util.module_from_spec(api_spec)
sys.modules[api_spec.name] = api
api_spec.loader.exec_module(api)

ENRICHER_PATH = Path(__file__).resolve().parent.parent / "enricher-worker" / "enrich_memory.py"
enricher_spec = importlib.util.spec_from_file_location("enricher_for_parity", ENRICHER_PATH)
enricher = importlib.util.module_from_spec(enricher_spec)
sys.modules[enricher_spec.name] = enricher
enricher_spec.loader.exec_module(enricher)


def _try_pg_connection():
    try:
        conn = psycopg2.connect(
            dbname=os.getenv("TEST_POSTGRES_DB", os.getenv("POSTGRES_DB", "agentmemory")),
            user=os.getenv("TEST_POSTGRES_USER", os.getenv("POSTGRES_USER", "postgres")),
            password=os.getenv("TEST_POSTGRES_PASSWORD", os.getenv("POSTGRES_PASSWORD", "test")),
            host=os.getenv("TEST_POSTGRES_HOST", "127.0.0.1"),
            port=int(os.getenv("TEST_POSTGRES_PORT", "5432")),
            connect_timeout=2,
            cursor_factory=RealDictCursor,
        )
        return conn
    except Exception:
        return None


class GetMemoriesEndpointTests(unittest.TestCase):
    def _mock_db(self, rows=None):
        cursor = MagicMock()
        cursor.fetchone.return_value = {"to_regclass": "memory_emails"}
        cursor.fetchall.return_value = rows if rows is not None else []
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cursor
        return conn, cursor

    def test_before_id_uses_keyset_predicate_without_offset(self):
        conn, cursor = self._mock_db(
            rows=[{"id": 99, "document": "short email", "metadata": {"needs_enrichment": "true"}}]
        )
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "needs_enrichment"}
        ) as cols:
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="emails",
                limit=50,
                offset=200,
                needs_enrichment="true",
                before_id=100,
                token="test",
            )

        self.assertTrue(result["success"])
        self.assertEqual([item["id"] for item in result["memories"]], [99])
        cols.assert_called_once_with(cursor, "memory_emails")

        select_calls = [
            call for call in cursor.execute.call_args_list if 'FROM "memory_emails"' in _render_sql(call.args[0])
        ]
        self.assertEqual(len(select_calls), 1)
        query_sql, params = _render_sql(select_calls[0].args[0]), select_calls[0].args[1]
        self.assertIn("id < %s", query_sql)
        self.assertNotIn("OFFSET", query_sql.upper())
        self.assertIn("ORDER BY t.id DESC LIMIT %s", query_sql)
        self.assertEqual(params, ["true", 100, 50])

    def test_without_before_id_preserves_offset_pagination(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document"}
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="agent",
                limit=25,
                offset=50,
                token="test",
            )

        self.assertTrue(result["success"])
        select_calls = [
            call for call in cursor.execute.call_args_list if 'FROM "memory_agent"' in _render_sql(call.args[0])
        ]
        self.assertEqual(len(select_calls), 1)
        query_sql, params = _render_sql(select_calls[0].args[0]), select_calls[0].args[1]
        self.assertNotIn("id < %s", query_sql)
        self.assertIn("LIMIT %s OFFSET %s", query_sql)
        self.assertEqual(params, [25, 50])

    def test_uses_existing_columns_instead_of_information_schema_query(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "needs_enrichment"}
        ) as cols:
            db.return_value.__enter__.return_value = conn
            api.get_memories_endpoint(
                category="emails",
                limit=10,
                needs_enrichment="true",
                token="test",
            )

        cols.assert_called_once_with(cursor, "memory_emails")
        executed_sql = [_render_sql(call.args[0]) for call in cursor.execute.call_args_list]
        self.assertFalse(any("information_schema.columns" in stmt for stmt in executed_sql))

    def test_email_strategy_off_returns_empty_without_querying_db(self):
        with patch.object(api, "get_db_connection") as db:
            for raw_strategy in ("off", "OFF", " off "):
                with self.subTest(strategy=raw_strategy):
                    result = api.get_memories_endpoint(
                        category="emails",
                        limit=50,
                        needs_enrichment="true",
                        email_strategy=raw_strategy,
                        token="test",
                    )
                    self.assertEqual(result, {"success": True, "memories": []})
        db.assert_not_called()

    def test_email_strategy_ignored_for_non_email_category(self):
        conn, cursor = self._mock_db(rows=[])
        with patch.object(api, "get_db_connection") as db, patch.object(
            api, "existing_columns", return_value={"id", "document", "needs_enrichment"}
        ):
            db.return_value.__enter__.return_value = conn
            result = api.get_memories_endpoint(
                category="obsidian",
                limit=10,
                email_strategy="off",
                token="test",
            )
        self.assertTrue(result["success"])
        db.assert_called_once()
        select_calls = [
            call for call in cursor.execute.call_args_list if 'FROM "memory_obsidian"' in _render_sql(call.args[0])
        ]
        self.assertEqual(len(select_calls), 1)
        self.assertNotIn("LATERAL", _render_sql(select_calls[0].args[0]))

    def test_small_only_and_unknown_strategy_sql_binding(self):
        join_sql, clauses, vals = api.build_email_strategy_sql(
            "small_only", email_max_chars=8000, email_require_no_attachments=True
        )
        self.assertIn("CROSS JOIN LATERAL", join_sql)
        self.assertIn("stripped.body <> ''", clauses)
        self.assertIn("CHAR_LENGTH(stripped.body) <= %s", clauses)
        self.assertEqual(vals, [8000])

        _, unknown_clauses, unknown_vals = api.build_email_strategy_sql(
            "unexpected_mode", email_max_chars=8000, email_require_no_attachments=True
        )
        self.assertEqual(unknown_clauses, ["stripped.body <> ''"])
        self.assertEqual(unknown_vals, [])


class EmailStrategySqlParityTests(unittest.TestCase):
    MAX_CHARS = 100

    @classmethod
    def _build_fixtures(cls) -> list[tuple[str, str]]:
        m = cls.MAX_CHARS
        return [
            ("empty", ""),
            ("whitespace_only", "   \n\t\r  "),
            ("short_normal", "Hello team, quick update on the deployment."),
            ("starts_and_ends_with_v", "\x0bvery valid email ending in v\x0b"),
            ("exact_boundary", "a" * m),
            ("over_boundary_by_one", "a" * (m + 1)),
            ("short_with_leading_trailing_ws", f"  \n\t {'b' * m} \r\n "),
            ("short_with_attachments_lower", "Please review. attachments: report.pdf"),
            ("short_with_attachments_upper", "Please review. ATTACHMENTS: report.pdf"),
            ("short_with_attachment_content_mixed", "See below.\nAttachment Content: invoice #42"),
            ("long_with_attachments", ("x" * (m + 20)) + "\nAttachments: deck.pptx"),
            ("long_without_attachments", "y" * (m + 50)),
            ("enrichment_prefix_short_body", "Enrichment:\nSummary: old\n\nShort original email."),
            ("enrichment_prefix_long_body", "Enrichment:\nSummary: old\n\n" + ("z" * (m + 10))),
            ("enrichment_prefix_no_separator", "Enrichment:\nSummary: orphaned without blank line"),
            ("enrichment_prefix_blank_body", "Enrichment:\nSummary: old\n\n   \n\t  "),
            (
                "enrichment_prefix_attachment_only_in_header",
                "Enrichment:\nAttachments: mentioned in header\n\nClean short body.",
            ),
            (
                "summary_with_newline_prefix_short",
                "Header line\nSummary: prior summary\n\nActual short body",
            ),
            (
                "summary_with_body_prefix_short",
                "Body: something Summary: prior summary\n\nActual short body",
            ),
            (
                "summary_with_subject_prefix_long",
                "Subject: Re: Hi Summary: prior summary\n\n" + ("w" * (m + 5)),
            ),
            (
                "summary_without_valid_prefix_kept",
                "Plain intro Summary: not stripped\n\n" + ("k" * (m + 5)),
            ),
            (
                "summary_at_index_zero_kept",
                "Summary: starts at zero\n\nShort tail",
            ),
            (
                "summary_at_index_1999_stripped",
                "Subject: " + ("p" * (1999 - len("Subject: "))) + "Summary: edge\n\nShort stripped",
            ),
            (
                "summary_at_index_2000_not_stripped",
                "Subject: " + ("p" * (2000 - len("Subject: "))) + "Summary: edge\n\nShort tail",
            ),
            (
                "summary_without_double_newline_kept",
                "Subject: Re: Hi\nSummary: no blank line after this",
            ),
            (
                "enrichment_precedes_summary_no_separator",
                "Enrichment:\nSubject: Hi\nSummary: no blank line",
            ),
            (
                "summary_with_attachment_after_strip",
                "Subject: Hi\nSummary: old\n\nBody text\nAttachments: spec.pdf",
            ),
        ]

    def test_sql_predicate_matches_python_email_matches_strategy(self):
        conn = _try_pg_connection()
        if conn is None:
            self.skipTest("Local PostgreSQL instance not available for SQL parity verification")

        fixtures = self._build_fixtures()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TEMP TABLE memory_emails_parity (
                        id SERIAL PRIMARY KEY,
                        document TEXT NOT NULL,
                        needs_enrichment TEXT DEFAULT 'true'
                    )
                    """
                )
                name_by_id = {}
                for name, doc in fixtures:
                    cur.execute(
                        "INSERT INTO memory_emails_parity (document) VALUES (%s) RETURNING id",
                        (doc,),
                    )
                    row_id = cur.fetchone()["id"]
                    name_by_id[row_id] = (name, doc)

                # First verify stripped body parity directly.
                cur.execute(
                    f"""
                    SELECT t.id, stripped.body
                    FROM memory_emails_parity t
                    {api.EMAIL_STRIPPED_BODY_LATERAL_SQL}
                    ORDER BY t.id
                    """
                )
                for row in cur.fetchall():
                    name, doc = name_by_id[row["id"]]
                    expected_body = enricher.normalize_text(enricher.strip_existing_enrichment(doc))
                    self.assertEqual(
                        row["body"],
                        expected_body,
                        f"Stripped body mismatch on fixture '{name}'",
                    )

                # Now verify match decisions across all strategy modes and attachment flags.
                strategies = ["all", "", "small_only", "large_only", "no_attachments", "off", "unknown"]
                for strategy in strategies:
                    for require_no_attachments in (True, False):
                        with self.subTest(
                            strategy=strategy,
                            require_no_attachments=require_no_attachments,
                        ):
                            join_sql, where_clauses, where_vals = api.build_email_strategy_sql(
                                strategy,
                                email_max_chars=self.MAX_CHARS,
                                email_require_no_attachments=require_no_attachments,
                            )
                            where_sql = f"WHERE {' AND '.join(where_clauses)}"
                            cur.execute(
                                f"""
                                SELECT t.id
                                FROM memory_emails_parity t
                                {join_sql}
                                {where_sql}
                                ORDER BY t.id
                                """,
                                where_vals,
                            )
                            sql_matched_ids = {row["id"] for row in cur.fetchall()}

                            settings = {
                                "email_strategy": strategy,
                                "email_max_chars": self.MAX_CHARS,
                                "email_require_no_attachments": require_no_attachments,
                            }
                            py_matched_ids = {
                                row_id
                                for row_id, (_, doc) in name_by_id.items()
                                if enricher.email_matches_strategy(doc, {}, settings)
                            }

                            self.assertEqual(
                                sql_matched_ids,
                                py_matched_ids,
                                f"Parity mismatch for strategy={strategy!r}, "
                                f"require_no_attachments={require_no_attachments}: "
                                f"sql_only={[name_by_id[i][0] for i in sql_matched_ids - py_matched_ids]}, "
                                f"py_only={[name_by_id[i][0] for i in py_matched_ids - sql_matched_ids]}",
                            )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
