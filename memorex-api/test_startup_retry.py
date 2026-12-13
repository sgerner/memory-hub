import asyncio
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ["RERANKER_ENABLED"] = "false"
os.environ["REDIS_URL"] = ""

spec = importlib.util.spec_from_file_location("api_startup_under_test", Path(__file__).with_name("main.py"))
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class StartupRetryTests(unittest.TestCase):
    def test_retries_transient_operational_error_then_succeeds(self):
        fake_pool = MagicMock()
        fake_thread = MagicMock()

        with (
            patch.object(api, "DB_STARTUP_MAX_ATTEMPTS", 4),
            patch.object(api, "DB_STARTUP_RETRY_DELAY_SECONDS", 0.5),
            patch.object(
                api,
                "ThreadedConnectionPool",
                side_effect=[
                    api.psycopg2.OperationalError("the database system is starting up"),
                    api.psycopg2.OperationalError("connection refused"),
                    fake_pool,
                ],
            ) as pool_cls,
            patch.object(api.asyncio, "sleep", new=AsyncMock()) as sleep_mock,
            patch.object(api.threading, "Thread", return_value=fake_thread) as thread_cls,
        ):
            asyncio.run(api.bootstrap_background_tasks())

        self.assertIs(api.db_pool, fake_pool)
        self.assertEqual(pool_cls.call_count, 3)
        self.assertEqual(sleep_mock.await_count, 2)
        sleep_mock.assert_awaited_with(0.5)
        thread_cls.assert_called_once()
        fake_thread.start.assert_called_once()

    def test_raises_after_exhausting_max_attempts(self):
        with (
            patch.object(api, "DB_STARTUP_MAX_ATTEMPTS", 3),
            patch.object(api, "DB_STARTUP_RETRY_DELAY_SECONDS", 0.25),
            patch.object(
                api,
                "ThreadedConnectionPool",
                side_effect=api.psycopg2.OperationalError("connection refused"),
            ) as pool_cls,
            patch.object(api.asyncio, "sleep", new=AsyncMock()) as sleep_mock,
            patch.object(api.threading, "Thread") as thread_cls,
        ):
            with self.assertRaises(api.psycopg2.OperationalError):
                asyncio.run(api.bootstrap_background_tasks())

        self.assertEqual(pool_cls.call_count, 3)
        self.assertEqual(sleep_mock.await_count, 2)
        thread_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
