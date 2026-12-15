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
        # Single-character CJK and 2-character ASCII terms are dropped, while 2-char CJK is kept.
        self.assertEqual(
            main.build_lexical_tsquery("本 東京 go to api"),
            "東京:* | api:*",
        )

    def test_build_lexical_tsquery_preserves_russian_cyrillic(self):
        self.assertEqual(
            main.build_lexical_tsquery("Привет мир аутентификация"),
            "привет:* | мир:* | аутентификация:*",
        )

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


if __name__ == "__main__":
    unittest.main()
