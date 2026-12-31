import asyncio
import json
import logging
import os
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

import prune_notes
import reflection_worker as worker
from prune_notes import HOOK_SOURCES, MIN_AGE_SECONDS, is_status_report, is_status_report_candidate

NOW = 1_800_000_000
STATUS_NOTE = "User goal: merge it\nOutcome: Merged PR 12 and deleted the local branch.\nFuture agent value: Preserves a decision."


@pytest.fixture(autouse=True)
def _isolate_prune_state_path(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "PRUNE_STATE_PATH", str(tmp_path / "prune-state.json"))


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


def test_prune_watermark_benchmark_skips_kept_notes_on_second_pass(tmp_path):
    """Regression benchmark: 5,000 kept notes take 1 list call/source and 0 batch calls on Pass 2."""
    state_path = tmp_path / "prune-state.json"
    old = str(time.time() - 30 * 86400)
    # Body matches LESSON while metadata does not, so is_status_report_candidate is True but is_status_report is False.
    kept_body = "Outcome: Merged PR 99 because the proxy dropped long requests."
    store = [note(kept_body, id=i, source="codex-hook", created_at=old) for i in range(1, 5001)]

    pass1_calls = []
    session1 = MagicMock()
    session1.get.side_effect = _fake_memorex_get(store, pass1_calls)
    session1.post.return_value = _mock_response(200, {"success": True})

    with patch.object(worker, "http_session", session1):
        assert worker.prune_status_notes(state_path=state_path) == 0

    pass1_list_calls = [params for params in pass1_calls if "ids" not in params]
    pass1_batch_calls = [params for params in pass1_calls if "ids" in params]
    # 5,000 is an exact multiple of MEMORY_PAGE_SIZE (250): 20 full pages + 1 empty EOF page for codex-hook.
    assert len(pass1_list_calls) == 21 + (len(HOOK_SOURCES) - 1)
    assert len(pass1_batch_calls) == 20
    session1.post.assert_not_called()

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["rule_version"] == str(prune_notes.RULE_VERSION)
    assert saved["sources"]["codex-hook"]["last_pruned_id"] == 5000

    pass2_calls = []
    session2 = MagicMock()
    session2.get.side_effect = _fake_memorex_get(store, pass2_calls)
    session2.post.return_value = _mock_response(200, {"success": True})

    with patch.object(worker, "http_session", session2):
        assert worker.prune_status_notes(state_path=state_path) == 0

    pass2_list_calls = [params for params in pass2_calls if "ids" not in params]
    pass2_batch_calls = [params for params in pass2_calls if "ids" in params]
    assert len(pass2_list_calls) == len(HOOK_SOURCES)
    assert pass2_batch_calls == []
    assert len(pass2_calls) < len(pass1_calls)
    session2.post.assert_not_called()


def test_prune_young_note_skipped_on_pass_1_and_archived_after_aging(tmp_path):
    state_path = tmp_path / "prune-state.json"
    t1 = float(NOW)
    old_ts = str(t1 - 30 * 86400)
    young_ts = str(t1 - 2 * 86400)
    store = [
        note("Outcome: Kept because of policy.", id=10, source="codex-hook", created_at=old_ts),
        note(STATUS_NOTE, id=11, source="codex-hook", created_at=young_ts),
        # Out-of-order older note above the young note must not pull watermark past id=11.
        note("Outcome: Kept because of policy.", id=12, source="codex-hook", created_at=old_ts),
    ]
    archived_ids = []

    def fake_post(url, json=None, headers=None, timeout=30):
        row_id = int(json["id"])
        archived_ids.append(row_id)
        for row in store:
            if row["id"] == row_id:
                row["metadata"].update(json["metadata"])
        return _mock_response(200, {"success": True})

    pass1_calls = []
    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, pass1_calls)
    session.post.side_effect = fake_post

    with (
        patch.object(worker, "http_session", session),
        patch.object(worker.time, "time", return_value=t1),
    ):
        assert worker.prune_status_notes(state_path=state_path) == 0

    assert archived_ids == []
    saved_after_pass1 = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved_after_pass1["sources"]["codex-hook"]["last_pruned_id"] == 10

    # Advance clock by 6 days so id=11 (originally 2 days old) is now 8 days old (> MIN_AGE_SECONDS).
    t2 = t1 + 6 * 86400
    pass2_calls = []
    session.get.side_effect = _fake_memorex_get(store, pass2_calls)

    with (
        patch.object(worker, "http_session", session),
        patch.object(worker.time, "time", return_value=t2),
    ):
        assert worker.prune_status_notes(state_path=state_path) == 1

    assert archived_ids == [11]
    saved_after_pass2 = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved_after_pass2["sources"]["codex-hook"]["last_pruned_id"] == 12
    # id=10 was at the watermark and must not have been re-fetched in the batch call on Pass 2.
    batch_calls = [params["ids"] for params in pass2_calls if "ids" in params]
    assert batch_calls == ["12,11"]


def test_prune_failed_archive_retries_on_next_pass_without_advancing_past_failed_id(tmp_path):
    state_path = tmp_path / "prune-state.json"
    old = str(time.time() - 30 * 86400)
    store = [
        note("Outcome: Kept because of policy.", id=1, source="codex-hook", created_at=old),
        note(STATUS_NOTE, id=2, source="codex-hook", created_at=old),
        note(STATUS_NOTE, id=3, source="codex-hook", created_at=old),
    ]
    fail_id_2 = True
    archived_ids = []

    def fake_post(url, json=None, headers=None, timeout=30):
        row_id = int(json["id"])
        if row_id == 2 and fail_id_2:
            return _mock_response(503, {"detail": "temporary outage"})
        archived_ids.append(row_id)
        for row in store:
            if row["id"] == row_id:
                row["metadata"].update(json["metadata"])
        return _mock_response(200, {"success": True})

    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, [])
    session.post.side_effect = fake_post

    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes(state_path=state_path) == 1

    assert archived_ids == [3]
    saved_after_pass1 = json.loads(state_path.read_text(encoding="utf-8"))
    # Watermark may advance to id=1 (strictly below failed id=2), never past id=2.
    assert saved_after_pass1["sources"]["codex-hook"]["last_pruned_id"] == 1

    fail_id_2 = False
    pass2_calls = []
    session.get.side_effect = _fake_memorex_get(store, pass2_calls)
    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes(state_path=state_path) == 1

    assert archived_ids == [3, 2]
    saved_after_pass2 = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved_after_pass2["sources"]["codex-hook"]["last_pruned_id"] == 2


def test_prune_worker_restart_preserves_watermarks_from_state_file(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "MEMORY_PAGE_SIZE", 2)
    state_path = tmp_path / "prune-state.json"
    old = str(time.time() - 30 * 86400)
    kept_body = "Outcome: Merged PR 10 because of a production policy."
    store = [
        note(kept_body, id=1, source="codex-hook", created_at=old),
        note(kept_body, id=2, source="codex-hook", created_at=old),
        note(kept_body, id=3, source="codex-hook", created_at=old),
        note(kept_body, id=4, source="codex-hook", created_at=old),
        note(kept_body, id=10, source="claude-hook", created_at=old),
    ]

    # Pre-populate persisted state as if written before a worker restart.
    state_path.write_text(
        json.dumps(
            {
                "rule_version": str(prune_notes.RULE_VERSION),
                "sources": {
                    "codex-hook": {"last_pruned_id": 4},
                    "claude-hook": {"last_pruned_id": 10},
                },
            }
        ),
        encoding="utf-8",
    )
    # Add one newly aged status note above codex-hook's watermark.
    store.append(note(STATUS_NOTE, id=5, source="codex-hook", created_at=old))

    get_calls = []
    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, get_calls)
    session.post.return_value = _mock_response(200, {"success": True})

    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes(state_path=state_path) == 1

    # Stopped at boundary page without fetching pages 2..3 for codex-hook.
    codex_list_calls = [p for p in get_calls if "ids" not in p and p.get("source") == "codex-hook"]
    assert len(codex_list_calls) == 1
    batch_calls = [p for p in get_calls if "ids" in p]
    assert [p["ids"] for p in batch_calls] == ["5"]
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["sources"]["codex-hook"]["last_pruned_id"] == 5
    assert saved["sources"]["claude-hook"]["last_pruned_id"] == 10


def test_prune_rule_version_change_resets_watermarks_and_rescans_once(tmp_path, monkeypatch):
    state_path = tmp_path / "prune-state.json"
    old = str(time.time() - 30 * 86400)
    kept_body = "Outcome: Merged PR 55 because of a convention."
    store = [note(kept_body, id=i, source="codex-hook", created_at=old) for i in range(1, 6)]

    # Seed state with an older rule_version and watermark already at 5.
    state_path.write_text(
        json.dumps(
            {
                "rule_version": "0",
                "sources": {"codex-hook": {"last_pruned_id": 5}},
            }
        ),
        encoding="utf-8",
    )

    pass1_calls = []
    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, pass1_calls)
    session.post.return_value = _mock_response(200, {"success": True})

    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes(state_path=state_path) == 0

    # Full rescan happened on Pass 1 because rule_version changed.
    assert [p["ids"] for p in pass1_calls if "ids" in p] == ["5,4,3,2,1"]
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["rule_version"] == str(prune_notes.RULE_VERSION)
    assert saved["sources"]["codex-hook"]["last_pruned_id"] == 5

    # Pass 2 with same rule_version skips historical notes.
    pass2_calls = []
    session.get.side_effect = _fake_memorex_get(store, pass2_calls)
    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes(state_path=state_path) == 0
    assert [p for p in pass2_calls if "ids" in p] == []

    # Bumping RULE_VERSION triggers another one-time full rescan.
    monkeypatch.setattr(prune_notes, "RULE_VERSION", "2")
    pass3_calls = []
    session.get.side_effect = _fake_memorex_get(store, pass3_calls)
    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes(state_path=state_path) == 0
    assert [p["ids"] for p in pass3_calls if "ids" in p] == ["5,4,3,2,1"]
    assert json.loads(state_path.read_text(encoding="utf-8"))["rule_version"] == "2"


def test_prune_handles_missing_corrupt_and_unwritable_state_gracefully(tmp_path, caplog):
    old = str(time.time() - 30 * 86400)
    store = [note(STATUS_NOTE, id=1, source="codex-hook", created_at=old)]

    # 1. Corrupt JSON file falls back to full scan and rebuilds state.
    corrupt_path = tmp_path / "corrupt-state.json"
    corrupt_path.write_text("{not valid json", encoding="utf-8")

    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, [])
    session.post.return_value = _mock_response(200, {"success": True})

    with (
        patch.object(worker, "http_session", session),
        caplog.at_level(logging.WARNING, logger=worker.logger.name),
    ):
        assert worker.prune_status_notes(state_path=corrupt_path) == 1

    assert any("Could not load prune state" in rec.getMessage() for rec in caplog.records)
    rebuilt = json.loads(corrupt_path.read_text(encoding="utf-8"))
    assert rebuilt["sources"]["codex-hook"]["last_pruned_id"] == 1

    # 2. Unwritable path (target is an existing directory) logs warning without crashing.
    caplog.clear()
    unwritable_dir = tmp_path / "dir-as-file"
    unwritable_dir.mkdir()
    with (
        patch.object(worker, "http_session", session),
        caplog.at_level(logging.WARNING, logger=worker.logger.name),
    ):
        assert worker.prune_status_notes(state_path=unwritable_dir) == 1

    assert any("Could not save prune state" in rec.getMessage() for rec in caplog.records)
    assert not os.path.exists(f"{unwritable_dir}.tmp")


def test_prune_does_not_advance_watermark_when_page_cap_is_hit(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "MEMORY_PAGE_SIZE", 2)
    monkeypatch.setattr(worker, "MAX_MEMORY_PAGES", 1)
    state_path = tmp_path / "prune-state.json"
    old = str(time.time() - 30 * 86400)
    kept_body = "Outcome: Kept because of policy."
    # 3 notes with page size 2 and page cap 1 leaves id=1 unscanned on page 2.
    store = [note(kept_body, id=i, source="codex-hook", created_at=old) for i in range(1, 4)]

    session = MagicMock()
    session.get.side_effect = _fake_memorex_get(store, [])
    session.post.return_value = _mock_response(200, {"success": True})

    with patch.object(worker, "http_session", session):
        assert worker.prune_status_notes(state_path=state_path) == 0

    assert not state_path.exists()

