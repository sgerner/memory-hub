import asyncio
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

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


CHOSEN = {"type": "api_key", "provider": "test", "model": "m", "api_key": "k", "protocol": "openai", "base_url": "https://example.com"}


class WorkerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.object(enrich_memory.provider_connection, "load_connection", return_value=CHOSEN)
        self.load_connection = patcher.start()
        self.addCleanup(patcher.stop)

    def _base_settings(self, **overrides):
        return {
            "batch_size": 2,
            "sleep_interval": 0,
            "text_limit": 4000,
            "enrich_categories": ["emails"],
            "email_strategy": "all",
            "email_max_chars": 4000,
            "email_require_no_attachments": True,
            **overrides,
        }

    async def test_consecutive_batches_reuse_client_session(self):
        created_sessions = []
        real_client_session = aiohttp.ClientSession

        def tracked_client_session(*args, **kwargs):
            session = real_client_session(*args, **kwargs)
            created_sessions.append(session)
            return session

        fetch_sessions = []
        process_records = []

        async def fake_fetch(session, settings, **_kwargs):
            fetch_sessions.append((session, session.closed))
            batch_idx = len(fetch_sessions)
            return [{"id": batch_idx, "category": "emails", "content": f"body {batch_idx}", "metadata": {}}]

        async def fake_process_item(session, *_):
            process_records.append({"session": session})
            return "SUCCESS"

        with tempfile.TemporaryDirectory() as tmpdir:
            status_path = str(Path(tmpdir) / "status.json")
            with (
                patch.object(enrich_memory, "STATUS_PATH", status_path),
                patch.object(enrich_memory.aiohttp, "ClientSession", side_effect=tracked_client_session),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings()),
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
        self.assertTrue(created_sessions[0].closed)

    async def test_session_is_recreated_only_when_the_provider_type_changes(self):
        chatgpt = {"type": "chatgpt", "model": "small"}
        limits = enrich_memory.provider_connection.MAX_CONCURRENCY
        self.load_connection.side_effect = [CHOSEN, CHOSEN, chatgpt]
        observed = []

        async def fake_process_item(session, semaphore, *_):
            observed.append((session, session.connector.limit))
            return "SUCCESS"

        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.object(enrich_memory, "STATUS_PATH", str(Path(tmpdir) / "status.json")),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings()),
                patch.object(
                    enrich_memory,
                    "fetch_pending_memories",
                    AsyncMock(return_value=[{"id": 1, "category": "emails", "content": "msg", "metadata": {}}]),
                ),
                patch.object(enrich_memory, "process_item", side_effect=fake_process_item),
            ):
                await enrich_memory.run_worker(max_cycles=3)

        self.assertIs(observed[0][0], observed[1][0])
        self.assertIsNot(observed[1][0], observed[2][0])
        self.assertEqual(
            [limit for _, limit in observed],
            [limits["api_key"] * 2, limits["api_key"] * 2, limits["chatgpt"] * 2],
        )
        self.assertTrue(observed[0][0].closed and observed[2][0].closed)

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

        async def fake_fetch(session, settings, **_kwargs):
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
                patch.object(enrich_memory.aiohttp, "ClientSession", side_effect=tracked_client_session),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings(sleep_interval=7)),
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

        async def fake_fetch(session, settings, **_kwargs):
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
                patch.object(enrich_memory.aiohttp, "ClientSession", side_effect=tracked_client_session),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings()),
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

    async def test_missing_provider_skips_fetch_and_backs_off(self):
        self.load_connection.return_value = None
        statuses = []
        fetch_mock = AsyncMock(return_value=[])
        sleep_mock = AsyncMock()

        with (
            patch.object(enrich_memory, "load_settings", return_value=self._base_settings(sleep_interval=10)),
            patch.object(enrich_memory, "fetch_pending_memories", fetch_mock),
            patch.object(enrich_memory, "save_status", side_effect=statuses.append),
            patch.object(enrich_memory.asyncio, "sleep", sleep_mock),
        ):
            await enrich_memory.run_worker(max_cycles=4)

        fetch_mock.assert_not_awaited()
        self.assertEqual([call.args[0] for call in sleep_mock.await_args_list], [10, 20, 45])
        self.assertTrue(all(s.get("status") == "waiting" for s in statuses))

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

    async def test_process_item_releases_llm_semaphore_before_update_memory(self):
        llm_sem = asyncio.Semaphore(1)
        backend_sem = asyncio.Semaphore(2)
        item1_in_update = asyncio.Event()
        item2_started_llm = asyncio.Event()
        release_updates = asyncio.Event()
        settings = self._base_settings()
        runtime = enrich_memory.WorkerRuntime()

        async def fake_enrich(_session, _runtime, item, _settings):
            if item["id"] == 2:
                item2_started_llm.set()
            return {"summary": f"summary {item['id']}"}

        async def fake_update(_session, memory_id, *_args, **_kwargs):
            if memory_id == 1:
                item1_in_update.set()
                await release_updates.wait()
            return True

        items = [
            {"id": 1, "category": "emails", "content": "one", "metadata": {}},
            {"id": 2, "category": "emails", "content": "two", "metadata": {}},
        ]

        with (
            patch.object(enrich_memory, "enrich_with_connection", side_effect=fake_enrich),
            patch.object(enrich_memory, "update_memory", side_effect=fake_update),
        ):
            t1 = asyncio.create_task(
                enrich_memory.process_item(object(), llm_sem, items[0], settings, runtime, backend_sem)
            )
            await asyncio.wait_for(item1_in_update.wait(), timeout=2.0)

            t2 = asyncio.create_task(
                enrich_memory.process_item(object(), llm_sem, items[1], settings, runtime, backend_sem)
            )
            # Item 2 must be able to acquire the single LLM slot while item 1 is still in update_memory.
            await asyncio.wait_for(item2_started_llm.wait(), timeout=2.0)

            release_updates.set()
            results = await asyncio.gather(t1, t2)

        self.assertEqual(results, ["SUCCESS", "SUCCESS"])
        self.assertEqual(llm_sem._value, 1)
        self.assertEqual(backend_sem._value, 2)

    async def test_backend_semaphore_bounds_concurrent_updates(self):
        llm_sem = asyncio.Semaphore(6)
        backend_sem = asyncio.Semaphore(2)
        settings = self._base_settings()
        runtime = enrich_memory.WorkerRuntime()
        active_updates = 0
        peak_updates = 0
        reached_cap = asyncio.Event()

        async def fake_enrich(_session, _runtime, item, _settings):
            return {"summary": f"summary {item['id']}"}

        async def fake_update(_session, _memory_id, *_args, **_kwargs):
            nonlocal active_updates, peak_updates
            active_updates += 1
            peak_updates = max(peak_updates, active_updates)
            if active_updates == 2:
                reached_cap.set()
            try:
                await asyncio.sleep(0.02)
                return True
            finally:
                active_updates -= 1

        items = [
            {"id": i, "category": "emails", "content": f"body {i}", "metadata": {}}
            for i in range(1, 7)
        ]

        with (
            patch.object(enrich_memory, "enrich_with_connection", side_effect=fake_enrich),
            patch.object(enrich_memory, "update_memory", side_effect=fake_update),
        ):
            results = await asyncio.gather(
                *(
                    enrich_memory.process_item(object(), llm_sem, item, settings, runtime, backend_sem)
                    for item in items
                )
            )

        self.assertEqual(results, ["SUCCESS"] * 6)
        self.assertTrue(reached_cap.is_set())
        self.assertEqual(peak_updates, 2)
        self.assertEqual(active_updates, 0)
        self.assertEqual(backend_sem._value, 2)

    async def test_process_item_without_backend_semaphore_stays_compatible(self):
        llm_sem = asyncio.Semaphore(1)
        settings = self._base_settings()
        runtime = enrich_memory.WorkerRuntime()
        item = {"id": 42, "category": "emails", "content": "hello", "metadata": {}}

        with (
            patch.object(enrich_memory, "enrich_with_connection", AsyncMock(return_value={"summary": "ok"})),
            patch.object(enrich_memory, "update_memory", AsyncMock(return_value=True)),
        ):
            result = await enrich_memory.process_item(object(), llm_sem, item, settings, runtime)

        self.assertEqual(result, "SUCCESS")
        self.assertEqual(llm_sem._value, 1)

    async def test_rate_limit_cancels_in_flight_backend_update(self):
        item1_in_update = asyncio.Event()
        item1_cancelled = asyncio.Event()
        never_set = asyncio.Event()
        statuses = []

        async def fake_fetch(_session, _settings, **_kwargs):
            return [
                {"id": 1, "category": "emails", "content": "a", "metadata": {}},
                {"id": 2, "category": "emails", "content": "b", "metadata": {}},
            ]

        async def fake_enrich(_session, _runtime, item, _settings):
            if item["id"] == 1:
                return {"summary": "s1"}
            await item1_in_update.wait()
            return "RATE_LIMIT"

        async def fake_update(_session, memory_id, *_args, **_kwargs):
            if memory_id == 1:
                item1_in_update.set()
                try:
                    await never_set.wait()
                except asyncio.CancelledError:
                    item1_cancelled.set()
                    raise
            return True

        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.object(enrich_memory, "STATUS_PATH", str(Path(tmpdir) / "status.json")),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings()),
                patch.object(enrich_memory, "fetch_pending_memories", side_effect=fake_fetch),
                patch.object(enrich_memory, "enrich_with_connection", side_effect=fake_enrich),
                patch.object(enrich_memory, "update_memory", side_effect=fake_update),
                patch.object(enrich_memory, "save_status", side_effect=statuses.append),
            ):
                processed = await enrich_memory.enrich_batch()

        self.assertFalse(processed)
        self.assertTrue(item1_cancelled.is_set())
        self.assertEqual(statuses[-1].get("status"), "deferred")

    async def test_cancellation_cancels_tasks_in_both_llm_and_backend_stages(self):
        item1_in_update = asyncio.Event()
        item2_in_llm = asyncio.Event()
        cancelled_stages = []
        never_set = asyncio.Event()

        async def fake_fetch(_session, _settings, **_kwargs):
            return [
                {"id": 1, "category": "emails", "content": "a", "metadata": {}},
                {"id": 2, "category": "emails", "content": "b", "metadata": {}},
            ]

        async def fake_enrich(_session, _runtime, item, _settings):
            if item["id"] == 1:
                return {"summary": "s1"}
            item2_in_llm.set()
            try:
                await never_set.wait()
            except asyncio.CancelledError:
                cancelled_stages.append("llm")
                raise

        async def fake_update(_session, _memory_id, *_args, **_kwargs):
            item1_in_update.set()
            try:
                await never_set.wait()
            except asyncio.CancelledError:
                cancelled_stages.append("backend")
                raise

        runtime = enrich_memory.WorkerRuntime()
        with tempfile.TemporaryDirectory() as tmpdir:
            with (
                patch.object(enrich_memory, "STATUS_PATH", str(Path(tmpdir) / "status.json")),
                patch.object(enrich_memory, "load_settings", return_value=self._base_settings()),
                patch.object(enrich_memory, "fetch_pending_memories", side_effect=fake_fetch),
                patch.object(enrich_memory, "enrich_with_connection", side_effect=fake_enrich),
                patch.object(enrich_memory, "update_memory", side_effect=fake_update),
            ):
                batch_task = asyncio.create_task(enrich_memory.enrich_batch(runtime))
                await asyncio.wait_for(
                    asyncio.gather(item1_in_update.wait(), item2_in_llm.wait()),
                    timeout=2.0,
                )
                batch_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(batch_task, timeout=2.0)
                await runtime.close()

        self.assertCountEqual(cancelled_stages, ["llm", "backend"])


if __name__ == "__main__":
    unittest.main()
