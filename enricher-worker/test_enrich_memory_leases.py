import asyncio
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

API_TEST_DIR = Path(__file__).resolve().parent.parent / "memorex-api"
if str(API_TEST_DIR) not in sys.path:
    sys.path.insert(0, str(API_TEST_DIR))

from test_enrichment_leases import SyntheticMemoryDB, api  # noqa: E402

worker_spec = importlib.util.spec_from_file_location(
    "enrich_memory_under_test",
    Path(__file__).with_name("enrich_memory.py"),
)
worker = importlib.util.module_from_spec(worker_spec)
sys.modules[worker_spec.name] = worker
worker_spec.loader.exec_module(worker)


class _SyncResponse:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class _AsyncResponseCtx:
    def __init__(self, status: int, payload: dict):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return str(self._payload)

    async def json(self):
        return self._payload


class InProcessApiBridge:
    """Routes enricher-worker HTTP calls directly to memorex-api endpoints backed by SyntheticMemoryDB."""

    def __init__(self, db: SyntheticMemoryDB, fail_update_ids: set[str] | None = None):
        self.db = db
        self.fail_update_ids = fail_update_ids or set()
        self.claim_calls: list[dict] = []
        self.release_calls: list[dict] = []
        self.update_calls: list[dict] = []

    def _dispatch_post(self, url: str, payload: dict) -> tuple[int, dict]:
        if url.endswith("/enrichment/claim"):
            self.claim_calls.append(dict(payload))
            with patch.object(api, "get_db_connection", side_effect=self.db.connection):
                res = api.claim_enrichment_endpoint(api.EnrichmentClaimRequest(**payload), token="test")
            return 200, res
        if url.endswith("/enrichment/release"):
            self.release_calls.append(dict(payload))
            with patch.object(api, "get_db_connection", side_effect=self.db.connection):
                res = api.release_enrichment_endpoint(api.EnrichmentReleaseRequest(**payload), token="test")
            return 200, res
        if url.endswith("/update"):
            self.update_calls.append(dict(payload))
            if str(payload.get("id")) in self.fail_update_ids:
                return 500, {"detail": "simulated /update failure"}
            with patch.object(api, "get_db_connection", side_effect=self.db.connection), \
                 patch.object(api, "_ensure_table"), \
                 patch.object(api, "invalidate_search_cache"):
                res = api.update(api.MemoryUpdate(**payload), token="test")
            return 200, res
        return 404, {"detail": f"unknown url {url}"}

    def sync_post(self, url: str, json=None, timeout=None):
        status, body = self._dispatch_post(url, json or {})
        return _SyncResponse(status, body)

    def make_async_session_factory(self):
        bridge = self

        class _FakeClientSession:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def post(self, url: str, headers=None, json=None, timeout=None):
                status, body = bridge._dispatch_post(url, json or {})
                return _AsyncResponseCtx(status, body)

        return _FakeClientSession


def _base_settings(**overrides):
    settings = worker.load_settings()
    settings.update(
        {
            "batch_size": 10,
            "sleep_interval": 7,
            "concurrency": 2,
            "lease_seconds": 120,
            "enrich_categories": ["emails"],
            "email_strategy": "all",
            "email_max_chars": 50,
            "email_require_no_attachments": True,
        }
    )
    settings.update(overrides)
    return settings


class EnricherWorkerLeaseTests(unittest.TestCase):
    def setUp(self):
        api.schema_cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.status_path = os.path.join(self.tmpdir.name, "status.json")
        self.primary_cooldown_path = os.path.join(self.tmpdir.name, "primary.json")
        self.fallback_cooldown_path = os.path.join(self.tmpdir.name, "fallback.json")
        self.db = SyntheticMemoryDB()
        self.db.create_table("emails", extra_columns={"subject", "sender", "to", "date"})

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_strategy_mismatch_never_claims_large_email_and_other_worker_claims_it(self):
        small_id = self.db.insert_row("emails", "short note", needs_enrichment="True", subject="Short")
        large_id = self.db.insert_row("emails", "x" * 200, needs_enrichment="True", subject="Large")
        bridge = InProcessApiBridge(self.db)
        settings = _base_settings(email_strategy="small_only", email_max_chars=50)

        with patch.object(worker, "WORKER_NAME", "enricher-worker-email-remote"), \
             patch.object(worker.memory_session, "post", side_effect=bridge.sync_post):
            pending = worker.get_pending_memories(settings)

        self.assertEqual([item["id"] for item in pending], [small_id])
        self.assertEqual(bridge.claim_calls[0]["worker_name"], "enricher-worker-email-remote")
        self.assertEqual(bridge.claim_calls[0]["lease_seconds"], 120)
        self.assertEqual(bridge.claim_calls[0]["email_strategy"], "small_only")
        self.assertEqual(bridge.claim_calls[0]["email_max_chars"], 50)
        self.assertTrue(bridge.claim_calls[0]["email_require_no_attachments"])
        self.assertEqual(bridge.release_calls, [])

        # Large email was never claimed and remains immediately eligible without penalty.
        large_row = self.db.get_row("emails", large_id)
        self.assertIsNone(large_row["enrichment_claimed_by"])
        self.assertEqual(large_row["enrichment_attempts"], 0)
        self.assertIsNone(large_row["enrichment_available_at"])

        # Another eligible worker (strategy=all) immediately claims the large email.
        with patch.object(worker, "WORKER_NAME", "enricher-worker-nim"), \
             patch.object(worker.memory_session, "post", side_effect=bridge.sync_post):
            pending_nim = worker.get_pending_memories(_base_settings(email_strategy="all"))
        self.assertEqual([item["id"] for item in pending_nim], [large_id])

    def test_newest_large_backlog_does_not_starve_older_small_emails(self):
        small_ids = [
            self.db.insert_row("emails", f"small {i}", needs_enrichment="True", subject=f"Small {i}")
            for i in range(10)
        ]
        for i in range(50):
            self.db.insert_row("emails", "L" * 200, needs_enrichment="True", subject=f"Large {i}")

        bridge = InProcessApiBridge(self.db)
        settings = _base_settings(batch_size=10, email_strategy="small_only", email_max_chars=50)

        with patch.object(worker, "WORKER_NAME", "enricher-worker-small"), \
             patch.object(worker.memory_session, "post", side_effect=bridge.sync_post):
            pending = worker.get_pending_memories(settings)

        self.assertEqual([item["id"] for item in pending], list(reversed(small_ids)))
        self.assertEqual(len(bridge.claim_calls), 1)
        self.assertEqual(bridge.release_calls, [])

    def test_keyset_before_id_advances_past_locally_released_skipped_rows(self):
        # Even if a server ignores email_strategy and returns mismatched newest rows,
        # get_pending_memories releases them without penalty AND advances before_id
        # so older matching rows are reached instead of re-claiming the same newest rows.
        small_id = self.db.insert_row("emails", "short note", needs_enrichment="True", subject="Short")
        large_id_1 = self.db.insert_row("emails", "x" * 200, needs_enrichment="True", subject="Large 1")
        large_id_2 = self.db.insert_row("emails", "x" * 200, needs_enrichment="True", subject="Large 2")
        bridge = InProcessApiBridge(self.db)

        def legacy_server_post(url, json=None, timeout=None):
            payload = dict(json or {})
            if url.endswith("/enrichment/claim"):
                # Strip email_strategy to simulate an older server that doesn't filter server-side.
                payload.pop("email_strategy", None)
            return bridge.sync_post(url, json=payload, timeout=timeout)

        settings = _base_settings(batch_size=2, email_strategy="small_only", email_max_chars=50)
        with patch.object(worker, "WORKER_NAME", "enricher-worker-small"), \
             patch.object(worker.memory_session, "post", side_effect=legacy_server_post):
            pending = worker.get_pending_memories(settings)

        self.assertEqual([item["id"] for item in pending], [small_id])
        self.assertEqual(len(bridge.claim_calls), 2)
        self.assertNotIn("before_id", bridge.claim_calls[0])
        self.assertEqual(bridge.claim_calls[1]["before_id"], large_id_1)
        self.assertEqual(len(bridge.release_calls), 1)
        self.assertEqual(set(bridge.release_calls[0]["ids"]), {str(large_id_1), str(large_id_2)})
        self.assertFalse(bridge.release_calls[0]["retry"])
        for lid in (large_id_1, large_id_2):
            row = self.db.get_row("emails", lid)
            self.assertEqual(row["enrichment_status"], "pending")
            self.assertEqual(row["enrichment_attempts"], 0)

    def test_empty_body_email_completes_deterministically_and_passes_embedding_gate(self):
        empty_id = self.db.insert_row(
            "emails",
            "   \n  ",
            needs_enrichment="True",
            subject="Subject-only alert",
            sender="alerts@example.test",
            date="2026-12-12",
        )
        bridge = InProcessApiBridge(self.db)
        llm_calls = []

        async def fail_if_llm_called(*args, **kwargs):
            llm_calls.append(args)
            raise AssertionError("LLM should not be called for empty-body emails")

        with patch.object(worker, "STATUS_PATH", self.status_path), \
             patch.object(worker, "PRIMARY_COOLDOWN_STATE_PATH", self.primary_cooldown_path), \
             patch.object(worker, "FALLBACK_COOLDOWN_STATE_PATH", self.fallback_cooldown_path), \
             patch.object(worker, "load_settings", return_value=_base_settings(email_strategy="all")), \
             patch.object(worker, "load_secrets", return_value={"llm_api_key": "", "gemini_api_key": "", "nvidia_api_key": "", "fallback_api_key": ""}), \
             patch.object(worker.memory_session, "post", side_effect=bridge.sync_post), \
             patch.object(worker.aiohttp, "ClientSession", bridge.make_async_session_factory()), \
             patch.object(worker, "enrich_with_fallback", side_effect=fail_if_llm_called):
            progressed = asyncio.run(worker.enrich_batch())

        self.assertTrue(progressed)
        self.assertEqual(llm_calls, [])
        row = self.db.get_row("emails", empty_id)
        self.assertEqual(row["needs_enrichment"], "False")
        self.assertEqual(row["enrichment_status"], "done")
        self.assertEqual(row["enrichment_title"], "Subject-only alert")
        self.assertEqual(row["enrichment_sender"], "alerts@example.test")
        self.assertTrue(bool(row["document"]))
        # Matches memorex-api/migrate_vectors.py:L281 enrichment_filter predicate:
        # COALESCE(LOWER(needs_enrichment), 'false') NOT IN ('true', '1', 'yes')
        self.assertNotIn((row["needs_enrichment"] or "false").lower(), {"true", "1", "yes"})

    def test_zero_progress_batch_returns_false_and_main_sleeps(self):
        failing_id = self.db.insert_row("emails", "body that fails llm", needs_enrichment="True", subject="Fail")
        bridge = InProcessApiBridge(self.db)

        async def failing_llm(*args, **kwargs):
            return None

        with patch.object(worker, "STATUS_PATH", self.status_path), \
             patch.object(worker, "PRIMARY_COOLDOWN_STATE_PATH", self.primary_cooldown_path), \
             patch.object(worker, "FALLBACK_COOLDOWN_STATE_PATH", self.fallback_cooldown_path), \
             patch.object(worker, "load_settings", return_value=_base_settings()), \
             patch.object(worker, "load_secrets", return_value={"llm_api_key": "", "gemini_api_key": "", "nvidia_api_key": "", "fallback_api_key": ""}), \
             patch.object(worker.memory_session, "post", side_effect=bridge.sync_post), \
             patch.object(worker.aiohttp, "ClientSession", bridge.make_async_session_factory()), \
             patch.object(worker, "enrich_with_fallback", side_effect=failing_llm):
            progressed = asyncio.run(worker.enrich_batch())

        self.assertFalse(progressed)
        row = self.db.get_row("emails", failing_id)
        self.assertEqual(row["enrichment_status"], "retry")
        self.assertEqual(row["enrichment_attempts"], 1)
        self.assertIsNotNone(row["enrichment_available_at"])

        # Verify main() sleeps for sleep_interval when enrich_batch returns False.
        sleep_calls = []

        def stop_after_sleep(seconds):
            sleep_calls.append(seconds)
            raise SystemExit(0)

        async def fake_batch():
            return False

        with patch.object(worker, "enrich_batch", side_effect=fake_batch), \
             patch.object(worker, "load_settings", return_value=_base_settings(sleep_interval=13)), \
             patch.object(worker.time, "sleep", side_effect=stop_after_sleep):
            with self.assertRaises(SystemExit):
                worker.main()

        self.assertEqual(sleep_calls, [13])

    def test_rate_limit_releases_unstarted_rows_without_penalty(self):
        id1 = self.db.insert_row("emails", "email 1", needs_enrichment="True", subject="One")
        id2 = self.db.insert_row("emails", "email 2", needs_enrichment="True", subject="Two")
        id3 = self.db.insert_row("emails", "email 3", needs_enrichment="True", subject="Three")
        bridge = InProcessApiBridge(self.db)

        async def rate_limited_llm(*args, **kwargs):
            return "RATE_LIMIT"

        with patch.object(worker, "STATUS_PATH", self.status_path), \
             patch.object(worker, "PRIMARY_COOLDOWN_STATE_PATH", self.primary_cooldown_path), \
             patch.object(worker, "FALLBACK_COOLDOWN_STATE_PATH", self.fallback_cooldown_path), \
             patch.object(worker, "load_settings", return_value=_base_settings(concurrency=1)), \
             patch.object(worker, "effective_concurrency", return_value=1), \
             patch.object(worker, "load_secrets", return_value={"llm_api_key": "", "gemini_api_key": "", "nvidia_api_key": "", "fallback_api_key": ""}), \
             patch.object(worker.memory_session, "post", side_effect=bridge.sync_post), \
             patch.object(worker.aiohttp, "ClientSession", bridge.make_async_session_factory()), \
             patch.object(worker, "enrich_with_fallback", side_effect=rate_limited_llm):
            progressed = asyncio.run(worker.enrich_batch())

        self.assertFalse(progressed)
        for row_id in (id1, id2, id3):
            row = self.db.get_row("emails", row_id)
            self.assertEqual(row["enrichment_status"], "pending")
            self.assertEqual(row["enrichment_attempts"], 0)
            self.assertIsNone(row["enrichment_available_at"])
            self.assertIsNone(row["enrichment_claimed_by"])

    def test_update_failure_reports_retryable_backoff_and_unblocks_older_rows(self):
        older_id = self.db.insert_row("emails", "older body", needs_enrichment="True", subject="Older")
        newest_id = self.db.insert_row("emails", "newest body", needs_enrichment="True", subject="Newest")
        bridge = InProcessApiBridge(self.db, fail_update_ids={str(newest_id)})

        async def ok_llm(*args, **kwargs):
            return {"title": "OK", "summary": "Summary"}

        with patch.object(worker, "STATUS_PATH", self.status_path), \
             patch.object(worker, "PRIMARY_COOLDOWN_STATE_PATH", self.primary_cooldown_path), \
             patch.object(worker, "FALLBACK_COOLDOWN_STATE_PATH", self.fallback_cooldown_path), \
             patch.object(worker, "load_settings", return_value=_base_settings(batch_size=1)), \
             patch.object(worker, "load_secrets", return_value={"llm_api_key": "", "gemini_api_key": "", "nvidia_api_key": "", "fallback_api_key": ""}), \
             patch.object(worker.memory_session, "post", side_effect=bridge.sync_post), \
             patch.object(worker.aiohttp, "ClientSession", bridge.make_async_session_factory()), \
             patch.object(worker, "enrich_with_fallback", side_effect=ok_llm):
            # Cycle 1: claims newest_id, /update fails -> enters backoff, returns False.
            progressed_1 = asyncio.run(worker.enrich_batch())
            # Cycle 2: skips newest_id in backoff, claims and enriches older_id -> returns True.
            progressed_2 = asyncio.run(worker.enrich_batch())

        self.assertFalse(progressed_1)
        self.assertTrue(progressed_2)
        self.assertEqual(self.db.get_row("emails", newest_id)["enrichment_status"], "retry")
        self.assertEqual(self.db.get_row("emails", newest_id)["enrichment_attempts"], 1)
        self.assertEqual(self.db.get_row("emails", older_id)["needs_enrichment"], "False")
        self.assertEqual(self.db.get_row("emails", older_id)["enrichment_status"], "done")


if __name__ == "__main__":
    unittest.main()
