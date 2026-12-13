import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ENRICHER_PATH = Path(__file__).with_name("enrich_memory.py")
spec = importlib.util.spec_from_file_location("enricher_under_test", ENRICHER_PATH)
enricher = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = enricher
spec.loader.exec_module(enricher)


def _mock_response(memories, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = {"success": True, "memories": memories}
    return resp


class GetPendingMemoriesTests(unittest.TestCase):
    def _base_settings(self, **overrides):
        settings = {
            "enrich_categories": ["emails"],
            "batch_size": 3,
            "email_strategy": "small_only",
            "email_max_chars": 8000,
            "email_require_no_attachments": True,
        }
        settings.update(overrides)
        return settings

    def test_sends_strategy_params_and_before_id_without_offset(self):
        claim_calls = []
        release_calls = []

        def fake_post(url, json=None, timeout=15):
            payload = dict(json or {})
            if url.endswith("/enrichment/release"):
                release_calls.append((url, payload))
                return _mock_response([])
            claim_calls.append((url, payload))
            if len(claim_calls) == 1:
                return _mock_response(
                    [
                        {"id": 300, "document": "short 1", "metadata": {}},
                        {"id": 250, "document": "short 2", "metadata": {}},
                        {"id": 200, "document": "x" * 9000, "metadata": {}},  # filtered locally & released
                    ]
                )
            return _mock_response(
                [
                    {"id": 150, "document": "short 3", "metadata": {}},
                ]
            )

        with patch.object(enricher.memory_session, "post", side_effect=fake_post):
            result = enricher.get_pending_memories(self._base_settings(batch_size=3))

        self.assertEqual([item["id"] for item in result], [300, 250, 150])
        self.assertEqual(len(claim_calls), 2)
        self.assertEqual(len(release_calls), 1)
        self.assertEqual(release_calls[0][1]["ids"], ["200"])
        self.assertFalse(release_calls[0][1]["retry"])

        url1, payload1 = claim_calls[0]
        self.assertTrue(url1.endswith("/enrichment/claim"))
        self.assertEqual(payload1["category"], "emails")
        self.assertNotIn("offset", payload1)
        self.assertNotIn("before_id", payload1)
        self.assertEqual(payload1["limit"], 3)
        self.assertFalse(payload1["include_inactive"])
        self.assertEqual(payload1["email_strategy"], "small_only")
        self.assertEqual(payload1["email_max_chars"], 8000)
        self.assertTrue(payload1["email_require_no_attachments"])

        _, payload2 = claim_calls[1]
        self.assertNotIn("offset", payload2)
        self.assertEqual(payload2["before_id"], 200)
        self.assertEqual(payload2["limit"], 1)
        self.assertEqual(payload2["email_strategy"], "small_only")

    def test_terminates_cleanly_when_page_has_fewer_than_page_size_items(self):
        calls = []

        def fake_post(url, json=None, timeout=15):
            calls.append(dict(json or {}))
            return _mock_response(
                [
                    {"id": 12, "document": "short 1", "metadata": {}},
                    {"id": 11, "document": "short 2", "metadata": {}},
                ]
            )

        with patch.object(enricher.memory_session, "post", side_effect=fake_post):
            result = enricher.get_pending_memories(self._base_settings(batch_size=5))

        self.assertEqual([item["id"] for item in result], [12, 11])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("offset", calls[0])

    def test_terminates_when_before_id_stops_advancing(self):
        claim_calls = []

        def fake_post(url, json=None, timeout=15):
            if url.endswith("/enrichment/release"):
                return _mock_response([])
            claim_calls.append(dict(json or {}))
            # Return full page of non-matching items whose min id never decreases after page 1
            return _mock_response(
                [
                    {"id": 100, "document": "x" * 9000, "metadata": {}},
                    {"id": 100, "document": "x" * 9000, "metadata": {}},
                ]
            )

        with patch.object(enricher.memory_session, "post", side_effect=fake_post):
            result = enricher.get_pending_memories(self._base_settings(batch_size=2))

        self.assertEqual(result, [])
        self.assertEqual(len(claim_calls), 2)
        self.assertNotIn("before_id", claim_calls[0])
        self.assertEqual(claim_calls[1]["before_id"], 100)

    def test_non_email_category_uses_keyset_pagination_without_email_params(self):
        calls = []

        def fake_post(url, json=None, timeout=15):
            calls.append((url, dict(json or {})))
            if len(calls) == 1:
                return _mock_response(
                    [
                        {"id": 50, "document": "note 1", "metadata": {}},
                        {"id": 49, "document": "note 2", "metadata": {}},
                    ]
                )
            return _mock_response([])

        with patch.object(enricher.memory_session, "post", side_effect=fake_post):
            result = enricher.get_pending_memories(
                self._base_settings(enrich_categories=["obsidian"], batch_size=2)
            )

        self.assertEqual([item["id"] for item in result], [50, 49])
        self.assertEqual(len(calls), 1)
        _, payload = calls[0]
        self.assertEqual(payload["category"], "obsidian")
        self.assertNotIn("offset", payload)
        self.assertNotIn("email_strategy", payload)
        self.assertNotIn("email_max_chars", payload)
        self.assertNotIn("email_require_no_attachments", payload)


class BacklogRegressionTests(unittest.TestCase):
    def test_backlog_of_500_large_emails_followed_by_10_small_emails(self):
        # Seed 500 large emails (ids 510..11) ahead of 10 small emails (ids 10..1) in id DESC order.
        rows = [
            {"id": i, "document": "L" * 12000, "metadata": {"needs_enrichment": "true"}}
            for i in range(510, 10, -1)
        ] + [
            {"id": i, "document": f"Small email #{i}", "metadata": {"needs_enrichment": "true"}}
            for i in range(10, 0, -1)
        ]

        recorded_payloads = []

        def simulated_server_post(url, json=None, timeout=15):
            p = dict(json or {})
            if url.endswith("/enrichment/release"):
                return _mock_response([])
            recorded_payloads.append(p)
            limit = int(p.get("limit", 50))
            before_id = int(p["before_id"]) if "before_id" in p else None
            strategy = p.get("email_strategy")
            max_chars = int(p.get("email_max_chars", 1500))
            require_no_attachments = bool(p.get("email_require_no_attachments", True))

            filtered = []
            for row in rows:
                if before_id is not None and row["id"] >= before_id:
                    continue
                if strategy is not None:
                    server_settings = {
                        "email_strategy": strategy,
                        "email_max_chars": max_chars,
                        "email_require_no_attachments": require_no_attachments,
                    }
                    if not enricher.email_matches_strategy(row["document"], row["metadata"], server_settings):
                        continue
                filtered.append(row)
                if len(filtered) >= limit:
                    break
            return _mock_response(filtered)

        settings = {
            "enrich_categories": ["emails"],
            "batch_size": 50,
            "email_strategy": "small_only",
            "email_max_chars": 8000,
            "email_require_no_attachments": True,
        }

        with patch.object(enricher.memory_session, "post", side_effect=simulated_server_post):
            pending = enricher.get_pending_memories(settings)

        self.assertEqual([item["id"] for item in pending], list(range(10, 0, -1)))
        self.assertLessEqual(
            len(recorded_payloads),
            2,
            f"Expected at most 2 API requests for 500-large/10-small backlog, got {len(recorded_payloads)}",
        )
        self.assertEqual(len(recorded_payloads), 1)
        for p in recorded_payloads:
            self.assertNotIn("offset", p)
            self.assertEqual(p.get("email_strategy"), "small_only")


if __name__ == "__main__":
    unittest.main()
