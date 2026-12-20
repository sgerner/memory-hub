import asyncio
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
        calls = []

        def fake_get(url, params=None, timeout=15):
            calls.append((url, dict(params or {})))
            if len(calls) == 1:
                return _mock_response(
                    [
                        {"id": 300, "document": "short 1", "metadata": {}},
                        {"id": 250, "document": "short 2", "metadata": {}},
                        {"id": 200, "document": "x" * 9000, "metadata": {}},  # filtered locally
                    ]
                )
            return _mock_response(
                [
                    {"id": 150, "document": "short 3", "metadata": {}},
                ]
            )

        with patch.object(enricher.memory_session, "get", side_effect=fake_get):
            result = enricher.get_pending_memories(self._base_settings(batch_size=3))

        self.assertEqual([item["id"] for item in result], [300, 250, 150])
        self.assertEqual(len(calls), 2)

        url1, params1 = calls[0]
        self.assertTrue(url1.endswith("/memories/emails"))
        self.assertNotIn("offset", params1)
        self.assertNotIn("before_id", params1)
        self.assertEqual(params1["limit"], 3)
        self.assertEqual(params1["needs_enrichment"], "true")
        self.assertEqual(params1["email_strategy"], "small_only")
        self.assertEqual(params1["email_max_chars"], 8000)
        self.assertEqual(params1["email_require_no_attachments"], "true")

        _, params2 = calls[1]
        self.assertNotIn("offset", params2)
        self.assertEqual(params2["before_id"], 200)
        self.assertEqual(params2["email_strategy"], "small_only")

    def test_terminates_cleanly_when_page_has_fewer_than_page_size_items(self):
        calls = []

        def fake_get(url, params=None, timeout=15):
            calls.append(dict(params or {}))
            return _mock_response(
                [
                    {"id": 12, "document": "short 1", "metadata": {}},
                    {"id": 11, "document": "short 2", "metadata": {}},
                ]
            )

        with patch.object(enricher.memory_session, "get", side_effect=fake_get):
            result = enricher.get_pending_memories(self._base_settings(batch_size=5))

        self.assertEqual([item["id"] for item in result], [12, 11])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("offset", calls[0])

    def test_terminates_when_before_id_stops_advancing(self):
        calls = []

        def fake_get(url, params=None, timeout=15):
            calls.append(dict(params or {}))
            # Return full page of non-matching items whose last id never decreases after page 1
            return _mock_response(
                [
                    {"id": 100, "document": "x" * 9000, "metadata": {}},
                    {"id": 100, "document": "x" * 9000, "metadata": {}},
                ]
            )

        with patch.object(enricher.memory_session, "get", side_effect=fake_get):
            result = enricher.get_pending_memories(self._base_settings(batch_size=2))

        self.assertEqual(result, [])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("before_id", calls[0])
        self.assertEqual(calls[1]["before_id"], 100)

    def test_non_email_category_uses_keyset_pagination_without_email_params(self):
        calls = []

        def fake_get(url, params=None, timeout=15):
            calls.append((url, dict(params or {})))
            if len(calls) == 1:
                return _mock_response(
                    [
                        {"id": 50, "document": "note 1", "metadata": {}},
                        {"id": 49, "document": "note 2", "metadata": {}},
                    ]
                )
            return _mock_response([])

        with patch.object(enricher.memory_session, "get", side_effect=fake_get):
            result = enricher.get_pending_memories(
                self._base_settings(enrich_categories=["obsidian"], batch_size=2)
            )

        self.assertEqual([item["id"] for item in result], [50, 49])
        self.assertEqual(len(calls), 1)
        _, params = calls[0]
        self.assertNotIn("offset", params)
        self.assertNotIn("email_strategy", params)
        self.assertNotIn("email_max_chars", params)
        self.assertNotIn("email_require_no_attachments", params)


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

        recorded_params = []

        def simulated_server_get(url, params=None, timeout=15):
            p = dict(params or {})
            recorded_params.append(p)
            limit = int(p.get("limit", 50))
            before_id = int(p["before_id"]) if "before_id" in p else None
            strategy = p.get("email_strategy")
            max_chars = int(p.get("email_max_chars", 1500))
            require_no_attachments = str(p.get("email_require_no_attachments", "true")).lower() == "true"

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

        with patch.object(enricher.memory_session, "get", side_effect=simulated_server_get):
            pending = enricher.get_pending_memories(settings)

        self.assertEqual([item["id"] for item in pending], list(range(10, 0, -1)))
        self.assertLessEqual(
            len(recorded_params),
            2,
            f"Expected at most 2 API requests for 500-large/10-small backlog, got {len(recorded_params)}",
        )
        self.assertEqual(len(recorded_params), 1)
        for p in recorded_params:
            self.assertNotIn("offset", p)
            self.assertEqual(p.get("email_strategy"), "small_only")


class _AsyncResponse:
    def __init__(self, memories, status=200):
        self.status = status
        self._memories = memories

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return {"success": True, "memories": self._memories}


class _AsyncFakeSession:
    def __init__(self, handler):
        self._handler = handler

    def get(self, url, params=None, headers=None, timeout=None):
        return self._handler(url, params=params, headers=headers, timeout=timeout)


class FetchPendingMemoriesAsyncTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_fetches_categories_concurrently_and_preserves_order(self):
        in_flight = 0
        max_in_flight = 0
        both_started = asyncio.Event()
        recorded_headers = []

        class _BarrierResponse:
            def __init__(self, category, headers):
                self.status = 200
                self._category = category
                self._headers = headers

            async def __aenter__(self):
                nonlocal in_flight, max_in_flight
                recorded_headers.append(dict(self._headers or {}))
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                if in_flight >= 2:
                    both_started.set()
                try:
                    await asyncio.wait_for(both_started.wait(), timeout=1.0)
                finally:
                    in_flight -= 1
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def json(self):
                return {
                    "success": True,
                    "memories": [{"id": 10, "document": f"{self._category} doc", "metadata": {}}],
                }

        def fake_get(url, params=None, headers=None, timeout=None):
            category = url.rsplit("/", 1)[-1]
            return _BarrierResponse(category, headers)

        session = _AsyncFakeSession(fake_get)
        with patch.object(enricher, "AGENTMEMORY_TOKEN", "test-token"):
            result = await enricher.fetch_pending_memories(
                session,
                self._base_settings(enrich_categories=["emails", "obsidian", "documents"], batch_size=3),
            )

        self.assertGreaterEqual(max_in_flight, 2)
        self.assertEqual([item["category"] for item in result], ["emails", "obsidian", "documents"])
        self.assertTrue(all(h.get("Authorization") == "Bearer test-token" for h in recorded_headers))

    async def test_async_sends_strategy_params_and_before_id_without_offset(self):
        calls = []

        def fake_get(url, params=None, headers=None, timeout=None):
            calls.append((url, dict(params or {})))
            if len(calls) == 1:
                return _AsyncResponse(
                    [
                        {"id": 300, "document": "short 1", "metadata": {}},
                        {"id": 250, "document": "short 2", "metadata": {}},
                        {"id": 200, "document": "x" * 9000, "metadata": {}},
                    ]
                )
            return _AsyncResponse([{"id": 150, "document": "short 3", "metadata": {}}])

        session = _AsyncFakeSession(fake_get)
        result = await enricher.fetch_pending_memories(session, self._base_settings(batch_size=3))

        self.assertEqual([item["id"] for item in result], [300, 250, 150])
        self.assertEqual(len(calls), 2)
        url1, params1 = calls[0]
        self.assertTrue(url1.endswith("/memories/emails"))
        self.assertNotIn("offset", params1)
        self.assertNotIn("before_id", params1)
        self.assertEqual(params1["limit"], 3)
        self.assertEqual(params1["email_strategy"], "small_only")
        self.assertEqual(params1["email_max_chars"], 8000)
        self.assertEqual(params1["email_require_no_attachments"], "true")

        _, params2 = calls[1]
        self.assertNotIn("offset", params2)
        self.assertEqual(params2["before_id"], 200)

    async def test_async_terminates_when_before_id_stops_advancing(self):
        calls = []

        def fake_get(url, params=None, headers=None, timeout=None):
            calls.append(dict(params or {}))
            return _AsyncResponse(
                [
                    {"id": 100, "document": "x" * 9000, "metadata": {}},
                    {"id": 100, "document": "x" * 9000, "metadata": {}},
                ]
            )

        session = _AsyncFakeSession(fake_get)
        result = await enricher.fetch_pending_memories(session, self._base_settings(batch_size=2))

        self.assertEqual(result, [])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("before_id", calls[0])
        self.assertEqual(calls[1]["before_id"], 100)

    async def test_async_backlog_of_500_large_emails_followed_by_10_small_emails(self):
        rows = [
            {"id": i, "document": "L" * 12000, "metadata": {"needs_enrichment": "true"}}
            for i in range(510, 10, -1)
        ] + [
            {"id": i, "document": f"Small email #{i}", "metadata": {"needs_enrichment": "true"}}
            for i in range(10, 0, -1)
        ]
        recorded_params = []

        def simulated_server_get(url, params=None, headers=None, timeout=None):
            p = dict(params or {})
            recorded_params.append(p)
            limit = int(p.get("limit", 50))
            before_id = int(p["before_id"]) if "before_id" in p else None
            strategy = p.get("email_strategy")
            max_chars = int(p.get("email_max_chars", 1500))
            require_no_attachments = str(p.get("email_require_no_attachments", "true")).lower() == "true"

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
            return _AsyncResponse(filtered)

        settings = {
            "enrich_categories": ["emails"],
            "batch_size": 50,
            "email_strategy": "small_only",
            "email_max_chars": 8000,
            "email_require_no_attachments": True,
        }

        session = _AsyncFakeSession(simulated_server_get)
        pending = await enricher.fetch_pending_memories(session, settings)

        self.assertEqual([item["id"] for item in pending], list(range(10, 0, -1)))
        self.assertEqual(len(recorded_params), 1)
        self.assertNotIn("offset", recorded_params[0])
        self.assertEqual(recorded_params[0].get("email_strategy"), "small_only")


if __name__ == "__main__":
    unittest.main()
