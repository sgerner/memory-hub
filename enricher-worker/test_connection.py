import asyncio
import json
import os
import sys
import time
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ClientSession, web

import connection as provider
import enrich_memory as enricher

FAKE_CODEX = r"""
import json, sys
def send(message): print(json.dumps(message), flush=True)
signed_in = False
for line in sys.stdin:
    message = json.loads(line)
    method, request, params = message.get("method"), message.get("id"), message.get("params") or {}
    if method == "account/read":
        send({"id": request, "result": {"account": {"type": "chatgpt", "email": "person@example.com", "planType": "plus"} if signed_in else None}})
    elif method == "model/list":
        send({"id": request, "result": {"data": [
            {"id": "small", "displayName": "Small", "isDefault": True, "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
            {"id": "secret", "hidden": True}]}})
    elif method == "account/login/start":
        send({"id": request, "result": {"loginId": "login", "verificationUrl": "https://example.com/device", "userCode": "ABCD-1234"}})
        signed_in = True
        send({"method": "account/login/completed", "params": {"loginId": "login", "success": True}})
    elif method == "thread/start":
        send({"id": request, "result": {"thread": {"id": params["model"]}}})
    elif method == "turn/start":
        send({"id": request, "result": {}})
        thread = params["threadId"]
        if thread == "crash":
            sys.exit(1)
        if thread == "limited":
            send({"method": "turn/completed", "params": {"threadId": thread, "turn": {"status": "failed", "error": {"message": "Usage limit reached", "codexErrorInfo": "usageLimitExceeded"}}}})
            continue
        send({"id": "tool", "method": "item/commandExecution/requestApproval", "params": {"threadId": thread}})
        refused = "error" in json.loads(sys.stdin.readline())
        send({"method": "item/completed", "params": {"threadId": thread, "item": {"type": "agentMessage", "text": f"effort={params.get('effort')} refused={refused}"}}})
        send({"method": "turn/completed", "params": {"threadId": thread, "turn": {"status": "completed"}}})
    elif request is not None:
        send({"id": request, "result": {}})
"""
API = {"type": "api_key", "provider": "test", "model": "m", "api_key": "sk-private", "protocol": "openai", "base_url": ""}


@pytest.fixture
def codex(tmp_path):
    script = tmp_path / "fake_codex.py"
    script.write_text(FAKE_CODEX)
    return lambda: provider.Codex(str(tmp_path / "home"), (sys.executable, str(script)))


async def call_server(handler, connection):
    app = web.Application()
    app.router.add_post("/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with ClientSession() as session:
            return await provider.call_api(session, {**connection, "base_url": f"http://127.0.0.1:{port}/v1"}, "system", "user")
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    "protocol,path,key_header,reply",
    [
        ("openai", "/v1/chat/completions", "Authorization", {"choices": [{"message": {"content": "hello"}}]}),
        ("responses", "/v1/responses", "Authorization", {"output": [{"type": "reasoning"}, {"content": [{"type": "output_text", "text": "hello"}]}]}),
        ("anthropic", "/v1/messages", "x-api-key", {"content": [{"type": "text", "text": "hello"}]}),
    ],
)
def test_each_protocol_sends_the_prompt_and_reads_the_reply(protocol, path, key_header, reply):
    async def handler(request):
        assert request.path == path
        assert "sk-private" in request.headers[key_header]
        body = await request.text()
        assert "system" in body and "user" in body
        return web.json_response(reply)

    assert asyncio.run(call_server(handler, {**API, "protocol": protocol})) == "hello"


@pytest.mark.parametrize(
    "status,headers,record,retry_after",
    [(429, {"Retry-After": "120"}, False, 120), (401, {}, False, None), (400, {}, True, None), (302, {"Location": "http://127.0.0.1:1/"}, False, None)],
)
def test_errors_hide_the_key_and_say_who_is_at_fault(status, headers, record, retry_after):
    async def handler(_request):
        return web.json_response({"error": {"message": "Bad key sk-private"}}, status=status, headers=headers)

    with pytest.raises(provider.ProviderError) as caught:
        asyncio.run(call_server(handler, API))
    assert str(caught.value) == f"HTTP {status}: Bad key ***"
    assert (caught.value.record, caught.value.retry_after) == (record, retry_after)


@pytest.mark.parametrize(
    "protocol,effort,expected",
    [
        ("openai", "minimal", {"reasoning_effort": "minimal"}),
        ("responses", "none", {"reasoning": {"effort": "none"}}),
        ("anthropic", "low", {"output_config": {"effort": "low"}}),
        ("anthropic", "none", {"thinking": {"type": "disabled"}}),
        ("anthropic", None, {}),
    ],
)
def test_effort_uses_each_protocols_own_setting(protocol, effort, expected):
    payload = provider._request({**API, "protocol": protocol, "effort": effort}, "system", "user")[2]
    settings = ("reasoning_effort", "reasoning", "output_config", "thinking")
    assert {key: payload[key] for key in settings if key in payload} == expected


def test_a_rejected_effort_is_retried_once_without_it():
    seen = []

    async def handler(request):
        seen.append("reasoning_effort" in await request.json())
        if seen[-1]:
            return web.json_response({"error": {"message": "Unknown setting"}}, status=400)
        return web.json_response({"choices": [{"message": {"content": "hello"}}]})

    assert asyncio.run(call_server(handler, {**API, "effort": "low"})) == "hello"
    assert seen == [True, False]


def test_opencode_gets_a_session_id_and_other_providers_do_not():
    assert provider.opencode_headers("https://opencode.ai/zen/go/v1")["x-opencode-session"]
    assert provider.opencode_headers("https://opencode.ai.example.com/v1") == {}


def test_codex_refuses_tools_and_returns_the_message(codex):
    async def run():
        client = codex()
        try:
            return await client.complete({"model": "small", "effort": "low"}, "system", "user")
        finally:
            await client.close()

    assert asyncio.run(run()) == "effort=low refused=True"


def test_codex_reports_limits_and_restarts_after_a_crash(codex):
    async def run():
        client = codex()
        try:
            with pytest.raises(provider.ProviderError, match="Usage limit reached") as limited:
                await client.complete({"model": "limited"}, "system", "user")
            with pytest.raises(provider.ProviderError, match="stopped unexpectedly"):
                await client.complete({"model": "crash"}, "system", "user")
            return limited.value.retry_after, await client.complete({"model": "small"}, "system", "user")
        finally:
            await client.close()

    assert asyncio.run(run()) == (1800, "effort=None refused=True")


FLAKY_INIT_CODEX = r"""
import json, os, sys
mode, fail_path, ready_path = sys.argv[1], sys.argv[2], sys.argv[3]
def send(message): print(json.dumps(message), flush=True)
should_fail = os.path.exists(fail_path)
initialized = False
for line in sys.stdin:
    message = json.loads(line)
    method, request = message.get("method"), message.get("id")
    if method == "initialize":
        if should_fail and mode in ("timeout", "cancel"):
            with open(ready_path, "w") as handle:
                handle.write(str(os.getpid()))
            continue
        if should_fail and mode == "error":
            send({"id": request, "error": {"code": -32000, "message": "init failed"}})
            continue
        send({"id": request, "result": {}})
    elif method == "initialized":
        initialized = True
    elif request is not None:
        send({"id": request, "result": {"pid": os.getpid(), "initialized": initialized}})
"""


def _make_flaky_codex(tmp_path, mode):
    script = tmp_path / f"flaky_{mode}.py"
    script.write_text(FLAKY_INIT_CODEX)
    fail_path = tmp_path / f"fail_{mode}.txt"
    fail_path.write_text("1")
    ready_path = tmp_path / f"ready_{mode}.txt"
    client = provider.Codex(
        str(tmp_path / f"home_{mode}"),
        (sys.executable, str(script), mode, str(fail_path), str(ready_path)),
    )
    return client, fail_path, ready_path


@pytest.mark.parametrize("mode", ["timeout", "error"])
def test_codex_tears_down_subprocess_on_initialize_failure_and_recovers(tmp_path, mode):
    async def run():
        client, fail_path, _ = _make_flaky_codex(tmp_path, mode)
        original_send = client._send
        seen_pids = []

        async def fast_init_send(method, params, timeout=60):
            if client.process is not None:
                seen_pids.append(client.process.pid)
            short_timeout = 0.2 if method == "initialize" and mode == "timeout" and fail_path.exists() else timeout
            return await original_send(method, params, short_timeout)

        client._send = fast_init_send
        try:
            expected_error = "did not answer in time" if mode == "timeout" else "init failed"
            with pytest.raises(provider.ProviderError, match=expected_error):
                await client.call("ping", {})
            assert client.process is None
            assert client.reader is None
            first_pid = seen_pids[0]
            with pytest.raises(ProcessLookupError):
                os.kill(first_pid, 0)
            # Closing again after failed startup remains idempotent.
            await client.close()

            fail_path.unlink()
            result = await client.call("ping", {})
            assert result["initialized"] is True
            assert result["pid"] != first_pid
            assert client.process is not None and client.process.pid == result["pid"]
        finally:
            await client.close()

    asyncio.run(run())


def test_codex_tears_down_subprocess_on_initialize_cancel_and_recovers(tmp_path):
    async def run():
        client, fail_path, ready_path = _make_flaky_codex(tmp_path, "cancel")
        try:
            task = asyncio.create_task(client.call("ping", {}))
            deadline = time.monotonic() + 5
            while not ready_path.exists():
                assert time.monotonic() < deadline, "fake codex did not receive initialize in time"
                await asyncio.sleep(0.01)
            first_pid = int(ready_path.read_text())
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert client.process is None
            assert client.reader is None
            with pytest.raises(ProcessLookupError):
                os.kill(first_pid, 0)
            # Closing again after cancelled startup remains idempotent.
            await client.close()

            fail_path.unlink()
            result = await client.call("ping", {})
            assert result["initialized"] is True
            assert result["pid"] != first_pid
            assert client.process is not None and client.process.pid == result["pid"]
        finally:
            await client.close()

    asyncio.run(run())


def test_control_signs_in_and_never_publishes_the_email(codex, tmp_path):
    status_path = tmp_path / "status.json"

    async def run():
        client = codex()
        test = AsyncMock(side_effect=provider.ProviderError("No credit"))
        control = provider.Control(client, test)
        try:
            await control.handle({"id": "1", "action": "login"})
            await control.login
            await control.handle({"id": "2", "action": "test"})
        finally:
            await client.close()

    with patch.object(provider, "STATUS_PATH", str(status_path)):
        asyncio.run(run())
    status = json.loads(status_path.read_text())
    assert status["request_id"] == "2" and status["busy"] is False
    assert status["chatgpt"] == {
        "state": "signed_in",
        "plan": "plus",
        "models": [{"id": "small", "name": "Small", "default": True, "effort": "low"}],
    }
    assert status["test"]["ok"] is False and status["test"]["message"] == "No credit"
    assert "person@example.com" not in status_path.read_text()


def test_pause_backs_off_and_starts_over_for_a_new_provider():
    pause = provider.Pause()
    pause.use(API)
    pause.failed(provider.ProviderError("down"), ("agent", 1))
    pause.failed(provider.ProviderError("down"), ("agent", 2))
    assert pause.failures == 1 and 25 < pause.until - time.time() <= 30
    pause.until = 0
    pause.failed(provider.ProviderError("limited", retry_after=600), ("agent", 1))
    assert pause.until - time.time() > 590
    pause.use({**API, "model": "other"})
    assert not pause.active() and pause.error == ""


def test_pause_ignores_stale_or_unversioned_success_during_active_pause_and_recovers():
    pause = provider.Pause()
    pause.use(API)
    before_failure = pause.generation

    pause.failed(provider.ProviderError("HTTP 429: Rate limited", retry_after=1800), ("agent", 1))
    after_failure = pause.generation
    expected_until = pause.until
    assert after_failure > before_failure
    assert pause.active() and pause.failures == 1

    # A stale in-flight request from before the failure cannot clear the pause.
    pause.succeeded(before_failure)
    assert pause.active()
    assert pause.until == expected_until
    assert pause.failures == 1
    assert pause.error == "HTTP 429: Rate limited"

    # A no-argument succeeded() call during an active pause is also ignored.
    pause.succeeded()
    assert pause.active()
    assert pause.until == expected_until
    assert pause.failures == 1
    assert pause.error == "HTTP 429: Rate limited"

    # Another failure while already paused still increments generation.
    pause.failed(provider.ProviderError("HTTP 429: Still limited", retry_after=1800), ("agent", 2))
    assert pause.generation > after_failure
    assert pause.failures == 1
    pause.succeeded(after_failure)
    assert pause.active()
    assert pause.error == "HTTP 429: Still limited"

    # Once the pause expires, a fresh request with the current generation (or no-arg succeeded()) clears it.
    pause.until = 0.0
    assert not pause.active()
    pause.succeeded(pause.generation)
    assert not pause.active()
    assert pause.until == 0.0
    assert pause.failures == 0
    assert pause.error == ""

    # No-arg succeeded() also clears expired failure state.
    pause.failed(provider.ProviderError("HTTP 503: Unavailable"), ("agent", 3))
    pause.until = 0.0
    pause.succeeded()
    assert pause.failures == 0 and pause.error == ""

    # Switching providers advances generation monotonically so old requests cannot match a new pause.
    old_provider_gen = pause.generation
    pause.use({**API, "model": "other"})
    assert pause.generation > old_provider_gen
    pause.failed(provider.ProviderError("HTTP 429: New provider limited", retry_after=120), ("agent", 4))
    pause.succeeded(old_provider_gen)
    assert pause.active() and pause.failures == 1


def test_manual_test_connection_clears_active_pause_unless_concurrent_failure_occurs():
    async def run():
        runtime = enricher.WorkerRuntime()
        runtime.pause.use(API)
        runtime.pause.failed(provider.ProviderError("HTTP 429: Rate limited", retry_after=1800), ("agent", 1))
        assert runtime.pause.active()

        # When no concurrent failure occurs, manual test_connection() clears the active pause.
        with (
            patch.object(provider, "load_connection", return_value=API),
            patch.object(provider, "complete", AsyncMock(return_value='{"title": "T", "summary": "S"}')),
        ):
            await runtime.test_connection()
        assert not runtime.pause.active()
        assert runtime.pause.failures == 0
        assert runtime.pause.error == ""

        # If a concurrent failure occurs while test_connection() is in flight, the pause stays intact.
        runtime.pause.failed(provider.ProviderError("HTTP 429: Rate limited", retry_after=1800), ("agent", 2))
        assert runtime.pause.active()

        async def complete_with_concurrent_failure(*_args, **_kwargs):
            runtime.pause.failed(provider.ProviderError("HTTP 429: Concurrent failure", retry_after=1800), ("agent", 3))
            return '{"title": "T", "summary": "S"}'

        with (
            patch.object(provider, "load_connection", return_value=API),
            patch.object(provider, "complete", side_effect=complete_with_concurrent_failure),
        ):
            await runtime.test_connection()
        assert runtime.pause.active()
        assert runtime.pause.failures == 1
        assert runtime.pause.error == "HTTP 429: Concurrent failure"

    asyncio.run(run())


def test_pause_gives_up_on_a_note_the_provider_keeps_rejecting():
    pause = provider.Pause()
    pause.use(API)
    for attempt in range(1, 4):
        pause.failed(provider.ProviderError("too long", record=True), ("code", 1))
        assert pause.record_failures[("code", 1)] == attempt
        assert not pause.active()
        assert pause.failures == 0
        assert pause.error == ""
    assert pause.gave_up_on(("code", 1)) and not pause.gave_up_on(("code", 2))
    # Switching provider or model clears record_failures so skipped notes retry automatically.
    pause.use({**API, "model": "larger"})
    assert not pause.gave_up_on(("code", 1))


def test_batch_isolates_record_errors_and_finishes_healthy_siblings():
    async def run():
        runtime = enricher.WorkerRuntime()
        pending = [
            {"id": 1, "category": "documents", "content": "poison note", "metadata": {}},
            {"id": 2, "category": "documents", "content": "healthy alpha", "metadata": {}},
            {"id": 3, "category": "documents", "content": "healthy beta", "metadata": {}},
        ]

        async def fake_complete(_session, _codex, _connection, _system, user):
            if "poison note" in user:
                raise provider.ProviderError("HTTP 413: Payload too large", record=True)
            return '{"title": "T", "summary": "S"}'

        statuses = []
        with (
            patch.object(provider, "load_connection", return_value=API),
            patch.object(provider, "complete", side_effect=fake_complete),
            patch.object(enricher, "fetch_pending_memories", AsyncMock(return_value=pending)),
            patch.object(enricher, "update_memory", AsyncMock(return_value=True)) as update,
            patch.object(enricher, "save_status", side_effect=statuses.append),
        ):
            processed = await enricher.enrich_batch(runtime)
            await runtime.close()
            return processed, runtime.pause, update, statuses[-1]

    processed, pause, update, status = asyncio.run(run())
    assert processed is True
    assert update.await_count == 2
    assert sorted(call.args[1] for call in update.await_args_list) == [2, 3]
    assert not pause.active()
    assert pause.failures == 0
    assert pause.record_failures == {("documents", 1): 1}
    assert status["status"] == "idle"
    assert status["items_processed"] == 2
    assert status["items_remaining"] == 0


def test_batch_cancels_siblings_and_defers_on_provider_error():
    async def run():
        runtime = enricher.WorkerRuntime()
        sibling_started = asyncio.Event()
        never_set = asyncio.Event()
        cancelled = []
        pending = [
            {"id": 1, "category": "documents", "content": "fails provider", "metadata": {}},
            {"id": 2, "category": "documents", "content": "in flight sibling", "metadata": {}},
        ]

        async def fake_complete(_session, _codex, _connection, _system, user):
            if "in flight sibling" in user:
                sibling_started.set()
                try:
                    await never_set.wait()
                except asyncio.CancelledError:
                    cancelled.append(2)
                    raise
            await sibling_started.wait()
            raise provider.ProviderError("HTTP 429: Rate limited", retry_after=120, record=False)

        statuses = []
        with (
            patch.object(provider, "load_connection", return_value=API),
            patch.object(provider, "complete", side_effect=fake_complete),
            patch.object(enricher, "fetch_pending_memories", AsyncMock(return_value=pending)),
            patch.object(enricher, "update_memory", AsyncMock(return_value=True)) as update,
            patch.object(enricher, "save_status", side_effect=statuses.append),
        ):
            processed = await enricher.enrich_batch(runtime)
            await runtime.close()
            return processed, runtime.pause, update, cancelled, statuses[-1]

    processed, pause, update, cancelled, status = asyncio.run(run())
    assert processed is False
    assert cancelled == [2]
    assert update.await_count == 0
    assert pause.active()
    assert pause.failures == 1
    assert status["status"] == "deferred"
    assert status["last_error"] == "HTTP 429: Rate limited"


def test_batch_preserves_pause_when_in_flight_sibling_succeeds_after_429():
    async def run():
        runtime = enricher.WorkerRuntime()
        both_in_flight = asyncio.Event()
        started = 0
        failed_first = asyncio.Event()
        pending = [
            {"id": 1, "category": "documents", "content": "fails with 429", "metadata": {}},
            {"id": 2, "category": "documents", "content": "completes with 200", "metadata": {}},
        ]

        async def fake_complete(_session, _codex, _connection, _system, user):
            nonlocal started
            started += 1
            if started == 2:
                both_in_flight.set()
            await both_in_flight.wait()
            if "fails with 429" in user:
                failed_first.set()
                raise provider.ProviderError("HTTP 429: Rate limited", retry_after=1800, record=False)
            await failed_first.wait()
            # Return HTTP 200 in the same event-loop turn as the 429 before cancellation lands.
            return '{"title": "T", "summary": "S"}'

        statuses = []
        events = []
        orig_failed = runtime.pause.failed
        orig_succeeded = runtime.pause.succeeded

        def spy_failed(*args, **kwargs):
            events.append("failed")
            return orig_failed(*args, **kwargs)

        def spy_succeeded(*args, **kwargs):
            events.append(("succeeded", args))
            return orig_succeeded(*args, **kwargs)

        complete_mock = AsyncMock(side_effect=fake_complete)
        with (
            patch.object(runtime.pause, "failed", side_effect=spy_failed),
            patch.object(runtime.pause, "succeeded", side_effect=spy_succeeded),
            patch.object(provider, "load_connection", return_value=API),
            patch.object(provider, "complete", complete_mock),
            patch.object(enricher, "fetch_pending_memories", AsyncMock(return_value=pending)) as fetch,
            patch.object(enricher, "update_memory", AsyncMock(return_value=True)),
            patch.object(enricher, "save_status", side_effect=statuses.append),
        ):
            processed_first = await enricher.enrich_batch(runtime)
            first_status = statuses[-1]
            # Next cycle must see the active pause and skip calling the provider.
            processed_second = await enricher.enrich_batch(runtime)
            second_status = statuses[-1]
            await runtime.close()
            return processed_first, processed_second, runtime.pause, fetch.await_count, complete_mock.await_count, first_status, second_status, events

    processed_first, processed_second, pause, fetch_count, complete_count, first_status, second_status, events = asyncio.run(run())
    assert events[0] == "failed"
    assert len(events) == 2 and events[1][0] == "succeeded" and events[1][1][0] < pause.generation
    assert processed_first is False
    assert processed_second is False
    assert fetch_count == 1
    assert complete_count == 2
    assert pause.active()
    assert pause.until - time.time() > 1700
    assert pause.failures == 1
    assert pause.error == "HTTP 429: Rate limited"
    assert first_status["status"] == "deferred"
    assert first_status["last_error"] == "HTTP 429: Rate limited"
    assert second_status["status"] == "deferred"
    assert second_status["last_error"] == "HTTP 429: Rate limited"
    assert second_status["paused_until"]


def test_fetch_pending_paginates_past_given_up_records():
    class _FakeResp:
        def __init__(self, memories):
            self.status = 200
            self._memories = memories

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def json(self):
            return {"success": True, "memories": self._memories}

    class _FakeSession:
        def __init__(self, pages):
            self.pages = pages
            self.calls = []

        def get(self, url, params=None, headers=None, timeout=None):
            self.calls.append((url, dict(params or {})))
            before_id = params.get("before_id")
            return _FakeResp(self.pages.get(before_id, []))

    pause = provider.Pause()
    for bad_id in (200, 199, 198):
        for _ in range(provider.MAX_RECORD_FAILURES):
            pause.failed(provider.ProviderError("HTTP 400: rejected", record=True), ("documents", bad_id))

    pages = {
        None: [
            {"id": 200, "document": "poison 1", "metadata": {}},
            {"id": 199, "document": "poison 2", "metadata": {}},
            {"id": 198, "document": "poison 3", "metadata": {}},
        ],
        198: [
            {"id": 197, "document": "healthy 1", "metadata": {}},
            {"id": 196, "document": "healthy 2", "metadata": {}},
        ],
    }
    session = _FakeSession(pages)
    settings = {"enrich_categories": ["documents"], "batch_size": 3, "text_limit": 8000}

    pending = asyncio.run(enricher.fetch_pending_memories(session, settings, should_skip=pause.gave_up_on))

    assert [item["id"] for item in pending] == [197, 196]
    assert len(session.calls) == 2
    assert "before_id" not in session.calls[0][1]
    assert session.calls[1][1]["before_id"] == 198


def test_enrich_batch_paginates_past_100_poison_rows_and_retries_on_model_switch():
    class _FakeResp:
        def __init__(self, memories):
            self.status = 200
            self._memories = memories

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def json(self):
            return {"success": True, "memories": self._memories}

    async def run():
        # 100 poison rows (ids 102..3) ahead of 2 healthy rows (ids 2, 1) in id DESC order.
        rows = [
            {"id": i, "document": f"poison {i}", "metadata": {}}
            for i in range(102, 2, -1)
        ] + [
            {"id": 2, "document": "healthy 2", "metadata": {}},
            {"id": 1, "document": "healthy 1", "metadata": {}},
        ]
        enriched_ids = set()

        class _FakeSession:
            closed = False

            def get(self, _url, params=None, headers=None, timeout=None):
                before_id = params.get("before_id")
                limit = int(params.get("limit", 100))
                page = [
                    row
                    for row in rows
                    if row["id"] not in enriched_ids
                    and (before_id is None or row["id"] < int(before_id))
                ][:limit]
                return _FakeResp(page)

            async def close(self):
                self.closed = True

        active_model = {"connection": API}

        async def fake_complete(_session, _codex, connection, _system, user):
            if connection["model"] == "m" and "poison " in user:
                raise provider.ProviderError("HTTP 422: Policy rejected", record=True)
            return '{"title": "T", "summary": "S"}'

        async def fake_update(_session, memory_id, *_args, **_kwargs):
            enriched_ids.add(memory_id)
            return True

        runtime = enricher.WorkerRuntime()
        fake_session = _FakeSession()
        settings = {"enrich_categories": ["documents"], "batch_size": 100, "sleep_interval": 10, "text_limit": 8000, "email_strategy": "all", "email_max_chars": 1500, "email_require_no_attachments": True}

        with (
            patch.object(provider, "load_connection", side_effect=lambda: active_model["connection"]),
            patch.object(provider, "complete", side_effect=fake_complete),
            patch.object(enricher, "load_settings", return_value=settings),
            patch.object(runtime, "ensure_session", AsyncMock(return_value=fake_session)),
            patch.object(enricher, "update_memory", side_effect=fake_update),
            patch.object(enricher, "save_status"),
        ):
            # 3 cycles exhaust MAX_RECORD_FAILURES on all 100 poison rows without activating global Pause.
            for _ in range(provider.MAX_RECORD_FAILURES):
                await enricher.enrich_batch(runtime)
                assert not runtime.pause.active()
                assert runtime.pause.failures == 0

            # Cycle 4 paginates past all 100 given-up poison rows and enriches healthy rows 2 and 1.
            await enricher.enrich_batch(runtime)
            after_skip_ids = set(enriched_ids)

            # Switching to a larger model clears record_failures and automatically retries poison rows.
            active_model["connection"] = {**API, "model": "larger"}
            await enricher.enrich_batch(runtime)
            after_switch_ids = set(enriched_ids)

        return after_skip_ids, after_switch_ids

    after_skip_ids, after_switch_ids = asyncio.run(run())
    assert after_skip_ids == {1, 2}
    assert len(after_switch_ids) == 102


def run_batch(complete, chosen=API):
    async def run():
        runtime = enricher.WorkerRuntime()
        pending = [{"id": 1, "category": "agent", "content": "note", "metadata": {}}]
        with (
            patch.object(provider, "load_connection", return_value=chosen),
            patch.object(provider, "complete", complete),
            patch.object(enricher, "fetch_pending_memories", AsyncMock(return_value=pending)) as fetch,
            patch.object(enricher, "update_memory", AsyncMock(return_value=True)) as update,
            patch.object(enricher, "save_status") as status,
        ):
            await enricher.enrich_batch(runtime)
            await enricher.enrich_batch(runtime)
            await runtime.close()
            return fetch.await_count, update, status.call_args.args[0]

    return asyncio.run(run())


def test_batch_uses_the_chosen_provider():
    complete = AsyncMock(return_value='{"title": "T", "summary": "S"}')
    _, update, status = run_batch(complete)
    assert update.await_args.args[4]["summary"] == "S"
    assert status["primary_provider"] == "test:m"
    assert "sk-private" not in json.dumps(status)


def test_batch_waits_after_a_failure_and_says_why():
    complete = AsyncMock(side_effect=provider.ProviderError("HTTP 401: Bad key"))
    fetched, update, status = run_batch(complete)
    assert (fetched, complete.await_count, update.await_count) == (1, 1, 0)
    assert status["status"] == "deferred" and status["last_error"] == "HTTP 401: Bad key" and status["paused_until"]


def test_batch_leaves_notes_waiting_until_a_provider_is_chosen():
    complete = AsyncMock()
    fetched, update, status = run_batch(complete, chosen=None)
    assert (fetched, complete.await_count, update.await_count) == (0, 0, 0)
    assert status["status"] == "waiting" and status["primary_provider"] == "none"


def test_reflection_uses_the_chosen_provider():
    async def run():
        runtime = enricher.WorkerRuntime()
        seen = []

        async def one_pass(complete):
            seen.append(await complete("system", "notes"))

        with (
            patch.object(provider, "load_connection", return_value=API),
            patch.object(provider, "complete", AsyncMock(return_value="combined")) as complete,
            patch.object(enricher, "REFLECTION_START_DELAY_SECONDS", 0),
            patch.object(enricher.reflection_worker, "worker_loop", one_pass),
        ):
            await runtime.reflect()
        return seen, complete.await_args.args[2:]

    assert asyncio.run(run()) == (["combined"], (API, "system", "notes"))


def test_incomplete_or_missing_choice_is_ignored(tmp_path):
    path = tmp_path / "enrichment-provider.json"
    with patch.object(provider, "CONNECTION_PATH", str(path)):
        assert provider.load_connection() is None
        for value in ({"type": "builtin"}, {"type": "api_key", "model": "m"}, []):
            path.write_text(json.dumps(value))
            assert provider.load_connection() is None
        path.write_text(json.dumps({"type": "chatgpt", "model": "small"}))
        assert provider.load_connection()["model"] == "small"
