import asyncio
import json as json_lib
import logging
import re
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

import reflection_worker as worker


@pytest.fixture(autouse=True)
def _reset_worker_cursor():
    worker.reset_candidate_cursor()
    worker.close_worker_executor()
    yield
    worker.reset_candidate_cursor()
    worker.close_worker_executor()


_RELATED_URL_RE = re.compile(r"/memories/agent/([^/]+)/related$")


def _related_ids(value):
    if isinstance(value, str):
        value = json_lib.loads(value)
    return {str(item) for item in value or []}


def _related_response(store, url, params=None):
    match = _RELATED_URL_RE.search(url)
    assert match, f"Expected /memories/agent/<id>/related URL, got {url}"
    target_id = match.group(1)
    params = params or {}
    limit = int(params.get("limit", 50))
    include_inactive = str(params.get("include_inactive", "false")).lower() == "true"

    target_row = next((row for row in store if str(row["id"]) == target_id), None)
    if target_row is None:
        return _mock_response(404, {"detail": "Memory not found"})

    referenced_by = []
    for row in sorted(store, key=lambda x: x["id"], reverse=True):
        if str(row["id"]) == target_id:
            continue
        meta = row.get("metadata") or {}
        if not include_inactive and (meta.get("lifecycle_status") or "active") != "active":
            continue
        if target_id in _related_ids(meta.get("related_to")):
            referenced_by.append({
                "category": "agent",
                "id": str(row["id"]),
                "document": (row.get("document") or "")[: int(params.get("document_limit", 1))],
                "metadata": dict(meta),
            })

    return _mock_response(
        200,
        {
            "success": True,
            "requested": {"category": "agent", "id": target_id},
            "related_to": [],
            "referenced_by": referenced_by[:limit],
            "truncated": len(referenced_by) > limit,
        },
    )


def test_update_uses_string_id_for_numeric_search_result():
    session = MagicMock()
    session.post.return_value.status_code = 200
    assert worker.mark_memory_reflected(3192, session=session)
    assert session.post.call_args.kwargs["json"]["id"] == "3192"


def _mock_response(status_code=200, payload=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload if payload is not None else {}
    if status_code >= 400:
        err = requests.HTTPError(f"{status_code} error", response=resp)
        resp.raise_for_status.side_effect = err
    return resp


def test_reflection_is_scoped_and_skips_temporary_or_hidden_rows():
    metadata = [
        {"project": "a"}, {"repo": "b"}, {}, {"project": "a", "reflected": "True"},
        {"project": "a", "source": "reflection_worker"}, {"project": "b", "retention": "ephemeral"},
        {"project": "a", "lifecycle_status": "forgotten"}, {"project": "b", "lifecycle_status": "archived"},
    ]
    rows = [{"metadata": meta} for meta in metadata]
    assert worker.reflection_groups(rows) == {"a": rows[:1], "b": rows[1:2]}


def test_failed_synthesis_store_skips_batch_without_marking_or_pinning_cursor():
    rows = [{"id": i, "metadata": {"project": p}} for p, ids in (("bad", range(10, 5, -1)), ("good", range(5, 0, -1))) for i in ids]

    def store(summary, related_to, project):
        if project == "bad":
            raise requests.HTTPError()

    mark = AsyncMock()
    with (patch.object(worker, "get_memories", return_value=(rows, 1)),
          patch.object(worker, "check_memory_synthesis_status", return_value="unreflected"),
          patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
          patch.object(worker, "store_reflection", side_effect=store) as store_mock,
          patch.object(worker, "mark_memories_reflected", mark)):
        asyncio.run(worker.reflection_pass())

    assert [call.args[2] for call in store_mock.call_args_list] == ["bad", "good"]
    assert [list(call.args[0]) for call in mark.call_args_list] == [[5, 4, 3, 2, 1]]
    assert worker.candidate_before_id == 1


def test_synthesis_tolerates_missing_document():
    complete = AsyncMock(return_value="summary")
    assert asyncio.run(worker.synthesize_memories([{"id": 1, "document": None}], complete)) == "summary"


def test_synthesis_bounds_each_document():
    complete = AsyncMock(return_value="summary")
    asyncio.run(worker.synthesize_memories([{"id": 1, "document": "x" * 2000}], complete))
    assert "x" * 1001 not in complete.await_args.args[1]


def test_synthesis_skips_the_batch_when_the_provider_fails():
    complete = AsyncMock(side_effect=worker.ProviderError("Choose a provider first"))
    assert asyncio.run(worker.synthesize_memories([{"id": 1, "document": "note"}], complete)) is None


def test_get_memories_paginates_with_before_id_and_clamps_limit():
    calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        calls.append((url, dict(params or {})))
        if len(calls) == 1:
            return _mock_response(200, {"memories": [{"id": 30}, {"id": 25}]})
        if len(calls) == 2:
            return _mock_response(200, {"memories": [{"id": 20}, {"id": 15}]})
        return _mock_response(200, {"memories": [{"id": 10}]})

    with patch.object(worker.http_session, "get", side_effect=fake_get):
        result, _ = worker.get_memories("agent", limit=2)

    assert [row["id"] for row in result] == [30, 25, 20, 15, 10]
    assert len(calls) == 3
    assert calls[0][1] == {"limit": 2, "include_inactive": "false", "document_max_chars": 1000}
    assert calls[1][1] == {"limit": 2, "include_inactive": "false", "document_max_chars": 1000, "before_id": 25}
    assert calls[2][1] == {"limit": 2, "include_inactive": "false", "document_max_chars": 1000, "before_id": 15}

    clamped_calls = []

    def fake_get_clamped(url, params=None, headers=None, timeout=30):
        clamped_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": []})

    with patch.object(worker.http_session, "get", side_effect=fake_get_clamped):
        assert worker.get_memories("agent", limit=500) == ([], None)
    assert clamped_calls == [{"limit": 250, "include_inactive": "false", "document_max_chars": 1000}]


def test_get_memories_stops_on_non_decreasing_id_and_page_cap():
    non_decreasing_calls = []

    def fake_non_decreasing(url, params=None, headers=None, timeout=30):
        non_decreasing_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": [{"id": 50}, {"id": 50}]})

    with patch.object(worker.http_session, "get", side_effect=fake_non_decreasing):
        rows, _ = worker.get_memories("agent", limit=2, max_pages=10)
    assert len(non_decreasing_calls) == 2
    assert len(rows) == 4

    capped_calls = []

    def fake_many_pages(url, params=None, headers=None, timeout=30):
        capped_calls.append(dict(params or {}))
        top = 100 - len(capped_calls) * 2
        return _mock_response(200, {"memories": [{"id": top}, {"id": top - 1}]})

    with patch.object(worker.http_session, "get", side_effect=fake_many_pages):
        rows, _ = worker.get_memories("agent", limit=2, max_pages=3)
    assert len(capped_calls) == 3
    assert len(rows) == 6


def test_reconciles_related_to_after_503_update_failures_without_duplicate_synthesis():
    # Pass 1: 5 unreflected rows -> /remember succeeds, /update fails with 503 on all 5 rows.
    store = [
        {"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}}
        for i in range(5, 0, -1)
    ]
    next_id = 100
    remember_calls = []
    update_attempts = []
    fail_update_on_pass_1 = True

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            return _related_response(store, url, params)
        before_id = params.get("before_id")
        limit = params["limit"]
        rows = [
            {"id": r["id"], "document": r["document"], "metadata": dict(r["metadata"])}
            for r in sorted(store, key=lambda x: x["id"], reverse=True)
            if before_id is None or r["id"] < before_id
        ][:limit]
        return _mock_response(200, {"memories": rows})

    def fake_post(url, json=None, headers=None, timeout=30):
        nonlocal next_id
        if url.endswith("/remember"):
            remember_calls.append(json)
            meta = dict(json["metadata"])
            meta["related_to"] = json_lib.dumps(json["related_to"])
            store.append({"id": next_id, "document": json["content"], "metadata": meta})
            next_id += 1
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            row_id = int(json["id"])
            update_attempts.append(row_id)
            if fail_update_on_pass_1 and row_id in {1, 2, 3}:
                return _mock_response(503, {"detail": "transient error"})
            for row in store:
                if row["id"] == row_id:
                    row["metadata"].update(json["metadata"])
                    return _mock_response(200, {"success": True})
            return _mock_response(404, {"detail": "Memory not found"})
        raise AssertionError(f"Unexpected URL {url}")

    synth_mock = AsyncMock(return_value="alpha synthesis")
    with (patch.object(worker.http_session, "get", side_effect=fake_get),
          patch.object(worker.http_session, "post", side_effect=fake_post),
          patch.object(worker, "synthesize_memories", synth_mock)):
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert synth_mock.await_count == 1
        assert set(update_attempts) == {1, 2, 3, 4, 5}

        # Pass 2: /update recovers and 2 new alpha notes arrive, making alpha eligible again.
        # Worker must backfill rows 1, 2, 3 via /related and NOT re-synthesize (only 2 new rows remain).
        fail_update_on_pass_1 = False
        store.append({"id": 6, "document": "note 6", "metadata": {"project": "alpha"}})
        store.append({"id": 7, "document": "note 7", "metadata": {"project": "alpha"}})
        update_attempts.clear()
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert synth_mock.await_count == 1
        assert set(update_attempts) == {1, 2, 3}

        # Pass 3: only 2 unreflected rows remain (< MIN_REFLECTION_GROUP_SIZE); no further /remember or /update calls.
        update_attempts.clear()
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert update_attempts == []


def test_http_404_on_update_continues_remaining_rows_and_other_projects():
    rows = (
        [{"id": i, "document": f"a{i}", "metadata": {"project": "alpha"}} for i in range(10, 5, -1)]
        + [{"id": i, "document": f"b{i}", "metadata": {"project": "beta"}} for i in range(5, 0, -1)]
    )
    remembered_projects = []
    updated_ids = []

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remembered_projects.append(json["metadata"]["project"])
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            row_id = int(json["id"])
            updated_ids.append(row_id)
            if row_id == 9:
                return _mock_response(404, {"detail": "Memory not found"})
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (patch.object(worker, "get_memories", return_value=(rows, None)),
          patch.object(worker.http_session, "get", return_value=_mock_response(200, {"referenced_by": [], "truncated": False})),
          patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
          patch.object(worker.http_session, "post", side_effect=fake_post)):
        asyncio.run(worker.reflection_pass())

    assert remembered_projects == ["alpha", "beta"]
    assert len(updated_ids) == 10
    assert set(updated_ids[:5]) == {10, 9, 8, 7, 6}
    assert set(updated_ids[5:]) == {5, 4, 3, 2, 1}


def test_reflection_pass_chunks_large_groups_and_respects_minimum():
    rows = (
        [{"id": i, "document": f"a{i}", "metadata": {"project": "alpha"}} for i in range(100, 75, -1)]  # 25 rows -> 20 + 5
        + [{"id": i, "document": f"b{i}", "metadata": {"project": "beta"}} for i in range(50, 27, -1)]  # 23 rows -> 20 (3 skipped)
    )
    synthesized_batches = []
    remember_batches = []
    updated_ids = []

    async def fake_synthesize(batch, _complete):
        synthesized_batches.append([m["id"] for m in batch])
        return f"summary of {len(batch)}"

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_batches.append((json["metadata"]["project"], json["related_to"]))
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            updated_ids.append(int(json["id"]))
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (patch.object(worker, "get_memories", return_value=(rows, None)),
          patch.object(worker.http_session, "get", return_value=_mock_response(200, {"referenced_by": [], "truncated": False})),
          patch.object(worker, "synthesize_memories", side_effect=fake_synthesize),
          patch.object(worker.http_session, "post", side_effect=fake_post)):
        asyncio.run(worker.reflection_pass())

    assert [len(b) for b in synthesized_batches] == [20, 5, 20]
    assert [(proj, len(rel)) for proj, rel in remember_batches] == [
        ("alpha", 20),
        ("alpha", 5),
        ("beta", 20),
    ]
    assert len(updated_ids) == 45
    assert set(range(30, 27, -1)).isdisjoint(updated_ids)


def test_reflection_pass_drains_older_unreflected_rows_across_pages():
    # 260 newer reflected/synthesis rows (ids 265..6) ahead of 5 older unreflected rows (ids 5..1).
    store = (
        [
            {"id": i, "document": f"reflected {i}", "metadata": {"project": "alpha", "reflected": "True"}}
            for i in range(265, 5, -1)
        ]
        + [
            {"id": i, "document": f"old {i}", "metadata": {"project": "alpha"}}
            for i in range(5, 0, -1)
        ]
    )
    list_calls = []
    related_calls = []
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            related_calls.append((url, dict(params or {})))
            return _related_response(store, url, params)
        list_calls.append(dict(params or {}))
        before_id = params.get("before_id")
        limit = params["limit"]
        page = [
            row for row in store if before_id is None or row["id"] < before_id
        ][:limit]
        return _mock_response(200, {"memories": page})

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_calls.append(json)
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            updated_ids.append(int(json["id"]))
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (patch.object(worker.http_session, "get", side_effect=fake_get),
          patch.object(worker.http_session, "post", side_effect=fake_post),
          patch.object(worker, "synthesize_memories", AsyncMock(return_value="older summary"))):
        asyncio.run(worker.reflection_pass())

    candidate_calls = [params for params in list_calls if params.get("reflected") == "false"]
    synthesis_calls = [params for params in list_calls if params.get("source") == "reflection_worker"]
    assert len(candidate_calls) == 2
    expected_candidate_params = {
        "limit": 250,
        "include_inactive": "false",
        "document_max_chars": 1000,
        "reflected": "false",
        "exclude_source": "reflection_worker",
        "exclude_retention": "ephemeral",
        "has_scope": "true",
    }
    assert candidate_calls[0] == expected_candidate_params
    assert candidate_calls[1] == {**expected_candidate_params, "before_id": 16}
    assert len(synthesis_calls) == 2
    assert synthesis_calls[0] == {
        "limit": 250,
        "include_inactive": "false",
        "include_document": "false",
        "source": "reflection_worker",
    }
    assert related_calls == []
    assert len(remember_calls) == 1
    assert remember_calls[0]["related_to"] == ["5", "4", "3", "2", "1"]
    assert set(updated_ids) == {5, 4, 3, 2, 1}
    assert len(updated_ids) == 5


def _filter_aware_page(store, params):
    before_id = params.get("before_id")
    limit = params["limit"]
    reflected = params.get("reflected")
    source = params.get("source")
    exclude_source = params.get("exclude_source")
    exclude_retention = params.get("exclude_retention")
    has_scope = params.get("has_scope")
    document_max_chars = params.get("document_max_chars")

    rows = []
    for row in sorted(store, key=lambda x: x["id"], reverse=True):
        if before_id is not None and row["id"] >= before_id:
            continue
        meta = row.get("metadata") or {}
        if params.get("include_inactive") == "false" and (meta.get("lifecycle_status") or "active") != "active":
            continue
        is_reflected = str(meta.get("reflected")).lower() in {"true", "1"}
        if reflected == "false" and is_reflected:
            continue
        if reflected == "true" and not is_reflected:
            continue
        if source is not None and meta.get("source") != source:
            continue
        if exclude_source is not None and meta.get("source") == exclude_source:
            continue
        if exclude_retention is not None and meta.get("retention") == exclude_retention:
            continue
        if has_scope is not None:
            is_scoped = any(
                meta.get(key) is not None and str(meta.get(key)).strip()
                for key in ("project", "repo", "repository")
            )
            if str(has_scope).lower() == "true" and not is_scoped:
                continue
            if str(has_scope).lower() == "false" and is_scoped:
                continue
        doc = row.get("document", "")
        if document_max_chars is not None:
            doc = doc[: int(document_max_chars)]
        rows.append({"id": row["id"], "document": doc, "metadata": dict(meta)})
        if len(rows) >= limit:
            break
    return rows


def test_get_memories_forwards_optional_filter_params():
    calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        calls.append(dict(params or {}))
        return _mock_response(200, {"memories": []})

    with patch.object(worker.http_session, "get", side_effect=fake_get):
        worker.get_memories(
            "agent",
            reflected="false",
            source="agent_cli",
            exclude_source="reflection_worker",
            exclude_retention="ephemeral",
            document_max_chars=1,
        )

    assert calls == [
        {
            "limit": 250,
            "include_inactive": "false",
            "document_max_chars": 1,
            "reflected": "false",
            "source": "agent_cli",
            "exclude_source": "reflection_worker",
            "exclude_retention": "ephemeral",
        }
    ]


def test_reconciles_related_to_after_503_with_filter_aware_backend():
    store = [
        {"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}}
        for i in range(5, 0, -1)
    ]
    next_id = 100
    list_calls = []
    related_calls = []
    remember_calls = []
    update_attempts = []
    fail_update_on_pass_1 = True

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            related_calls.append((url, dict(params or {})))
            return _related_response(store, url, params)
        list_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": _filter_aware_page(store, params or {})})

    def fake_post(url, json=None, headers=None, timeout=30):
        nonlocal next_id
        if url.endswith("/remember"):
            remember_calls.append(json)
            meta = dict(json["metadata"])
            meta["related_to"] = json_lib.dumps(json["related_to"])
            store.append({"id": next_id, "document": json["content"], "metadata": meta})
            next_id += 1
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            row_id = int(json["id"])
            update_attempts.append(row_id)
            if fail_update_on_pass_1:
                return _mock_response(503, {"detail": "transient error"})
            for row in store:
                if row["id"] == row_id:
                    row["metadata"].update(json["metadata"])
                    return _mock_response(200, {"success": True})
            return _mock_response(404, {"detail": "Memory not found"})
        raise AssertionError(f"Unexpected URL {url}")

    synth_mock = AsyncMock(return_value="alpha synthesis")
    with (patch.object(worker.http_session, "get", side_effect=fake_get),
          patch.object(worker.http_session, "post", side_effect=fake_post),
          patch.object(worker, "synthesize_memories", synth_mock)):
        # Pass 1: synthesizes 5 rows, /update fails with 503 on all 5 rows.
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert synth_mock.await_count == 1
        assert set(update_attempts) == {1, 2, 3, 4, 5}
        assert len(list_calls) == 2
        assert list_calls[0]["reflected"] == "false"
        assert list_calls[0]["exclude_source"] == "reflection_worker"
        assert list_calls[0]["exclude_retention"] == "ephemeral"
        assert list_calls[0]["document_max_chars"] == 1000
        assert list_calls[1]["source"] == "reflection_worker"
        assert list_calls[1]["include_document"] == "false"
        assert related_calls == []

        # Pass 2: /update recovers; worker prefetches active syntheses, backfills without re-synthesizing or /related.
        fail_update_on_pass_1 = False
        update_attempts.clear()
        list_calls.clear()
        related_calls.clear()
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert synth_mock.await_count == 1
        assert set(update_attempts) == {1, 2, 3, 4, 5}
        assert len(list_calls) == 2
        assert list_calls[1]["source"] == "reflection_worker"
        assert related_calls == []

        # Pass 3: no unreflected candidates -> returns early and skips /related lookups.
        update_attempts.clear()
        list_calls.clear()
        related_calls.clear()
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert update_attempts == []
        assert len(list_calls) == 1
        assert list_calls[0]["reflected"] == "false"
        assert related_calls == []


def test_reflection_pass_requests_single_candidate_page_on_500_reflected_and_5_unreflected():
    store = (
        [
            {"id": i, "document": f"reflected {i}", "metadata": {"project": "alpha", "reflected": "True"}}
            for i in range(505, 5, -1)
        ]
        + [
            {"id": i, "document": f"new {i}", "metadata": {"project": "alpha"}}
            for i in range(5, 0, -1)
        ]
    )
    list_calls = []
    related_calls = []
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            related_calls.append((url, dict(params or {})))
            return _related_response(store, url, params)
        list_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": _filter_aware_page(store, params or {})})

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_calls.append(json)
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            updated_ids.append(int(json["id"]))
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (patch.object(worker.http_session, "get", side_effect=fake_get),
          patch.object(worker.http_session, "post", side_effect=fake_post),
          patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary"))):
        asyncio.run(worker.reflection_pass())

    assert len(list_calls) == 2
    assert list_calls[0]["reflected"] == "false"
    assert list_calls[1]["source"] == "reflection_worker"
    assert list_calls[1]["include_document"] == "false"
    assert related_calls == []
    assert len(remember_calls) == 1
    assert remember_calls[0]["related_to"] == ["5", "4", "3", "2", "1"]
    assert set(updated_ids) == {5, 4, 3, 2, 1}
    assert len(updated_ids) == 5


def test_reflection_bounds_synthesis_calls_per_pass():
    rows = [{"id": i, "metadata": {"project": "hub"}} for i in range(300)]
    synth = AsyncMock(return_value=None)
    with (patch.object(worker, "get_memories", return_value=(rows, None)),
          patch.object(worker.http_session, "get", return_value=_mock_response(200, {"referenced_by": [], "truncated": False})),
          patch.object(worker, "synthesize_memories", synth)):
        asyncio.run(worker.reflection_pass())
    assert synth.await_count == worker.MAX_SYNTHESIS_BATCHES_PER_PASS


def test_get_memories_raises_on_non_200_page_1():
    with patch.object(
        worker.http_session,
        "get",
        return_value=_mock_response(503, {"detail": "service unavailable"}),
    ):
        with pytest.raises(requests.HTTPError) as exc_info:
            worker.get_memories("agent", limit=2)
    assert exc_info.value.response.status_code == 503


def test_get_memories_raises_on_non_200_page_2():
    calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        calls.append(dict(params or {}))
        if len(calls) == 1:
            return _mock_response(200, {"memories": [{"id": 30}, {"id": 25}]})
        return _mock_response(503, {"detail": "service unavailable"})

    with patch.object(worker.http_session, "get", side_effect=fake_get):
        with pytest.raises(requests.HTTPError) as exc_info:
            worker.get_memories("agent", limit=2)

    assert exc_info.value.response.status_code == 503
    assert len(calls) == 2
    assert calls[1]["before_id"] == 25


def test_get_memories_raises_on_unexpected_non_200_status():
    with patch.object(worker.http_session, "get", return_value=_mock_response(204)):
        with pytest.raises(requests.HTTPError) as exc_info:
            worker.get_memories("agent", limit=2)
    assert exc_info.value.response is not None
    assert exc_info.value.response.status_code == 204


def test_reflection_pass_aborts_on_503_during_candidate_fetch():
    synth_mock = AsyncMock(return_value="summary")
    with (
        patch.object(
            worker.http_session,
            "get",
            return_value=_mock_response(503, {"detail": "service unavailable"}),
        ),
        patch.object(worker.http_session, "post") as post_mock,
        patch.object(worker, "synthesize_memories", synth_mock),
    ):
        with pytest.raises(requests.HTTPError) as exc_info:
            asyncio.run(worker.reflection_pass())

    assert exc_info.value.response.status_code == 503
    assert synth_mock.await_count == 0
    post_mock.assert_not_called()


def test_reflection_pass_aborts_on_503_during_synthesis_dedup_page_1():
    candidates = [
        {"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}}
        for i in range(5, 0, -1)
    ]

    def fake_get(url, params=None, headers=None, timeout=30):
        params = params or {}
        if _RELATED_URL_RE.search(url):
            return _mock_response(503, {"detail": "service unavailable"})
        if params.get("source") == "reflection_worker":
            return _mock_response(503, {"detail": "service unavailable"})
        if params.get("reflected") == "false":
            return _mock_response(200, {"memories": candidates})
        raise AssertionError(f"Unexpected GET {url} {params}")

    synth_mock = AsyncMock(return_value="duplicate synthesis")
    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post") as post_mock,
        patch.object(worker, "synthesize_memories", synth_mock),
    ):
        with pytest.raises(requests.HTTPError) as exc_info:
            asyncio.run(worker.reflection_pass())

    assert exc_info.value.response.status_code == 503
    assert synth_mock.await_count == 0
    post_mock.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [_mock_response(500), _mock_response(422), requests.Timeout("slow lookup")],
    ids=["500", "422", "timeout"],
)
# 1 is alone in the trailing lookup chunk; 11 is in the middle of the first.
@pytest.mark.parametrize("poison_id", [11, 1])
def test_one_failing_related_lookup_does_not_block_the_pass(failure, poison_id):
    worker.candidate_before_id = 9000
    rows = [{"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}} for i in range(21, 0, -1)]
    looked_up = []

    def fake_get(url, params=None, headers=None, timeout=30):
        match = _RELATED_URL_RE.search(url)
        if not match:
            return _mock_response(200, {"memories": rows})
        looked_up.append(int(match.group(1)))
        if looked_up[-1] != poison_id:
            return _mock_response(200, {"referenced_by": [], "truncated": False})
        if isinstance(failure, Exception):
            raise failure
        return failure

    store = MagicMock()
    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker, "prefetch_synthesized_memory_ids", return_value=None),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
        patch.object(worker, "store_reflection", store),
        patch.object(worker, "mark_memories_reflected", AsyncMock()),
    ):
        asyncio.run(worker.reflection_pass())

    assert poison_id in looked_up
    store.assert_called_once()
    assert str(poison_id) not in store.call_args.args[1]
    assert len(store.call_args.args[1]) == 20
    assert worker.candidate_before_id is None


def test_all_http_calls_reuse_pooled_session_without_top_level_requests():
    session = worker.create_http_session(pool_maxsize=12)
    try:
        http_adapter = session.get_adapter("http://agentmemory:3111")
        https_adapter = session.get_adapter("https://example.com")
        assert http_adapter._pool_maxsize == 12
        assert https_adapter._pool_maxsize == 12
        assert session.cookies.get_policy().allowed_domains() == ()

        get_calls = []
        post_calls = []

        def fake_get(url, params=None, headers=None, timeout=30):
            get_calls.append((url, dict(params or {})))
            if _RELATED_URL_RE.search(url):
                return _mock_response(200, {"referenced_by": [], "truncated": False})
            return _mock_response(
                200,
                {
                    "memories": [
                        {"id": i, "document": f"doc {i}", "metadata": {"project": "alpha"}}
                        for i in range(5, 0, -1)
                    ]
                },
            )

        def fake_post(url, json=None, headers=None, timeout=30):
            post_calls.append(url)
            return _mock_response(200, {"success": True})

        with (
            patch.object(worker.requests, "get", side_effect=AssertionError("top-level requests.get used")),
            patch.object(worker.requests, "post", side_effect=AssertionError("top-level requests.post used")),
            patch.object(worker, "http_session", session),
            patch.object(session, "get", side_effect=fake_get),
            patch.object(session, "post", side_effect=fake_post),
        ):
            asyncio.run(worker.reflection_pass(AsyncMock(return_value="pooled summary")))

        assert len(get_calls) == 2
        assert get_calls[0][1]["reflected"] == "false"
        assert get_calls[1][1]["source"] == "reflection_worker"
        assert get_calls[1][1]["include_document"] == "false"
        assert any(url.endswith("/remember") for url in post_calls)
        assert sum(1 for url in post_calls if url.endswith("/update")) == 5
    finally:
        session.close()


def test_mark_memories_reflected_enforces_concurrency_cap():
    cap = 4
    in_flight = 0
    max_in_flight = 0
    completed = []
    lock = threading.Lock()

    def fake_post(url, json=None, headers=None, timeout=30):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
        time.sleep(0.03)
        with lock:
            in_flight -= 1
            completed.append(int(json["id"]))
        return _mock_response(200, {"success": True})

    with patch.object(worker.http_session, "post", side_effect=fake_post):
        results = asyncio.run(worker.mark_memories_reflected(range(1, 21), concurrency=cap))

    assert results == [True] * 20
    assert set(completed) == set(range(1, 21))
    assert 1 < max_in_flight <= cap


def test_reflection_pass_backfill_respects_configured_concurrency_cap(monkeypatch):
    cap = 3
    monkeypatch.setattr(worker, "REFLECTION_UPDATE_CONCURRENCY", cap)
    candidates = [
        {"id": i, "document": f"doc {i}", "metadata": {"project": "alpha"}}
        for i in range(1, 13)
    ]
    synthesis_row = {
        "id": 999,
        "document": "s",
        "metadata": {
            "source": "reflection_worker",
            "related_to": json_lib.dumps([str(i) for i in range(1, 13)]),
        },
    }
    store = candidates + [synthesis_row]
    in_flight = 0
    max_in_flight = 0
    updated_ids = []
    lock = threading.Lock()

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            return _related_response(store, url, params)
        if (params or {}).get("source") == "reflection_worker":
            return _mock_response(200, {"memories": [synthesis_row]})
        return _mock_response(200, {"memories": candidates})

    def fake_post(url, json=None, headers=None, timeout=30):
        nonlocal in_flight, max_in_flight
        assert url.endswith("/update")
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.025)
        with lock:
            in_flight -= 1
            updated_ids.append(int(json["id"]))
        return _mock_response(200, {"success": True})

    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post", side_effect=fake_post),
    ):
        asyncio.run(worker.reflection_pass())

    assert set(updated_ids) == set(range(1, 13))
    assert 1 < max_in_flight <= cap


def test_concurrent_updates_isolate_404_503_and_connection_errors():
    attempted = []
    lock = threading.Lock()

    def fake_post(url, json=None, headers=None, timeout=30):
        row_id = int(json["id"])
        with lock:
            attempted.append(row_id)
        if row_id == 2:
            return _mock_response(404, {"detail": "Memory not found"})
        if row_id == 5:
            return _mock_response(503, {"detail": "service unavailable"})
        if row_id == 7:
            raise requests.ConnectionError("transient reset")
        return _mock_response(200, {"success": True})

    with patch.object(worker.http_session, "post", side_effect=fake_post):
        results = asyncio.run(worker.mark_memories_reflected(range(1, 11), concurrency=4))

    assert set(attempted) == set(range(1, 11))
    assert results == [
        row_id not in {2, 5, 7}
        for row_id in range(1, 11)
    ]


def test_worker_loop_closes_http_session_on_shutdown():
    session = worker.create_http_session()
    close_spy = MagicMock(wraps=session.close)

    async def cancel_on_sleep(_seconds):
        raise asyncio.CancelledError()

    with (
        patch.object(worker, "http_session", session),
        patch.object(session, "close", close_spy),
        patch.object(worker, "reflection_pass", AsyncMock(return_value=None)),
        patch.object(worker, "prune_status_notes"),
        patch.object(worker.asyncio, "sleep", side_effect=cancel_on_sleep),
    ):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(worker.worker_loop(AsyncMock()))

    close_spy.assert_called_once()
    recreated = worker.get_http_session()
    assert isinstance(recreated, requests.Session)


def test_reflection_pass_skips_unscoped_notes_and_bounds_page_scans():
    # Only unscoped notes exist -> has_scope="true" returns empty on page 1 and skips /related lookups.
    unscoped_store = [
        {"id": i, "document": f"personal note {i}", "metadata": {"kind": "note"}}
        for i in range(600, 0, -1)
    ]
    get_calls = []

    def fake_get_unscoped(url, params=None, headers=None, timeout=30):
        get_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": _filter_aware_page(unscoped_store, params or {})})

    with patch.object(worker.http_session, "get", side_effect=fake_get_unscoped):
        asyncio.run(worker.reflection_pass())

    assert len(get_calls) == 1
    assert get_calls[0]["has_scope"] == "true"

    # Large store of scoped unreflected notes (all < MIN_REFLECTION_GROUP_SIZE in window) + historical reflections
    # -> bounded to MAX_CANDIDATE_PAGES with zero global synthesis list scans and zero /related calls.
    large_store = (
        [
            {"id": 10000 + i, "document": f"note {i}", "metadata": {"project": f"proj-{i % 300}"}}
            for i in range(1500)
        ]
        + [
            {"id": i, "document": "s", "metadata": {"source": "reflection_worker", "related_to": '["99999"]'}}
            for i in range(1000)
        ]
    )
    bounded_calls = []

    def fake_get_large(url, params=None, headers=None, timeout=30):
        bounded_calls.append((url, dict(params or {})))
        if _RELATED_URL_RE.search(url):
            return _related_response(large_store, url, params)
        return _mock_response(200, {"memories": _filter_aware_page(large_store, params or {})})

    with (
        patch.object(worker.http_session, "get", side_effect=fake_get_large),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value=None)),
    ):
        asyncio.run(worker.reflection_pass())

    candidate_calls = [p for _, p in bounded_calls if p.get("reflected") == "false"]
    synthesis_calls = [p for _, p in bounded_calls if p.get("source") == "reflection_worker"]
    related_calls = [url for url, _ in bounded_calls if _RELATED_URL_RE.search(url)]
    assert len(candidate_calls) == worker.MAX_CANDIDATE_PAGES
    assert synthesis_calls == []
    assert related_calls == []
    assert worker.candidate_before_id == 10500


def test_get_memories_accepts_before_id_and_returns_next_cursor():
    store = [{"id": i} for i in range(10, 0, -1)]
    calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        params = dict(params or {})
        calls.append(params)
        before_id = params.get("before_id")
        limit = params["limit"]
        page = [row for row in store if before_id is None or row["id"] < before_id][:limit]
        return _mock_response(200, {"memories": page})

    with patch.object(worker.http_session, "get", side_effect=fake_get):
        rows1, cursor1 = worker.get_memories("agent", limit=2, max_pages=2)
        rows2, cursor2 = worker.get_memories("agent", limit=2, max_pages=2, before_id=cursor1)
        rows3, cursor3 = worker.get_memories("agent", limit=2, max_pages=2, before_id=cursor2)

    assert [r["id"] for r in rows1] == [10, 9, 8, 7]
    assert cursor1 == 7
    assert [r["id"] for r in rows2] == [6, 5, 4, 3]
    assert cursor2 == 3
    assert [r["id"] for r in rows3] == [2, 1]
    assert cursor3 is None
    assert "before_id" not in calls[0]
    assert calls[2]["before_id"] == 7
    assert calls[4]["before_id"] == 3


def test_rolling_cursor_reflects_older_alpha_behind_1000_small_scope_rows_and_wraps():
    # 1,000 newer small-scope rows (each project has 4 rows < MIN_REFLECTION_GROUP_SIZE)
    # ahead of 10 older eligible alpha rows (ids 10..1).
    store = (
        [
            {"id": 1000 + i, "document": f"small {i}", "metadata": {"project": f"tiny-{i // 4}"}}
            for i in range(1000, 0, -1)
        ]
        + [
            {"id": i, "document": f"alpha {i}", "metadata": {"project": "alpha"}}
            for i in range(10, 0, -1)
        ]
    )
    next_id = 5000
    pass_candidate_calls = []
    pass_related_calls = []
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            pass_related_calls[-1].append((url, dict(params or {})))
            return _related_response(store, url, params)
        pass_candidate_calls[-1].append(dict(params or {}))
        return _mock_response(200, {"memories": _filter_aware_page(store, params or {})})

    def fake_post(url, json=None, headers=None, timeout=30):
        nonlocal next_id
        if url.endswith("/remember"):
            remember_calls.append(json)
            meta = dict(json["metadata"])
            meta["related_to"] = json_lib.dumps(json["related_to"])
            store.append({"id": next_id, "document": json["content"], "metadata": meta})
            next_id += 1
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            row_id = int(json["id"])
            updated_ids.append(row_id)
            for row in store:
                if row["id"] == row_id:
                    row["metadata"].update(json["metadata"])
                    return _mock_response(200, {"success": True})
            return _mock_response(404, {"detail": "Memory not found"})
        raise AssertionError(f"Unexpected URL {url}")

    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value="alpha summary")),
    ):
        # Pass 1: scans top 1,000 small-scope rows (ids 2000..1001), hits page cap -> cursor advances to 1001.
        pass_candidate_calls.append([])
        pass_related_calls.append([])
        asyncio.run(worker.reflection_pass())
        assert len(pass_candidate_calls[0]) == worker.MAX_CANDIDATE_PAGES
        assert "before_id" not in pass_candidate_calls[0][0]
        assert pass_related_calls[0] == []
        assert remember_calls == []
        assert worker.candidate_before_id == 1001

        # Pass 2: resumes at before_id=1001, finds all 10 alpha rows (ids 10..1), reflects them, and wraps cursor to None.
        pass_candidate_calls.append([])
        pass_related_calls.append([])
        asyncio.run(worker.reflection_pass())
        candidate_reqs = [p for p in pass_candidate_calls[1] if p.get("reflected") == "false"]
        synthesis_reqs = [p for p in pass_candidate_calls[1] if p.get("source") == "reflection_worker"]
        assert len(candidate_reqs) == 1
        assert candidate_reqs[0]["before_id"] == 1001
        assert len(synthesis_reqs) == 1
        assert synthesis_reqs[0]["include_document"] == "false"
        assert pass_related_calls[1] == []
        assert len(remember_calls) == 1
        assert remember_calls[0]["metadata"]["project"] == "alpha"
        assert set(remember_calls[0]["related_to"]) == {str(i) for i in range(1, 11)}
        assert set(updated_ids) == set(range(1, 11))
        assert worker.candidate_before_id is None

        # Pass 3: wraps back to newest rows (no before_id on first page).
        pass_candidate_calls.append([])
        pass_related_calls.append([])
        asyncio.run(worker.reflection_pass())
        assert len(pass_candidate_calls[2]) == worker.MAX_CANDIDATE_PAGES
        assert "before_id" not in pass_candidate_calls[2][0]


def test_restart_recovery_deduplicates_behind_more_than_500_newer_syntheses():
    # 5 unmarked beta memories (ids 5..1) whose synthesis (id 100) sits behind 600 newer syntheses (ids 700..101).
    store = (
        [
            {"id": i, "document": f"beta {i}", "metadata": {"project": "beta"}}
            for i in range(5, 0, -1)
        ]
        + [
            {
                "id": 100,
                "document": "beta synthesis",
                "metadata": {
                    "kind": "synthesis",
                    "source": "reflection_worker",
                    "project": "beta",
                    "related_to": json_lib.dumps(["5", "4", "3", "2", "1"]),
                },
            }
        ]
        + [
            {
                "id": 100 + i,
                "document": f"newer synth {i}",
                "metadata": {
                    "kind": "synthesis",
                    "source": "reflection_worker",
                    "project": "other",
                    "related_to": json_lib.dumps([str(10000 + i)]),
                },
            }
            for i in range(1, 601)
        ]
    )
    list_calls = []
    related_calls = []
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            related_calls.append((url, dict(params or {})))
            return _related_response(store, url, params)
        list_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": _filter_aware_page(store, params or {})})

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_calls.append(json)
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            row_id = int(json["id"])
            updated_ids.append(row_id)
            for row in store:
                if row["id"] == row_id:
                    row["metadata"].update(json["metadata"])
                    return _mock_response(200, {"success": True})
            return _mock_response(404, {"detail": "Memory not found"})
        raise AssertionError(f"Unexpected URL {url}")

    synth_mock = AsyncMock(return_value="duplicate synthesis")
    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", synth_mock),
    ):
        asyncio.run(worker.reflection_pass())

    synthesis_calls = [call for call in list_calls if call.get("source") == "reflection_worker"]
    assert len(synthesis_calls) == 3
    assert all(call.get("include_document") == "false" for call in synthesis_calls)
    assert related_calls == []
    assert synth_mock.await_count == 0
    assert remember_calls == []
    assert set(updated_ids) == {1, 2, 3, 4, 5}


def test_whitespace_project_falls_back_to_repo_and_repository_consistently():
    store = [
        {"id": i, "document": f"gamma {i}", "metadata": {"project": "   ", "repo": "gamma"}}
        for i in range(5, 0, -1)
    ]
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            return _related_response(store, url, params)
        return _mock_response(200, {"memories": _filter_aware_page(store, params or {})})

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_calls.append(json)
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            updated_ids.append(int(json["id"]))
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value="gamma summary")),
    ):
        asyncio.run(worker.reflection_pass())

    assert len(remember_calls) == 1
    assert remember_calls[0]["metadata"]["project"] == "gamma"
    assert set(remember_calls[0]["related_to"]) == {"5", "4", "3", "2", "1"}
    assert set(updated_ids) == {1, 2, 3, 4, 5}

    # Verify fallback order and whitespace trimming directly in reflection_groups().
    rows = [
        {"id": 1, "metadata": {"project": "   ", "repo": "  ", "repository": " delta "}},
        {"id": 2, "metadata": {"project": " delta "}},
        {"id": 3, "metadata": {"project": "   ", "repo": "   ", "repository": ""}},
    ]
    groups = worker.reflection_groups(rows)
    assert list(groups.keys()) == ["delta"]
    assert [row["id"] for row in groups["delta"]] == [1, 2]


def test_truncated_related_response_skips_conservatively_and_logs_warning(caplog):
    candidates = [
        {"id": i, "document": f"doc {i}", "metadata": {"project": "alpha"}}
        for i in range(6, 0, -1)
    ]
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        match = _RELATED_URL_RE.search(url)
        if match:
            mem_id = int(match.group(1))
            if mem_id == 6:
                # Truncated WITHOUT reflection_worker entry -> conservative skip + warning.
                return _mock_response(200, {"referenced_by": [{"id": "99", "metadata": {"source": "agent_cli"}}], "truncated": True})
            if mem_id == 5:
                # Truncated WITH active reflection_worker entry -> backfill reflected=true.
                return _mock_response(200, {"referenced_by": [{"id": "98", "metadata": {"source": "reflection_worker"}}], "truncated": True})
            return _mock_response(200, {"referenced_by": [], "truncated": False})
        return _mock_response(200, {"memories": candidates})

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_calls.append(json)
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            updated_ids.append(int(json["id"]))
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    synth_mock = AsyncMock(return_value="should not run")
    with (
        caplog.at_level(logging.WARNING, logger=worker.logger.name),
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker, "prefetch_synthesized_memory_ids", return_value=None),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", synth_mock),
    ):
        asyncio.run(worker.reflection_pass())

    # 1 skipped (id 6), 1 backfilled (id 5), only 4 unreflected remain (< 5) -> no synthesis.
    assert synth_mock.await_count == 0
    assert remember_calls == []
    assert updated_ids == [5]
    assert any("truncated" in rec.message.lower() and "6" in rec.message for rec in caplog.records)


def test_http_404_on_related_skips_missing_memory_without_aborting_pass():
    candidates = [
        {"id": i, "document": f"doc {i}", "metadata": {"project": "alpha"}}
        for i in range(6, 0, -1)
    ]
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        match = _RELATED_URL_RE.search(url)
        if match:
            if match.group(1) == "6":
                return _mock_response(404, {"detail": "Memory not found"})
            return _mock_response(200, {"referenced_by": [], "truncated": False})
        return _mock_response(200, {"memories": candidates})

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_calls.append(json)
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            updated_ids.append(int(json["id"]))
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker, "prefetch_synthesized_memory_ids", return_value=None),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value="alpha summary")),
    ):
        asyncio.run(worker.reflection_pass())

    assert len(remember_calls) == 1
    assert remember_calls[0]["related_to"] == ["5", "4", "3", "2", "1"]
    assert set(updated_ids) == {5, 4, 3, 2, 1}


def test_check_memories_synthesis_status_enforces_concurrency_cap():
    cap = 3
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()

    def fake_get(url, params=None, headers=None, timeout=30):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        time.sleep(0.025)
        with lock:
            in_flight -= 1
        return _mock_response(200, {"referenced_by": [], "truncated": False})

    with patch.object(worker.http_session, "get", side_effect=fake_get):
        statuses = asyncio.run(worker.check_memories_synthesis_status(range(1, 13), concurrency=cap))

    assert statuses == ["unreflected"] * 12
    assert 1 < max_in_flight <= cap


def test_rolling_cursor_preserved_when_related_lookup_fails_with_503():
    worker.candidate_before_id = 500
    candidates = [
        {"id": i, "document": f"doc {i}", "metadata": {"project": "alpha"}}
        for i in range(499, 494, -1)
    ]

    def fake_get(url, params=None, headers=None, timeout=30):
        if _RELATED_URL_RE.search(url):
            return _mock_response(503, {"detail": "service unavailable"})
        return _mock_response(200, {"memories": candidates})

    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker, "prefetch_synthesized_memory_ids", return_value=None),
    ):
        with pytest.raises(requests.HTTPError):
            asyncio.run(worker.reflection_pass())

    assert worker.candidate_before_id == 500




@pytest.mark.parametrize(
    "total, synthesized, batches, lookups",
    [
        (200, set(), [20] * 5, 100),
        # Already-synthesized rows in one chunk are topped up from the next.
        (45, set(range(30, 46)), [20, 9], 45),
        (23, {23}, [20], 23),
    ],
    ids=["budget", "partial-chunks", "short-remainder"],
)
def test_related_lookups_stop_when_synthesis_budget_is_used(total, synthesized, batches, lookups):
    rows = [{"id": i, "metadata": {"project": "alpha"}} for i in range(total, 0, -1)]
    looked_up = []

    def status(memory_id):
        looked_up.append(memory_id)
        return "synthesized" if memory_id in synthesized else "unreflected"

    store = MagicMock()
    with (
        patch.object(worker, "get_memories", return_value=(rows, None)),
        patch.object(worker, "prefetch_synthesized_memory_ids", return_value=None),
        patch.object(worker, "check_memory_synthesis_status", side_effect=status),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
        patch.object(worker, "store_reflection", store),
        patch.object(worker, "mark_memories_reflected", AsyncMock()),
    ):
        asyncio.run(worker.reflection_pass())

    assert [len(call.args[1]) for call in store.call_args_list] == batches
    assert len(looked_up) == lookups


def test_prefetch_synthesized_memory_ids_parses_json_lists_prefixes_and_filters_inactive():
    synthesis_rows = [
        {
            "id": 1001,
            "metadata": {
                "source": "reflection_worker",
                "related_to": json_lib.dumps(["10", "0011", "agent/12", "emails/99"]),
            },
        },
        {
            "id": 1002,
            "metadata": {
                "source": "reflection_worker",
                "related_to": [13, "14", "agent/15", "docs/88", True, None],
            },
        },
        {
            "id": 1003,
            "metadata": {
                "source": "reflection_worker",
                "lifecycle_status": "archived",
                "related_to": json_lib.dumps(["20"]),
            },
        },
        {
            "id": 1004,
            "metadata": {
                "source": "agent_cli",
                "related_to": json_lib.dumps(["21"]),
            },
        },
        {
            "id": 1005,
            "metadata": {
                "source": "reflection_worker",
                "related_to": "[malformed-json",
            },
        },
    ]
    calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        calls.append((url, dict(params or {})))
        return _mock_response(200, {"memories": synthesis_rows})

    with patch.object(worker.http_session, "get", side_effect=fake_get):
        result = worker.prefetch_synthesized_memory_ids()

    assert result == {"10", "11", "12", "13", "14", "15"}
    assert len(calls) == 1
    assert calls[0][1] == {
        "limit": worker.MEMORY_PAGE_SIZE,
        "include_inactive": "false",
        "include_document": "false",
        "source": "reflection_worker",
    }


def test_reflection_pass_prefetches_once_per_pass_without_cross_pass_cache():
    store = [
        {"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}}
        for i in range(10, 0, -1)
    ]
    # Synthesis covering ids 10..6 exists in pass 1; archived before pass 2.
    synthesis = {
        "id": 500,
        "document": "alpha synth",
        "metadata": {
            "source": "reflection_worker",
            "lifecycle_status": "active",
            "related_to": json_lib.dumps(["10", "9", "8", "7", "6"]),
        },
    }
    store.append(synthesis)

    prefetch_calls = []
    related_calls = []
    updated_ids = []
    remember_calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        params = dict(params or {})
        if _RELATED_URL_RE.search(url):
            related_calls.append(url)
            return _related_response(store, url, params)
        if params.get("source") == "reflection_worker":
            prefetch_calls.append(params)
        return _mock_response(200, {"memories": _filter_aware_page(store, params)})

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_calls.append(json)
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            row_id = int(json["id"])
            updated_ids.append(row_id)
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
    ):
        # Pass 1: ids 10..6 backfilled, ids 5..1 synthesized; 1 prefetch, 0 /related.
        asyncio.run(worker.reflection_pass())
        assert len(prefetch_calls) == 1
        assert related_calls == []
        assert len(remember_calls) == 1
        assert remember_calls[0]["related_to"] == ["5", "4", "3", "2", "1"]
        assert set(updated_ids) == set(range(1, 11))

        # Archive the synthesis before pass 2 -> pass 2 must re-prefetch and observe the change.
        synthesis["metadata"]["lifecycle_status"] = "archived"
        remember_calls.clear()
        updated_ids.clear()
        asyncio.run(worker.reflection_pass())
        assert len(prefetch_calls) == 2
        assert related_calls == []
        assert len(remember_calls) == 1
        assert remember_calls[0]["related_to"] == [str(i) for i in range(10, 0, -1)]


def test_reflection_pass_falls_back_to_related_when_prefetch_hits_page_cap(caplog):
    candidates = [
        {"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}}
        for i in range(5, 0, -1)
    ]
    related_calls = []
    updated_ids = []

    def fake_get_memories(category, **kwargs):
        if kwargs.get("source") == "reflection_worker":
            # Non-null cursor signals MAX_MEMORY_PAGES cap was reached.
            return ([{"id": 999, "metadata": {"source": "reflection_worker", "related_to": '["99"]'}}], 500)
        return (candidates, None)

    def fake_get(url, params=None, headers=None, timeout=30):
        match = _RELATED_URL_RE.search(url)
        assert match
        related_calls.append(int(match.group(1)))
        if match.group(1) in {"5", "4"}:
            return _mock_response(
                200,
                {
                    "referenced_by": [{"id": "88", "metadata": {"source": "reflection_worker"}}],
                    "truncated": False,
                },
            )
        return _mock_response(200, {"referenced_by": [], "truncated": False})

    def fake_post(url, json=None, headers=None, timeout=30):
        assert url.endswith("/update")
        updated_ids.append(int(json["id"]))
        return _mock_response(200, {"success": True})

    synth_mock = AsyncMock(return_value="should not run")
    with (
        caplog.at_level(logging.WARNING, logger=worker.logger.name),
        patch.object(worker, "get_memories", side_effect=fake_get_memories),
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", synth_mock),
    ):
        asyncio.run(worker.reflection_pass())

    assert set(related_calls) == {1, 2, 3, 4, 5}
    assert set(updated_ids) == {4, 5}
    assert synth_mock.await_count == 0
    assert any("page cap" in rec.message.lower() for rec in caplog.records)


def test_reflection_pass_falls_back_to_related_when_prefetch_fails(caplog):
    candidates = [
        {"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}}
        for i in range(5, 0, -1)
    ]
    related_calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        params = params or {}
        if _RELATED_URL_RE.search(url):
            related_calls.append(url)
            return _mock_response(200, {"referenced_by": [], "truncated": False})
        if params.get("source") == "reflection_worker":
            return _mock_response(503, {"detail": "temporary failure"})
        return _mock_response(200, {"memories": candidates})

    def fake_post(url, json=None, headers=None, timeout=30):
        return _mock_response(200, {"success": True})

    with (
        caplog.at_level(logging.WARNING, logger=worker.logger.name),
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
    ):
        asyncio.run(worker.reflection_pass())

    assert len(related_calls) == 5
    assert any("prefetch failed" in rec.message.lower() for rec in caplog.records)


def test_shared_worker_executor_is_reused_across_chunks_and_closed_on_shutdown():
    created_executors = []
    real_tpe = worker.ThreadPoolExecutor

    def tracking_tpe(*args, **kwargs):
        executor = real_tpe(*args, **kwargs)
        created_executors.append(executor)
        return executor

    candidates = [
        {"id": i, "document": f"doc {i}", "metadata": {"project": "alpha"}}
        for i in range(45, 0, -1)
    ]

    def fake_get(url, params=None, headers=None, timeout=30):
        if (params or {}).get("source") == "reflection_worker":
            return _mock_response(200, {"memories": []})
        return _mock_response(200, {"memories": candidates})

    def fake_post(url, json=None, headers=None, timeout=30):
        return _mock_response(200, {"success": True})

    with (
        patch.object(worker, "ThreadPoolExecutor", side_effect=tracking_tpe),
        patch.object(worker.http_session, "get", side_effect=fake_get),
        patch.object(worker.http_session, "post", side_effect=fake_post),
        patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
    ):
        # 45 memories -> 3 chunks (20, 20, 5) + second pass + fallback check call -> still 1 executor.
        asyncio.run(worker.reflection_pass())
        asyncio.run(worker.reflection_pass())
        with patch.object(
            worker.http_session,
            "get",
            return_value=_mock_response(200, {"referenced_by": [], "truncated": False}),
        ):
            asyncio.run(worker.check_memories_synthesis_status([1, 2, 3]))

    assert len(created_executors) == 1
    shared_executor = created_executors[0]
    assert worker.worker_executor is shared_executor

    # Verify worker_loop closes the shared executor on shutdown and a new one can be created lazily.
    shutdown_spy = MagicMock(wraps=shared_executor.shutdown)

    async def cancel_on_sleep(_seconds):
        raise asyncio.CancelledError()

    with (
        patch.object(shared_executor, "shutdown", shutdown_spy),
        patch.object(worker, "reflection_pass", AsyncMock(return_value=None)),
        patch.object(worker, "prune_status_notes"),
        patch.object(worker.asyncio, "sleep", side_effect=cancel_on_sleep),
    ):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(worker.worker_loop(AsyncMock()))

    shutdown_spy.assert_called_once_with(wait=True)
    assert worker.worker_executor is None
    recreated = worker.get_worker_executor()
    assert isinstance(recreated, real_tpe)
    assert recreated is not shared_executor
