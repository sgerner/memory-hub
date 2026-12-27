import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

import reflection_worker as worker
from prune_notes import is_status_report

NOW = 1_800_000_000
STATUS_NOTE = "User goal: merge it\nOutcome: Merged PR 12 and deleted the local branch.\nFuture agent value: Preserves a decision."


def note(document=STATUS_NOTE, id=1, **metadata):
    base = {"source": "codex-hook", "created_at": str(NOW - 30 * 86400), "lifecycle_status": "active"}
    return {"id": id, "document": document, "metadata": {**base, **metadata}}


def test_old_automatic_status_report_is_pruned():
    assert is_status_report(note(), NOW)


@pytest.mark.parametrize(
    "memory",
    [
        note(source="agent"),
        note(created_at=str(NOW - 86400)),
        note(created_at=None),
        note(retention="durable"),
        note(memory_kind="preference"),
        note(restored_at="2026-12-01T00:00:00+00:00"),
        note(lifecycle_status="archived"),
        note("Outcome: Merged PR 12 because the old proxy dropped long requests."),
        note(enrichment_summary="Deploys must wait for the migration."),
        note("Outcome: The totals page shows net sales."),
    ],
)
def test_other_notes_are_kept(memory):
    assert not is_status_report(memory, NOW)


def test_prune_archives_matches_and_continues_after_a_failed_update():
    old = str(time.time() - 30 * 86400)
    rows = [note(id=3, created_at=old), note(id=2, created_at=old), note("Outcome: Always merge last.", id=1, created_at=old)]
    failed = MagicMock()
    failed.raise_for_status.side_effect = requests.HTTPError()
    session = MagicMock()
    session.post.side_effect = [failed, MagicMock()]
    with (
        patch.object(worker, "get_memories", side_effect=[(rows, None), ([], None), ([], None)]),
        patch.object(worker, "http_session", session),
    ):
        assert worker.prune_status_notes() == 1
    assert [call.kwargs["json"]["id"] for call in session.post.call_args_list] == ["3", "2"]
    assert session.post.call_args.kwargs["json"]["metadata"]["lifecycle_status"] == "archived"


def test_worker_prunes_once_a_day_and_retries_after_an_outage():
    sleeps = AsyncMock(side_effect=[None, None, asyncio.CancelledError()])
    prune = MagicMock(side_effect=[requests.ConnectionError(), 0])
    with (
        patch.object(worker, "http_session", MagicMock()),
        patch.object(worker, "prune_status_notes", prune),
        patch.object(worker, "reflection_pass", AsyncMock()),
        patch.object(worker.asyncio, "sleep", sleeps),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(worker.worker_loop())
    assert prune.call_count == 2
