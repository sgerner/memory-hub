import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

WORKER_DIR = str(Path(__file__).resolve().parent)
if WORKER_DIR not in sys.path:
    sys.path.insert(0, WORKER_DIR)

import enrich_memory


class _FakeResponse:
    def __init__(self, status=200, payload=None, raise_exc=None):
        self.status = status
        self._payload = payload
        self._raise_exc = raise_exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        if self._raise_exc is not None:
            raise self._raise_exc

    async def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, response=None, post_exc=None):
        self._response = response
        self._post_exc = post_exc
        self.last_url = None
        self.last_headers = None
        self.last_json = None
        self.last_timeout = None

    def post(self, url, *, headers=None, json=None, timeout=None):
        self.last_url = url
        self.last_headers = headers or {}
        self.last_json = json
        self.last_timeout = timeout
        if self._post_exc is not None:
            raise self._post_exc
        return self._response


class CallGeminiTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_gemini_sends_api_key_in_header_and_sanitizes_http_error_logs(self):
        canary_key = "CANARY_GEMINI_KEY_MARKER"
        request_url = URL(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent?key={canary_key}"
        )
        request_info = aiohttp.RequestInfo(
            url=request_url,
            method="POST",
            headers=CIMultiDictProxy(CIMultiDict()),
            real_url=request_url,
        )
        http_500 = aiohttp.ClientResponseError(
            request_info=request_info,
            history=(),
            status=500,
            message="Internal Server Error",
        )
        session = _FakeSession(response=_FakeResponse(status=500, raise_exc=http_500))

        with self.assertLogs(enrich_memory.logger, level="ERROR") as log_ctx:
            result = await enrich_memory.call_gemini(
                session=session,
                api_key=canary_key,
                model="gemini-3.1-flash-lite",
                category="documents",
                text="Sample memory text for verification.",
                text_limit=1000,
            )

        captured_logs = "\n".join(log_ctx.output)
        self.assertIsNone(result)
        self.assertEqual(
            session.last_url,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
        )
        self.assertNotIn(canary_key, session.last_url)
        self.assertEqual(session.last_headers.get("x-goog-api-key"), canary_key)
        self.assertNotIn(canary_key, captured_logs)
        self.assertIn("500", captured_logs)
        self.assertIn("Internal Server Error", captured_logs)

    async def test_call_gemini_returns_text_on_success(self):
        canary_key = "CANARY_GEMINI_KEY_MARKER"
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": '{"summary": "ok"}'}],
                    }
                }
            ]
        }
        session = _FakeSession(response=_FakeResponse(status=200, payload=payload))

        result = await enrich_memory.call_gemini(
            session=session,
            api_key=canary_key,
            model="gemini-3.1-flash-lite",
            category="documents",
            text="Sample memory text for verification.",
            text_limit=1000,
        )

        self.assertEqual(result, '{"summary": "ok"}')
        self.assertNotIn(canary_key, session.last_url)
        self.assertEqual(session.last_headers.get("x-goog-api-key"), canary_key)

    async def test_call_gemini_preserves_rate_limit_handling(self):
        session = _FakeSession(response=_FakeResponse(status=429))

        result = await enrich_memory.call_gemini(
            session=session,
            api_key="CANARY_GEMINI_KEY_MARKER",
            model="gemini-3.1-flash-lite",
            category="documents",
            text="Sample memory text for verification.",
            text_limit=1000,
        )

        self.assertEqual(result, "RATE_LIMIT")

    async def test_call_gemini_handles_timeout_without_leaking_key(self):
        canary_key = "CANARY_GEMINI_KEY_MARKER"
        session = _FakeSession(post_exc=asyncio.TimeoutError())

        with self.assertLogs(enrich_memory.logger, level="ERROR") as log_ctx:
            result = await enrich_memory.call_gemini(
                session=session,
                api_key=canary_key,
                model="gemini-3.1-flash-lite",
                category="documents",
                text="Sample memory text for verification.",
                text_limit=1000,
            )

        captured_logs = "\n".join(log_ctx.output)
        self.assertIsNone(result)
        self.assertNotIn(canary_key, session.last_url)
        self.assertEqual(session.last_headers.get("x-goog-api-key"), canary_key)
        self.assertNotIn(canary_key, captured_logs)
        self.assertIn("TimeoutError", captured_logs)


class WorkerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def _base_settings(self, **overrides):
        settings = {
            "batch_size": 2,
            "sleep_interval": 0,
            "concurrency": 4,
            "gemini_concurrency": 4,
            "text_limit": 4000,
            "gemini_model": "gemini-3.1-flash-lite",
            "gemini_request_timeout_seconds": 30,
            "nvidia_api_key": "",
            "nvidia_base_url": "https://integrate.api.nvidia.com/v1",
            "nvidia_model": "nvidia/nemotron-3-super-120b-a12b",
            "nvidia_request_timeout_seconds": 30,
            "nvidia_requests_per_minute": 15,
            "nvidia_concurrency": 2,
            "nvidia_max_tokens": 512,
            "nvidia_temperature": 0.2,
            "nvidia_enable_thinking": False,
            "enrich_categories": ["emails"],
            "email_strategy": "all",
            "email_max_chars": 4000,
            "email_require_no_attachments": True,
            "email_primary_provider": "opencode",
            "email_fallback_provider": "opencode",
            "email_model": "deepseek-v4-flash",
            "email_fallback_model": "deepseek-v4-flash-free",
            "knowledge_model": "deepseek-v4-flash",
            "knowledge_fallback_model": "deepseek-v4-flash-free",
            "knowledge_primary_provider": "opencode",
            "knowledge_fallback_provider": "opencode",
            "fallback_requests_per_minute": 4,
        }
        settings.update(overrides)
        return settings

    def _base_secrets(self, **overrides):
        secrets = {
            "llm_api_key": "test-primary-key",
            "gemini_api_key": "",
            "nvidia_api_key": "",
            "fallback_api_key": "test-fallback-key",
        }
        secrets.update(overrides)
        return secrets

    async def test_consecutive_batches_reuse_client_session_and_preserve_rate_limiter_state(self):
        created_sessions = []
        real_client_session = aiohttp.ClientSession

        def tracked_client_session(*args, **kwargs):
            session = real_client_session(*args, **kwargs)
            created_sessions.append(session)
            return session

        fetch_sessions = []
        process_records = []

        async def fake_fetch(session, settings):
            fetch_sessions.append((session, session.closed))
            batch_idx = len(fetch_sessions)
            return [{"id": batch_idx, "category": "emails", "content": f"body {batch_idx}", "metadata": {}}]

        async def fake_process_item(
            session,
            semaphore,
            item,
            settings,
            secrets,
            limiter,
            nvidia_limiter,
            primary_cooldown,
            fallback_cooldown,
        ):
            recorded_before = (limiter._last_call, nvidia_limiter._last_call)
            if len(process_records) == 0:
                limiter._last_call = 12345.0
                nvidia_limiter._last_call = 67890.0
            process_records.append(
                {
                    "session": session,
                    "session_closed": session.closed,
                    "limiter": limiter,
                    "nvidia_limiter": nvidia_limiter,
                    "last_call_before": recorded_before,
                }
            )
            return "SUCCESS"

        with tempfile.TemporaryDirectory() as tmpdir:
            status_path = str(Path(tmpdir) / "status.json")
            with (
                patch.object(enrich_memory, "STATUS_PATH", status_path),
                patch.object(enrich_memory, "PRIMARY_COOLDOWN_STATE_PATH", str(Path(tmpdir) / "p.json")),
                patch.object(enrich_memory, "FALLBACK_COOLDOWN_STATE_PATH", str(Path(tmpdir) / "f.json")),
                patch.object(enrich_memory.aiohttp, "ClientSession", side_effect=tracked_client_session),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings(concurrency=4)),
                patch.object(enrich_memory, "load_secrets", return_value=self._base_secrets()),
                patch.object(enrich_memory, "fetch_pending_memories", side_effect=fake_fetch),
                patch.object(enrich_memory, "process_item", side_effect=fake_process_item),
            ):
                await enrich_memory.run_worker(max_cycles=2)

        self.assertEqual(len(created_sessions), 1)
        self.assertEqual(len(fetch_sessions), 2)
        self.assertIs(fetch_sessions[0][0], fetch_sessions[1][0])
        self.assertFalse(fetch_sessions[0][1])
        self.assertFalse(fetch_sessions[1][1])

        self.assertEqual(len(process_records), 2)
        self.assertIs(process_records[0]["session"], process_records[1]["session"])
        self.assertIs(process_records[0]["limiter"], process_records[1]["limiter"])
        self.assertIs(process_records[0]["nvidia_limiter"], process_records[1]["nvidia_limiter"])
        self.assertEqual(process_records[1]["last_call_before"], (12345.0, 67890.0))
        self.assertTrue(created_sessions[0].closed)

    async def test_dynamic_settings_update_rate_limiters_in_place_and_recreate_session_only_on_concurrency_change(self):
        created_sessions = []
        real_client_session = aiohttp.ClientSession

        def tracked_client_session(*args, **kwargs):
            session = real_client_session(*args, **kwargs)
            created_sessions.append(session)
            return session

        settings_sequence = [
            self._base_settings(concurrency=4, fallback_requests_per_minute=4, nvidia_requests_per_minute=15),
            self._base_settings(concurrency=4, fallback_requests_per_minute=12, nvidia_requests_per_minute=30),
            self._base_settings(concurrency=10, fallback_requests_per_minute=12, nvidia_requests_per_minute=30),
        ]
        settings_iter = iter(settings_sequence)
        observed = []

        async def fake_fetch(session, settings):
            return [{"id": len(observed) + 1, "category": "emails", "content": "msg", "metadata": {}}]

        async def fake_process_item(
            session,
            semaphore,
            item,
            settings,
            secrets,
            limiter,
            nvidia_limiter,
            primary_cooldown,
            fallback_cooldown,
        ):
            if not observed:
                limiter._last_call = 555.0
                nvidia_limiter._last_call = 777.0
            observed.append(
                {
                    "session": session,
                    "connector_limit": session.connector.limit,
                    "semaphore_value": semaphore._value,
                    "limiter": limiter,
                    "nvidia_limiter": nvidia_limiter,
                    "fallback_interval": limiter.min_interval,
                    "nvidia_interval": nvidia_limiter.min_interval,
                    "fallback_last_call": limiter._last_call,
                    "nvidia_last_call": nvidia_limiter._last_call,
                }
            )
            return "SUCCESS"

        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.object(enrich_memory, "STATUS_PATH", str(Path(tmpdir) / "status.json")),
                patch.object(enrich_memory, "PRIMARY_COOLDOWN_STATE_PATH", str(Path(tmpdir) / "p.json")),
                patch.object(enrich_memory, "FALLBACK_COOLDOWN_STATE_PATH", str(Path(tmpdir) / "f.json")),
                patch.object(enrich_memory.aiohttp, "ClientSession", side_effect=tracked_client_session),
                patch.object(enrich_memory, "load_settings", side_effect=lambda: next(settings_iter)),
                patch.object(enrich_memory, "load_secrets", return_value=self._base_secrets()),
                patch.object(enrich_memory, "fetch_pending_memories", side_effect=fake_fetch),
                patch.object(enrich_memory, "process_item", side_effect=fake_process_item),
            ):
                await enrich_memory.run_worker(max_cycles=3)

        self.assertEqual(len(created_sessions), 2)
        self.assertIs(observed[0]["session"], observed[1]["session"])
        self.assertIsNot(observed[1]["session"], observed[2]["session"])
        self.assertTrue(created_sessions[0].closed)
        self.assertTrue(created_sessions[1].closed)

        self.assertEqual(observed[0]["connector_limit"], 4)
        self.assertEqual(observed[1]["connector_limit"], 4)
        self.assertEqual(observed[2]["connector_limit"], 10)
        self.assertEqual(observed[2]["semaphore_value"], 10)

        self.assertIs(observed[0]["limiter"], observed[1]["limiter"])
        self.assertIs(observed[1]["limiter"], observed[2]["limiter"])
        self.assertAlmostEqual(observed[0]["fallback_interval"], 15.0)
        self.assertAlmostEqual(observed[1]["fallback_interval"], 5.0)
        self.assertAlmostEqual(observed[1]["nvidia_interval"], 2.0)
        self.assertEqual(observed[1]["fallback_last_call"], 555.0)
        self.assertEqual(observed[2]["fallback_last_call"], 555.0)
        self.assertEqual(observed[2]["nvidia_last_call"], 777.0)

    async def test_rate_limit_early_exit_cancels_tasks_writes_deferred_and_reuses_session(self):
        created_sessions = []
        real_client_session = aiohttp.ClientSession

        def tracked_client_session(*args, **kwargs):
            session = real_client_session(*args, **kwargs)
            created_sessions.append(session)
            return session

        cancelled_items = []
        statuses = []
        cycle = 0
        item2_started = asyncio.Event()
        never_set = asyncio.Event()

        async def fake_fetch(session, settings):
            nonlocal cycle
            cycle += 1
            if cycle == 1:
                return [
                    {"id": 1, "category": "emails", "content": "a", "metadata": {}},
                    {"id": 2, "category": "emails", "content": "b", "metadata": {}},
                ]
            return [{"id": 3, "category": "emails", "content": "c", "metadata": {}}]

        async def fake_process_item(session, semaphore, item, *args):
            if item["id"] == 1:
                await item2_started.wait()
                return "RATE_LIMIT"
            if item["id"] == 2:
                item2_started.set()
                try:
                    await never_set.wait()
                except asyncio.CancelledError:
                    cancelled_items.append(item["id"])
                    raise
            return "SUCCESS"

        sleep_mock = AsyncMock()

        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.object(enrich_memory, "STATUS_PATH", str(Path(tmpdir) / "status.json")),
                patch.object(enrich_memory, "PRIMARY_COOLDOWN_STATE_PATH", str(Path(tmpdir) / "p.json")),
                patch.object(enrich_memory, "FALLBACK_COOLDOWN_STATE_PATH", str(Path(tmpdir) / "f.json")),
                patch.object(enrich_memory.aiohttp, "ClientSession", side_effect=tracked_client_session),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings(sleep_interval=7)),
                patch.object(enrich_memory, "load_secrets", return_value=self._base_secrets()),
                patch.object(enrich_memory, "fetch_pending_memories", side_effect=fake_fetch),
                patch.object(enrich_memory, "process_item", side_effect=fake_process_item),
                patch.object(enrich_memory, "save_status", side_effect=lambda payload: statuses.append(payload)),
                patch.object(enrich_memory.asyncio, "sleep", sleep_mock),
            ):
                await enrich_memory.run_worker(max_cycles=2)

        self.assertEqual(cancelled_items, [2])
        self.assertEqual(len(created_sessions), 1)
        self.assertTrue(created_sessions[0].closed)
        self.assertTrue(any(s.get("status") == "deferred" for s in statuses))
        self.assertEqual(statuses[-1].get("status"), "idle")
        sleep_mock.assert_awaited_once_with(7)

    async def test_cancellation_cancels_in_flight_tasks_and_closes_session(self):
        created_sessions = []
        real_client_session = aiohttp.ClientSession

        def tracked_client_session(*args, **kwargs):
            session = real_client_session(*args, **kwargs)
            created_sessions.append(session)
            return session

        started = asyncio.Event()
        item_cancelled = asyncio.Event()

        async def fake_fetch(session, settings):
            return [{"id": 1, "category": "emails", "content": "a", "metadata": {}}]

        async def fake_process_item(session, semaphore, item, *args):
            started.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                item_cancelled.set()
                raise

        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.object(enrich_memory, "STATUS_PATH", str(Path(tmpdir) / "status.json")),
                patch.object(enrich_memory, "PRIMARY_COOLDOWN_STATE_PATH", str(Path(tmpdir) / "p.json")),
                patch.object(enrich_memory, "FALLBACK_COOLDOWN_STATE_PATH", str(Path(tmpdir) / "f.json")),
                patch.object(enrich_memory.aiohttp, "ClientSession", side_effect=tracked_client_session),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings()),
                patch.object(enrich_memory, "load_secrets", return_value=self._base_secrets()),
                patch.object(enrich_memory, "fetch_pending_memories", side_effect=fake_fetch),
                patch.object(enrich_memory, "process_item", side_effect=fake_process_item),
            ):
                worker_task = asyncio.create_task(enrich_memory.run_worker())
                await asyncio.wait_for(started.wait(), timeout=2.0)
                worker_task.cancel()
                await asyncio.wait_for(worker_task, timeout=2.0)

        self.assertTrue(item_cancelled.is_set())
        self.assertEqual(len(created_sessions), 1)
        self.assertTrue(created_sessions[0].closed)

    def test_main_calls_asyncio_run_once(self):
        ran = []

        def fake_asyncio_run(coro):
            ran.append(coro)
            coro.close()

        with patch.object(enrich_memory.asyncio, "run", side_effect=fake_asyncio_run) as run_mock:
            enrich_memory.main()

        run_mock.assert_called_once()
        self.assertEqual(len(ran), 1)

    async def test_all_providers_in_cooldown_skips_fetch_and_backs_off(self):
        statuses = []
        fetch_mock = AsyncMock(return_value=[])
        sleep_mock = AsyncMock()
        future_iso = "2999-01-01T00:00:00+00:00"

        with tempfile.TemporaryDirectory() as tmpdir:
            p_path = Path(tmpdir) / "primary.json"
            f_path = Path(tmpdir) / "fallback.json"
            p_path.write_text('{"primary_rate_limited_until": "' + future_iso + '"}')
            f_path.write_text('{"fallback_rate_limited_until": "' + future_iso + '"}')
            real_primary = enrich_memory.PrimaryCooldownState
            real_fallback = enrich_memory.FallbackCooldownState
            with (
                patch.object(enrich_memory, "STATUS_PATH", str(Path(tmpdir) / "status.json")),
                patch.object(enrich_memory, "PrimaryCooldownState", lambda: real_primary(path=str(p_path))),
                patch.object(enrich_memory, "FallbackCooldownState", lambda: real_fallback(path=str(f_path))),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings(sleep_interval=10)),
                patch.object(enrich_memory, "load_secrets", return_value=self._base_secrets()),
                patch.object(enrich_memory, "fetch_pending_memories", fetch_mock),
                patch.object(enrich_memory, "save_status", side_effect=lambda payload: statuses.append(payload)),
                patch.object(enrich_memory.asyncio, "sleep", sleep_mock),
            ):
                await enrich_memory.run_worker(max_cycles=4)

        fetch_mock.assert_not_awaited()
        self.assertEqual([call.args[0] for call in sleep_mock.await_args_list], [10, 20, 45])
        self.assertTrue(all(s.get("status") == "deferred" for s in statuses))

    async def test_idle_backoff_resets_when_items_processed(self):
        outcomes = iter([False, False, False, True, False, False])
        sleep_mock = AsyncMock()

        async def fake_batch(_runtime):
            return next(outcomes)

        with (
            patch.object(enrich_memory, "load_settings", return_value=self._base_settings(sleep_interval=10)),
            patch.object(enrich_memory, "enrich_batch", side_effect=fake_batch),
            patch.object(enrich_memory.asyncio, "sleep", sleep_mock),
        ):
            await enrich_memory.run_worker(max_cycles=6)

        self.assertEqual([call.args[0] for call in sleep_mock.await_args_list], [10, 20, 45, 10])

    async def test_pending_params_bound_document_max_chars_and_update_refetches_truncated(self):
        settings = self._base_settings(text_limit=8000, email_max_chars=1500)
        params = enrich_memory._build_pending_memories_params("emails", settings, 50)
        self.assertEqual(params["document_max_chars"], 12096)

        full_body = "Full original body " * 800
        seen_posts = []

        class _GetSession:
            def get(self, url, headers=None, timeout=None):
                self.get_url = url
                return _FakeResponse(200, {"memory": {"id": 9, "document": full_body}})

            def post(self, url, headers=None, json=None, timeout=None):
                seen_posts.append((url, json))
                return _FakeResponse(200, {"success": True})

        sess = _GetSession()
        with patch.object(enrich_memory, "AGENTMEMORY_URL", "http://backend.test"), \
             patch.object(enrich_memory, "AGENTMEMORY_TOKEN", "tok"):
            ok = await enrich_memory.update_memory(
                sess,
                9,
                "emails",
                full_body[:12096],
                {"summary": "Short summary"},
                {},
                may_be_truncated=True,
            )

        self.assertTrue(ok)
        self.assertEqual(sess.get_url, "http://backend.test/memories/emails/9")
        self.assertIn(full_body.strip(), seen_posts[0][1]["content"])


if __name__ == "__main__":
    unittest.main()
