import unittest
from unittest.mock import patch

import reflection_worker


class ReflectionWorkerTests(unittest.TestCase):
    def test_store_reflection_includes_canonical_metadata_fields(self):
        with patch.object(reflection_worker.requests, "post") as mock_post:
            reflection_worker.store_reflection("Synthesized insight", ["1", "2"])

        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertTrue(args[0].endswith("/remember"))
        payload = kwargs["json"]
        self.assertEqual(payload["content"], "Synthesized insight")
        self.assertEqual(payload["category"], "agent")
        self.assertEqual(payload["related_to"], ["1", "2"])
        self.assertEqual(
            payload["metadata"],
            {
                "kind": "synthesis",
                "memory_kind": "synthesis",
                "source": "reflection_worker",
                "created_by": "reflection_worker",
            },
        )


if __name__ == "__main__":
    unittest.main()
