import asyncio
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch


spec = importlib.util.spec_from_file_location(
    "reflection_worker", Path(__file__).with_name("reflection_worker.py")
)
reflection_worker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = reflection_worker
spec.loader.exec_module(reflection_worker)


class ReflectionWorkerTests(unittest.TestCase):
    def test_is_eligible_for_reflection_filters_inactive_and_reflected(self):
        self.assertTrue(
            reflection_worker.is_eligible_for_reflection(
                {"id": 1, "document": "active", "metadata": {"lifecycle_status": "active"}}
            )
        )
        self.assertTrue(
            reflection_worker.is_eligible_for_reflection(
                {"id": 2, "document": "unset status", "metadata": {}}
            )
        )
        self.assertTrue(
            reflection_worker.is_eligible_for_reflection(
                {"id": 3, "document": "no metadata"}
            )
        )
        self.assertFalse(
            reflection_worker.is_eligible_for_reflection(
                {"id": 4, "document": "archived", "metadata": {"lifecycle_status": "archived"}}
            )
        )
        self.assertFalse(
            reflection_worker.is_eligible_for_reflection(
                {"id": 5, "document": "forgotten", "metadata": {"lifecycle_status": "forgotten"}}
            )
        )
        self.assertFalse(
            reflection_worker.is_eligible_for_reflection(
                {"id": 6, "document": "already reflected", "metadata": {"lifecycle_status": "active", "reflected": True}}
            )
        )

    def test_worker_loop_excludes_archived_and_forgotten_from_synthesis_and_updates(self):
        memories = [
            {"id": 1, "document": "active 1", "metadata": {"lifecycle_status": "active"}},
            {"id": 2, "document": "active 2", "metadata": {"lifecycle_status": "active"}},
            {"id": 3, "document": "unset 3", "metadata": {}},
            {"id": 4, "document": "unset 4", "metadata": None},
            {"id": 5, "document": "active 5", "metadata": {"lifecycle_status": "active"}},
            {"id": 6, "document": "archived note", "metadata": {"lifecycle_status": "archived"}},
            {"id": 7, "document": "forgotten note", "metadata": {"lifecycle_status": "forgotten"}},
            {"id": 8, "document": "reflected note", "metadata": {"lifecycle_status": "active", "reflected": True}},
        ]

        synth_mock = AsyncMock(return_value="Synthesized active themes")
        store_mock = MagicMock()
        post_mock = MagicMock()

        async def stop_after_one_pass(_seconds):
            raise asyncio.CancelledError()

        with patch.object(reflection_worker, "get_memories", return_value=memories), patch.object(
            reflection_worker, "synthesize_memories", synth_mock
        ), patch.object(
            reflection_worker, "store_reflection", store_mock
        ), patch.object(
            reflection_worker.requests, "post", post_mock
        ), patch.object(
            reflection_worker.asyncio, "sleep", side_effect=stop_after_one_pass
        ):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(reflection_worker.worker_loop())

        synth_mock.assert_awaited_once()
        synthesized_ids = [m["id"] for m in synth_mock.call_args[0][0]]
        self.assertEqual(synthesized_ids, [1, 2, 3, 4, 5])

        store_mock.assert_called_once_with("Synthesized active themes", ["1", "2", "3", "4", "5"])

        updated_ids = [call.kwargs["json"]["id"] for call in post_mock.call_args_list]
        self.assertEqual(updated_ids, [1, 2, 3, 4, 5])

    def test_inactive_records_do_not_count_toward_minimum_threshold(self):
        memories = [
            {"id": 1, "document": "active 1", "metadata": {"lifecycle_status": "active"}},
            {"id": 2, "document": "active 2", "metadata": {}},
            {"id": 3, "document": "archived 1", "metadata": {"lifecycle_status": "archived"}},
            {"id": 4, "document": "archived 2", "metadata": {"lifecycle_status": "archived"}},
            {"id": 5, "document": "forgotten 1", "metadata": {"lifecycle_status": "forgotten"}},
            {"id": 6, "document": "forgotten 2", "metadata": {"lifecycle_status": "forgotten"}},
        ]

        synth_mock = AsyncMock(return_value="Should not run")
        store_mock = MagicMock()
        post_mock = MagicMock()

        with patch.object(reflection_worker, "get_memories", return_value=memories), patch.object(
            reflection_worker, "synthesize_memories", synth_mock
        ), patch.object(
            reflection_worker, "store_reflection", store_mock
        ), patch.object(
            reflection_worker.requests, "post", post_mock
        ):
            asyncio.run(reflection_worker.run_reflection_pass())

        synth_mock.assert_not_awaited()
        store_mock.assert_not_called()
        post_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
