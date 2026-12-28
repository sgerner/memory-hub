import asyncio
import logging
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

import reflection_worker as worker
from prune_notes import HOOK_SOURCES, is_status_report, is_status_report_candidate

NOW = 1_800_000_000
STATUS_NOTE = "User goal: merge it\nOutcome: Merged PR 12 and deleted the local branch.\nFuture agent value: Preserves a decision."


def _mock_response(status_code=200, payload=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload if payload is not None else {}
    if status_code >= 400:
        err = requests.HTTPError(f"{status_code} error", response=resp)
        resp.raise_for_status.side_effect = err
    return resp


def _fake_memorex_get(store, recorded_calls):
    """Simulate memorex-api GET /memories/agent with its 422 validation rules."""

    def fake_get(url, params=None, headers=None, timeout=30):
        assert url.endswith("/memories/agent")
        params = dict(params or {})
        recorded_calls.append(params)

        include_document = str(params.get("include_document", "true")).lower() != "false"
        if not include_document and "document_max_chars" in params:
            return _mock_response(422, {"detail": "Cannot combine include_document=false with document_max_chars"})

        if "ids" in params:
            if "before_id" in params or int(params.get("offset", 0)) != 0:
                return _mock_response(422, {"detail": "Cannot combine ids with before_id or offset"})
            raw_ids = [int(tok) for tok in str(params["ids"]).split(",") if tok.strip()]
            if len(raw_ids) > 250:
                return _mock_response(422, {"detail": "ids may contain at most 250 integer IDs"})
            id_set = set(raw_ids)
            rows = [r for r in sorted(store, key=lambda x: x["id"], reverse=True) if r["id"] in id_set]
        else:
            before_id = params.get("before_id")
            source = params.get("source")
            exclude_retention = params.get("exclude_retention")
            limit = int(params.get("limit", 50))
            rows = []
            for row in sorted(store, key=lambda x: x["id"], reverse=True):
                if before_id is not None and row["id"] >= before_id:
                    continue
                meta = row.get("metadata") or {}
                if params.get("include_inactive") == "false" and (meta.get("lifecycle_status") or "active") != "active":
                    continue
                if source is not None and meta.get("source") != source:
                    continue
                if exclude_retention is not None and meta.get("retention") == exclude_retention:
                    continue
                rows.append(row)
                if len(rows) >= limit:
                    break

        payload_rows = []
        for row in rows:
            if include_document:
                doc = row.get("document")
                if params.get("document_max_chars") is not None and doc is not None:
                    doc = doc[: int(params["document_max_chars"])]
                payload_rows.append({"id": row["id"], "document": doc, "metadata": dict(row.get("metadata") or {})})
            else:
                payload_rows.append({"id": row["id"], "metadata": dict(row.get("metadata") or {})})
        return _mock_response(200, {"success": True, "memories": payload_rows})

    return fake_get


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
        note(memory_kind="synthesis"),
        note(restored_at="2026-12-01T00:00:00+00:00"),
        note(restore_reason="Manually restored"),
        note(lifecycle_status="archived"),
        note("Outcome: Merged PR 12 because the old proxy dropped long requests."),
        note(enrichment_title="Must keep this convention"),
        note(enrichment_summary="Deploys must wait for the migration."),
        note("Outcome: The totals page shows net sales."),
    ],
)
def test_other_notes_are_kept(memory):
    assert not is_status_report(memory, NOW)


def test_prune_archives_matches_and_continues_after_a_failed_update():
    old = str(time.time() - 30 * 86400)
    rows = [note(id=3, created_at=old), note(id=2, created_at=old), note("Outcome: Always merge last.", id=1, created_at=old)]
    metadata_rows = [{"id": r["id"], "metadata": dict(r["metadata"])} for r in rows]
    failed = MagicMock()
    failed.raise_for_status.side_effect = requests.HTTPError()
    session = MagicMock()

    def fake_post(url, json=None, headers=None, timeout=30):
        return failed if json["id"] == "3" else MagicMock()

    session.post.side_effect = fake_post
    with (
        patch.object(
            worker,
            "get_memories",
            side_effect=[(metadata_rows, None), (rows, None), ([], None), ([], None)],
        ),
        patch.object(worker, "http_session", session),
    ):
        assert worker.prune_status_notes() == 1
    assert {call.kwargs["json"]["id"] for call in session.post.call_args_list} == {"3", "2"}
    assert len(session.post.call_args_list) == 2
    assert all(
        call.kwargs["json"]["metadata"]["lifecycle_status"] == "archived"
        for call in session.post.call_args_list
    )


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
        asyncio.run(worker.worker_loop(AsyncMock()))
    assert prune.call_count == 2


def test_prune_scan_sends_exclude_retention_and_include_document_false_without_document_max_chars():
    old = str(time.time() - 30 * 86400)
    store = [note(id=10, source="codex-hook", created_at=old)]
    get_calls = []
    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, get_calls)
    session.post.return_value = _mock_response(200, {"success": True})

    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes() == 1

    scan_calls = [params for params in get_calls if "ids" not in params]
    batch_calls = [params for params in get_calls if "ids" in params]

    assert len(scan_calls) == len(HOOK_SOURCES)
    for params in scan_calls:
        assert params["exclude_retention"] == "durable"
        assert params["include_document"] == "false"
        assert "document_max_chars" not in params

    assert len(batch_calls) == 1
    assert batch_calls[0]["ids"] == "10"
    assert "before_id" not in batch_calls[0]
    assert "offset" not in batch_calls[0]
    assert "document_max_chars" not in batch_calls[0]
    assert batch_calls[0].get("include_document", "true") != "false"


def test_protected_and_lesson_metadata_notes_never_trigger_batch_ids_fetch():
    now = time.time()
    old = str(now - 30 * 86400)
    recent = str(now - 86400)
    store = [
        note(id=10, created_at=old, retention="durable"),
        note(id=9, created_at=recent),
        note(id=8, created_at=old, restored_at="2026-12-01T00:00:00+00:00"),
        note(id=7, created_at=old, restore_reason="User restored"),
        note(id=6, created_at=old, memory_kind="preference"),
        note(id=5, created_at=old, memory_kind="synthesis"),
        note(id=4, created_at=old, enrichment_summary="Deploys must wait for migrations."),
        note(id=3, created_at=old, enrichment_title="Avoid force-pushing shared branches"),
    ]
    get_calls = []
    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, get_calls)
    session.post.return_value = _mock_response(200, {"success": True})

    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes() == 0

    batch_calls = [params for params in get_calls if "ids" in params]
    assert batch_calls == []
    session.post.assert_not_called()


def test_prune_pages_past_the_notes_it_archives_without_skipping_any(monkeypatch):
    monkeypatch.setattr(worker, "MEMORY_PAGE_SIZE", 2)
    old = str(time.time() - 30 * 86400)
    store = [note(id=i, created_at=old) for i in range(1, 6)]
    get_calls = []
    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, get_calls)
    archived_ids = []
    lock = threading.Lock()

    def fake_post(url, json=None, headers=None, timeout=30):
        with lock:
            archived_ids.append(int(json["id"]))
            store[int(json["id"]) - 1]["metadata"].update(json["metadata"])
        return _mock_response(200, {"success": True})

    session.post.side_effect = fake_post
    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes() == 5

    assert len(archived_ids) == 5
    assert set(archived_ids) == {1, 2, 3, 4, 5}
    assert set(archived_ids[:2]) == {4, 5}
    assert set(archived_ids[2:4]) == {2, 3}
    assert archived_ids[4:] == [1]
    codex_scan_cursors = [
        params.get("before_id")
        for params in get_calls
        if params.get("source") == "codex-hook" and "ids" not in params
    ]
    assert codex_scan_cursors == [None, 4, 2]


def test_prune_stops_before_archiving_when_documents_cannot_be_loaded():
    store = [note(id=1, created_at=str(time.time() - 30 * 86400))]
    base_get = _fake_memorex_get(store, [])

    def failing_batch_get(url, params=None, headers=None, timeout=30):
        if params and "ids" in params:
            return _mock_response(503, {"detail": "temporary outage"})
        return base_get(url, params=params, headers=headers, timeout=timeout)

    session = MagicMock()
    session.get.side_effect = failing_batch_get
    with patch.object(worker, "http_session", session):
        with pytest.raises(requests.HTTPError):
            worker.prune_status_notes()
    session.post.assert_not_called()


def test_two_phase_prune_matches_is_status_report_including_long_late_lesson_notes():
    now = time.time()
    old = str(now - 30 * 86400)
    recent = str(now - 3600)
    long_late_lesson = (
        "Outcome: Merged PR 42 and deleted the local branch.\n"
        + ("Details: routine cleanup step.\n" * 60)
        + "Note: We must never skip this migration because production depends on it.\n"
        + "Future agent value: Preserves a decision."
    )
    assert len(long_late_lesson) > 1000
    long_pure_status = (
        "Outcome: Merged PR 43 and deleted the local branch.\n"
        + ("Details: routine cleanup step.\n" * 60)
        + "Future agent value: Preserves a decision because of policy."
    )
    assert len(long_pure_status) > 1000

    store = [
        note(long_late_lesson, id=101, created_at=old),
        note(long_pure_status, id=102, created_at=old),
        note("Outcome: Merged PR 44 and cleaned up the worktree.", id=103, created_at=old),
        note("Outcome: Updated chart colors.", id=104, created_at=old),
        note(id=105, created_at=old, enrichment_summary="Root cause was a stale lock."),
        note(id=106, created_at=old, retention="durable"),
        note(id=107, created_at=recent),
        note(id=108, created_at=old, memory_kind="preference"),
        note(id=109, created_at=old, memory_kind="synthesis"),
        note(id=110, created_at=old, restored_at="2026-12-01T00:00:00+00:00"),
    ]
    expected_archived = {row["id"] for row in store if is_status_report(row, now)}
    assert expected_archived == {102, 103}

    # Candidate pre-filter must be a superset of is_status_report on every row.
    for row in store:
        if is_status_report(row, now):
            assert is_status_report_candidate(row, now)

    archived_ids = set()
    get_calls = []
    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, get_calls)

    def fake_post(url, json=None, headers=None, timeout=30):
        archived_ids.add(int(json["id"]))
        return _mock_response(200, {"success": True})

    session.post.side_effect = fake_post

    with patch.object(worker, "http_session", session):
        count = worker.prune_status_notes()

    assert count == len(expected_archived)
    assert archived_ids == expected_archived
    # Long late-lesson note (101) was fetched untruncated and NOT archived.
    assert 101 not in archived_ids


def test_prune_status_notes_enforces_concurrency_cap():
    cap = 4
    old = str(time.time() - 30 * 86400)
    store = [note(id=i, created_at=old) for i in range(1, 21)]
    get_calls = []
    in_flight = 0
    max_in_flight = 0
    completed = []
    lock = threading.Lock()

    def fake_post(url, json=None, headers=None, timeout=30):
        nonlocal in_flight, max_in_flight
        assert url.endswith("/update")
        with lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
        time.sleep(0.03)
        with lock:
            in_flight -= 1
            completed.append(int(json["id"]))
        return _mock_response(200, {"success": True})

    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, get_calls)
    session.post.side_effect = fake_post

    with patch.object(worker, "http_session", session):
        archived = worker.prune_status_notes(concurrency=cap)

    assert archived == 20
    assert set(completed) == set(range(1, 21))
    assert 1 < max_in_flight <= cap


def test_prune_status_notes_respects_configured_concurrency_cap(monkeypatch):
    cap = 3
    monkeypatch.setattr(worker, "REFLECTION_UPDATE_CONCURRENCY", cap)
    old = str(time.time() - 30 * 86400)
    store = [note(id=i, created_at=old) for i in range(1, 13)]
    get_calls = []
    in_flight = 0
    max_in_flight = 0
    completed = []
    lock = threading.Lock()

    def fake_post(url, json=None, headers=None, timeout=30):
        nonlocal in_flight, max_in_flight
        assert url.endswith("/update")
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.025)
        with lock:
            in_flight -= 1
            completed.append(int(json["id"]))
        return _mock_response(200, {"success": True})

    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, get_calls)
    session.post.side_effect = fake_post

    with patch.object(worker, "http_session", session):
        archived = worker.prune_status_notes()

    assert archived == 12
    assert set(completed) == set(range(1, 13))
    assert 1 < max_in_flight <= cap


def test_prune_status_notes_isolates_concurrent_failures_and_logs_warnings(caplog):
    old = str(time.time() - 30 * 86400)
    store = [note(id=i, created_at=old) for i in range(1, 11)]
    get_calls = []
    attempted = []
    payloads = {}
    lock = threading.Lock()

    def fake_post(url, json=None, headers=None, timeout=30):
        row_id = int(json["id"])
        with lock:
            attempted.append(row_id)
            payloads[row_id] = json
        if row_id == 2:
            return _mock_response(503, {"detail": "service unavailable"})
        if row_id == 5:
            raise requests.ConnectionError("transient reset")
        if row_id == 8:
            raise requests.Timeout("timed out")
        return _mock_response(200, {"success": True})

    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, get_calls)
    session.post.side_effect = fake_post

    with (
        patch.object(worker, "http_session", session),
        caplog.at_level(logging.WARNING, logger=worker.logger.name),
    ):
        archived = worker.prune_status_notes(concurrency=4)

    assert set(attempted) == set(range(1, 11))
    assert archived == 7
    warning_messages = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert any("Could not archive memory 2: HTTPError" in msg for msg in warning_messages)
    assert any("Could not archive memory 5: ConnectionError" in msg for msg in warning_messages)
    assert any("Could not archive memory 8: Timeout" in msg for msg in warning_messages)
    for row_id in range(1, 11):
        meta = payloads[row_id]["metadata"]
        assert payloads[row_id]["category"] == "agent"
        assert meta["lifecycle_status"] == "archived"
        assert meta["archived_at"]
        assert meta["archive_reason"] == "Automatic note that only reports finished work"
        assert meta["archived_by"] == "memory-pruner"
        assert meta["modified_by"] == "memory-pruner"
