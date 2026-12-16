import asyncio
import json as json_lib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests

import reflection_worker as worker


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


def test_get_memories_paginates_with_before_id_and_clamps_limit():
    calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        calls.append((url, dict(params or {})))
        if len(calls) == 1:
            return _mock_response(200, {"memories": [{"id": 30}, {"id": 25}]})
        if len(calls) == 2:
            return _mock_response(200, {"memories": [{"id": 20}, {"id": 15}]})
        return _mock_response(200, {"memories": [{"id": 10}]})

    with patch.object(worker.requests, "get", side_effect=fake_get):
        result = worker.get_memories("agent", limit=2)

    assert [row["id"] for row in result] == [30, 25, 20, 15, 10]
    assert len(calls) == 3
    assert calls[0][1] == {"limit": 2, "include_inactive": "false", "document_max_chars": 1000}
    assert calls[1][1] == {"limit": 2, "include_inactive": "false", "document_max_chars": 1000, "before_id": 25}
    assert calls[2][1] == {"limit": 2, "include_inactive": "false", "document_max_chars": 1000, "before_id": 15}

    clamped_calls = []

    def fake_get_clamped(url, params=None, headers=None, timeout=30):
        clamped_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": []})

    with patch.object(worker.requests, "get", side_effect=fake_get_clamped):
        assert worker.get_memories("agent", limit=500) == []
    assert clamped_calls == [{"limit": 250, "include_inactive": "false", "document_max_chars": 1000}]


def test_get_memories_stops_on_non_decreasing_id_and_page_cap():
    non_decreasing_calls = []

    def fake_non_decreasing(url, params=None, headers=None, timeout=30):
        non_decreasing_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": [{"id": 50}, {"id": 50}]})

    with patch.object(worker.requests, "get", side_effect=fake_non_decreasing):
        rows = worker.get_memories("agent", limit=2, max_pages=10)
    assert len(non_decreasing_calls) == 2
    assert len(rows) == 4

    capped_calls = []

    def fake_many_pages(url, params=None, headers=None, timeout=30):
        capped_calls.append(dict(params or {}))
        top = 100 - len(capped_calls) * 2
        return _mock_response(200, {"memories": [{"id": top}, {"id": top - 1}]})

    with patch.object(worker.requests, "get", side_effect=fake_many_pages):
        rows = worker.get_memories("agent", limit=2, max_pages=3)
    assert len(capped_calls) == 3
    assert len(rows) == 6


def test_parse_related_to_handles_json_list_and_malformed_inputs():
    assert worker.parse_related_to('["1", 2, " 3 "]') == {"1", "2", "3"}
    assert worker.parse_related_to([10, "20", None, True, {"bad": 1}, "", "  "]) == {"10", "20"}
    assert worker.parse_related_to("{invalid json") == set()
    assert worker.parse_related_to('{"not": "a list"}') == set()
    assert worker.parse_related_to(12345) == set()
    assert worker.parse_related_to(None) == set()


def test_reconciles_related_to_after_503_update_failures_without_duplicate_synthesis():
    # Pass 1: 5 unreflected rows -> /remember succeeds, /update fails with 503 on rows 2, 3, 4.
    store = [
        {"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}}
        for i in range(5, 0, -1)
    ]
    next_id = 100
    remember_calls = []
    update_attempts = []
    fail_update_on_pass_1 = True

    def fake_get(url, params=None, headers=None, timeout=30):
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
            row_id = json["id"]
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
    with (patch.object(worker.requests, "get", side_effect=fake_get),
          patch.object(worker.requests, "post", side_effect=fake_post),
          patch.object(worker, "synthesize_memories", synth_mock)):
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert synth_mock.await_count == 1
        assert set(update_attempts) == {1, 2, 3, 4, 5}

        # Pass 2: /update recovers; worker must backfill rows 1, 2, 3 and NOT re-synthesize.
        fail_update_on_pass_1 = False
        update_attempts.clear()
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert synth_mock.await_count == 1
        assert set(update_attempts) == {1, 2, 3}

        # Pass 3: everything is reflected; no further /remember or /update calls.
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
            row_id = json["id"]
            updated_ids.append(row_id)
            if row_id == 9:
                return _mock_response(404, {"detail": "Memory not found"})
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (patch.object(worker, "get_memories", return_value=rows),
          patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary")),
          patch.object(worker.requests, "post", side_effect=fake_post)):
        asyncio.run(worker.reflection_pass())

    assert remembered_projects == ["alpha", "beta"]
    assert updated_ids == [10, 9, 8, 7, 6, 5, 4, 3, 2, 1]


def test_reflection_pass_chunks_large_groups_and_respects_minimum():
    rows = (
        [{"id": i, "document": f"a{i}", "metadata": {"project": "alpha"}} for i in range(100, 75, -1)]  # 25 rows -> 20 + 5
        + [{"id": i, "document": f"b{i}", "metadata": {"project": "beta"}} for i in range(50, 27, -1)]  # 23 rows -> 20 (3 skipped)
    )
    synthesized_batches = []
    remember_batches = []
    updated_ids = []

    async def fake_synthesize(batch):
        synthesized_batches.append([m["id"] for m in batch])
        return f"summary of {len(batch)}"

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_batches.append((json["metadata"]["project"], json["related_to"]))
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            updated_ids.append(json["id"])
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (patch.object(worker, "get_memories", return_value=rows),
          patch.object(worker, "synthesize_memories", side_effect=fake_synthesize),
          patch.object(worker.requests, "post", side_effect=fake_post)):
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
    get_calls = []
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        get_calls.append(dict(params or {}))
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
            updated_ids.append(json["id"])
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (patch.object(worker.requests, "get", side_effect=fake_get),
          patch.object(worker.requests, "post", side_effect=fake_post),
          patch.object(worker, "synthesize_memories", AsyncMock(return_value="older summary"))):
        asyncio.run(worker.reflection_pass())

    assert len(get_calls) == 4
    expected_candidate_params = {
        "limit": 250,
        "include_inactive": "false",
        "document_max_chars": 1000,
        "reflected": "false",
        "exclude_source": "reflection_worker",
        "exclude_retention": "ephemeral",
    }
    expected_synthesis_params = {
        "limit": 250,
        "include_inactive": "false",
        "document_max_chars": 1,
        "source": "reflection_worker",
    }
    assert get_calls[0] == expected_candidate_params
    assert get_calls[1] == {**expected_candidate_params, "before_id": 16}
    assert get_calls[2] == expected_synthesis_params
    assert get_calls[3] == {**expected_synthesis_params, "before_id": 16}
    assert len(remember_calls) == 1
    assert remember_calls[0]["related_to"] == ["5", "4", "3", "2", "1"]
    assert updated_ids == [5, 4, 3, 2, 1]


def _filter_aware_page(store, params):
    before_id = params.get("before_id")
    limit = params["limit"]
    reflected = params.get("reflected")
    source = params.get("source")
    exclude_source = params.get("exclude_source")
    exclude_retention = params.get("exclude_retention")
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

    with patch.object(worker.requests, "get", side_effect=fake_get):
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
    get_calls = []
    remember_calls = []
    update_attempts = []
    fail_update_on_pass_1 = True

    def fake_get(url, params=None, headers=None, timeout=30):
        get_calls.append(dict(params or {}))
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
            row_id = json["id"]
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
    with (patch.object(worker.requests, "get", side_effect=fake_get),
          patch.object(worker.requests, "post", side_effect=fake_post),
          patch.object(worker, "synthesize_memories", synth_mock)):
        # Pass 1: synthesizes 5 rows, /update fails with 503 on 1, 2, 3.
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert synth_mock.await_count == 1
        assert set(update_attempts) == {1, 2, 3, 4, 5}
        assert len(get_calls) == 2
        assert get_calls[0]["reflected"] == "false"
        assert get_calls[0]["exclude_source"] == "reflection_worker"
        assert get_calls[0]["exclude_retention"] == "ephemeral"
        assert get_calls[0]["document_max_chars"] == 1000
        assert get_calls[1]["source"] == "reflection_worker"
        assert get_calls[1]["document_max_chars"] == 1

        # Pass 2: fetches only unreflected 1, 2, 3 and synthesis metadata, backfills without re-synthesizing.
        fail_update_on_pass_1 = False
        update_attempts.clear()
        get_calls.clear()
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert synth_mock.await_count == 1
        assert set(update_attempts) == {1, 2, 3}
        assert len(get_calls) == 2
        assert get_calls[1]["source"] == "reflection_worker"
        assert get_calls[1]["document_max_chars"] == 1

        # Pass 3: no unreflected candidates -> returns early and skips synthesis fetch.
        update_attempts.clear()
        get_calls.clear()
        asyncio.run(worker.reflection_pass())
        assert len(remember_calls) == 1
        assert update_attempts == []
        assert len(get_calls) == 1
        assert get_calls[0]["reflected"] == "false"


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
    get_calls = []
    remember_calls = []
    updated_ids = []

    def fake_get(url, params=None, headers=None, timeout=30):
        get_calls.append(dict(params or {}))
        return _mock_response(200, {"memories": _filter_aware_page(store, params or {})})

    def fake_post(url, json=None, headers=None, timeout=30):
        if url.endswith("/remember"):
            remember_calls.append(json)
            return _mock_response(200, {"success": True})
        if url.endswith("/update"):
            updated_ids.append(json["id"])
            return _mock_response(200, {"success": True})
        raise AssertionError(f"Unexpected URL {url}")

    with (patch.object(worker.requests, "get", side_effect=fake_get),
          patch.object(worker.requests, "post", side_effect=fake_post),
          patch.object(worker, "synthesize_memories", AsyncMock(return_value="summary"))):
        asyncio.run(worker.reflection_pass())

    candidate_calls = [call for call in get_calls if call.get("reflected") == "false"]
    synthesis_calls = [call for call in get_calls if call.get("source") == "reflection_worker"]
    assert len(candidate_calls) == 1
    assert len(synthesis_calls) == 1
    assert len(remember_calls) == 1
    assert remember_calls[0]["related_to"] == ["5", "4", "3", "2", "1"]
    assert updated_ids == [5, 4, 3, 2, 1]


def test_reflection_bounds_synthesis_calls_per_pass():
    rows = [{"id": i, "metadata": {"project": "hub"}} for i in range(300)]
    synth = AsyncMock(return_value=None)
    with patch.object(worker, "get_memories", return_value=rows), patch.object(worker, "synthesize_memories", synth):
        asyncio.run(worker.reflection_pass())
    assert synth.await_count == worker.MAX_SYNTHESIS_BATCHES_PER_PASS


def test_get_memories_raises_on_non_200_page_1():
    with patch.object(
        worker.requests,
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

    with patch.object(worker.requests, "get", side_effect=fake_get):
        with pytest.raises(requests.HTTPError) as exc_info:
            worker.get_memories("agent", limit=2)

    assert exc_info.value.response.status_code == 503
    assert len(calls) == 2
    assert calls[1]["before_id"] == 25


def test_get_memories_raises_on_unexpected_non_200_status():
    with patch.object(worker.requests, "get", return_value=_mock_response(204)):
        with pytest.raises(requests.HTTPError) as exc_info:
            worker.get_memories("agent", limit=2)
    assert exc_info.value.response is not None
    assert exc_info.value.response.status_code == 204


def test_reflection_pass_aborts_on_503_during_candidate_fetch():
    synth_mock = AsyncMock(return_value="summary")
    with (
        patch.object(
            worker.requests,
            "get",
            return_value=_mock_response(503, {"detail": "service unavailable"}),
        ),
        patch.object(worker.requests, "post") as post_mock,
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
        if params.get("reflected") == "false":
            return _mock_response(200, {"memories": candidates})
        if params.get("source") == "reflection_worker":
            return _mock_response(503, {"detail": "service unavailable"})
        raise AssertionError(f"Unexpected params {params}")

    synth_mock = AsyncMock(return_value="duplicate synthesis")
    with (
        patch.object(worker.requests, "get", side_effect=fake_get),
        patch.object(worker.requests, "post") as post_mock,
        patch.object(worker, "synthesize_memories", synth_mock),
    ):
        with pytest.raises(requests.HTTPError) as exc_info:
            asyncio.run(worker.reflection_pass())

    assert exc_info.value.response.status_code == 503
    assert synth_mock.await_count == 0
    post_mock.assert_not_called()


def test_reflection_pass_aborts_on_503_during_synthesis_dedup_page_2():
    candidates = [
        {"id": i, "document": f"note {i}", "metadata": {"project": "alpha"}}
        for i in range(5, 0, -1)
    ]
    synthesis_page_1 = [
        {
            "id": i,
            "document": "s",
            "metadata": {"source": "reflection_worker", "related_to": '["999"]'},
        }
        for i in range(500, 500 - worker.MEMORY_PAGE_SIZE, -1)
    ]
    synthesis_calls = []

    def fake_get(url, params=None, headers=None, timeout=30):
        params = params or {}
        if params.get("reflected") == "false":
            return _mock_response(200, {"memories": candidates})
        if params.get("source") == "reflection_worker":
            synthesis_calls.append(dict(params))
            if len(synthesis_calls) == 1:
                return _mock_response(200, {"memories": synthesis_page_1})
            return _mock_response(503, {"detail": "service unavailable"})
        raise AssertionError(f"Unexpected params {params}")

    synth_mock = AsyncMock(return_value="duplicate synthesis")
    with (
        patch.object(worker.requests, "get", side_effect=fake_get),
        patch.object(worker.requests, "post") as post_mock,
        patch.object(worker, "synthesize_memories", synth_mock),
    ):
        with pytest.raises(requests.HTTPError) as exc_info:
            asyncio.run(worker.reflection_pass())

    assert exc_info.value.response.status_code == 503
    assert len(synthesis_calls) == 2
    assert synthesis_calls[1]["before_id"] == 500 - worker.MEMORY_PAGE_SIZE + 1
    assert synth_mock.await_count == 0
    post_mock.assert_not_called()
