import asyncio
from unittest.mock import AsyncMock, patch

import pytest
import requests

import reflection_worker as worker


def test_reflection_is_scoped_and_skips_temporary_or_hidden_rows():
    metadata = [
        {"project": "a"}, {"repo": "b"}, {}, {"project": "a", "reflected": "True"},
        {"project": "a", "source": "reflection_worker"}, {"project": "b", "retention": "ephemeral"},
        {"project": "a", "lifecycle_status": "forgotten"}, {"project": "b", "lifecycle_status": "archived"},
    ]
    rows = [{"metadata": meta} for meta in metadata]
    assert worker.reflection_groups(rows) == {"a": rows[:1], "b": rows[1:2]}


def test_failed_synthesis_store_does_not_mark_inputs():
    rows = [{"id": i, "metadata": {"project": "a"}} for i in range(5)]
    with (patch.object(worker, "get_memories", return_value=rows),
          patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
          patch.object(worker.requests, "post") as post):
        post.return_value.raise_for_status.side_effect = requests.HTTPError()
        with pytest.raises(requests.HTTPError):
            asyncio.run(worker.reflection_pass())
        post.assert_called_once()
        assert post.call_args.kwargs["json"]["metadata"]["project"] == "a"


def test_synthesis_bounds_each_document(monkeypatch):
    monkeypatch.setattr(worker, "NVIDIA_API_KEY", "test")
    with patch.object(worker.requests, "post") as post:
        asyncio.run(worker.synthesize_memories([{"id": 1, "document": "x" * 2000}]))
        assert "x" * 1001 not in post.call_args.kwargs["json"]["messages"][0]["content"]
