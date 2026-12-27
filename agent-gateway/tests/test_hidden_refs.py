"""Restricted gateways keep links the caller cannot see and mask them in free text."""
import asyncio
import importlib
import json

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

HEADERS = {"Authorization": "Bearer gw-secret"}
ALL = "agent,emails,obsidian,documents,code"


def load(monkeypatch, enabled="agent,code"):
    monkeypatch.setenv("MEMORY_GATEWAY_TOKEN", "gw-secret")
    monkeypatch.setenv("MEMORY_CATEGORIES", ALL)
    monkeypatch.setenv("MEMORY_GATEWAY_CATEGORIES", enabled)
    import main as gateway

    return importlib.reload(gateway)


def serve(monkeypatch, gateway, document="", metadata=None, read_status=200):
    """Put a fake backend behind the real client, so masking is exercised."""
    calls = []

    def handle(request):
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, params, body))
        if request.url.path == "/update":
            return httpx.Response(200, json={"success": True})
        if request.url.path == "/supersede":
            return httpx.Response(200, json={"memory": {"id": "50", "document": body["content"], "metadata": {}}})
        if read_status != 200:
            return httpx.Response(read_status, json={"detail": "boom"})
        memory = {"id": "42", "metadata": metadata or {}}
        if params.get("include_document") != "false":
            memory["document"] = document
            if "document_offset" in params:
                start, size = int(params["document_offset"]), int(params["document_limit"])
                assert size <= 16000
                memory.update(document=document[start:start + size], document_length=len(document))
        return httpx.Response(200, json={"memory": memory})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://backend")
    monkeypatch.setattr(gateway.backend, "client", client)
    return calls


def writes(calls):
    return [body for method, _, _, body in calls if method == "POST"]


@pytest.mark.parametrize("text,expected", [
    ("see emails/97.", "see emails/••."),
    ("(Emails/97, EMAIL/8)", "(Emails/••, EMAIL/•)"),
    ("emails / #97 and emails/#97", "emails / #•• and emails/#••"),
    ('["code/2","emails/97"]', '["code/2","emails/••"]'),
    ("documents/3\nobsidian/4", "documents/•\nobsidian/•"),
    ("http://a.test then emails/97", "http://a.test then emails/••"),
])
def test_masks_disabled_references(monkeypatch, text, expected):
    gateway = load(monkeypatch)
    assert gateway.mask_hidden_refs(text) == expected


@pytest.mark.parametrize("text", [
    "https://x.com/emails/97", "https://x.com/?ref=emails/97", "/srv/emails/97", "src\\emails/97",
    "emails/97abc", "emails/97/raw", "emails/97.eml", "myemails/97", "old.emails/97",
    "code/2", "src/code/2", "code/2/3", "emails/x", "emails 97",
])
def test_leaves_other_text_alone(monkeypatch, text):
    gateway = load(monkeypatch)
    assert gateway.mask_hidden_refs(text) == text


def test_responses_are_masked_and_raw_reads_are_not(monkeypatch):
    gateway = load(monkeypatch)
    metadata = {"title": "Re emails/97", "related_to": '["code/2","emails/97"]'}
    serve(monkeypatch, gateway, "See emails/97", metadata)

    got = TestClient(gateway.app).get("/v1/memories/agent/42", headers=HEADERS).json()
    raw = asyncio.run(gateway.backend.get("/memories/agent/42", raw=True))

    assert got["document"] == "See emails/••"
    assert got["metadata"] == {"title": "Re emails/••", "related_to": '["code/2"]'}
    assert raw["memory"] == {"id": "42", "document": "See emails/97", "metadata": metadata}


@pytest.mark.parametrize("ref", ["emails/1234567", "emails / #1234567"])
def test_chunk_edges_never_reveal_a_reference(monkeypatch, ref):
    gateway = load(monkeypatch)
    document = "a " * 150 + ref + " b" * 150 + " https://x.test/emails/5"
    serve(monkeypatch, gateway, document)
    expected = document.replace("1234567", "•" * 7)

    for size in (1, 3, 7, 301, 305, 4000):
        chunks, offset = [], 0
        while offset is not None:
            page = asyncio.run(gateway.memory_read("agent", "42", offset=offset, limit=size))
            assert page["total"] == len(document)
            assert page["offset"] == offset
            assert page["next_offset"] in (offset + size, None)
            chunks.append(page["text"])
            offset = page["next_offset"]
        assert "".join(chunks) == expected, size


def test_full_size_page_fits_the_backend_limit(monkeypatch):
    gateway = load(monkeypatch)
    serve(monkeypatch, gateway, "a" * 40000)

    page = asyncio.run(gateway.memory_read("agent", "42", offset=200, limit=16000))

    assert page["next_offset"] == 200 + len(page["text"]) == 200 + 16000 - 2 * gateway.MASK_MARGIN


def test_summaries_are_masked_before_truncation(monkeypatch):
    gateway = load(monkeypatch)
    row = {"category": "agent", "id": "1", "document": "x" * 251 + " emails/97", "metadata": {}}
    monkeypatch.setattr(gateway.backend, "client", httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"results": [row]})),
        base_url="http://backend"))

    result = asyncio.run(gateway.memory_recall("q", categories=["agent"]))

    assert result["results"][0]["summary"].endswith("emails/…")


STORED = {"related_to": '["code/2", "emails/097", "Documents/3", "gone/1", "a/b/c", "7"]'}
HIDDEN = ["emails/97", "documents/3"]


@pytest.mark.parametrize("supplied,expected", [
    (["code/5"], ["code/5", *HIDDEN]),
    ([], HIDDEN),
    (["emails/97", "8"], ["emails/97", "8", "documents/3"]),
    ([f"code/{n}" for n in range(50)], [*(f"code/{n}" for n in range(50)), *HIDDEN]),
])
def test_patch_and_supersede_keep_hidden_links(monkeypatch, supplied, expected):
    gateway = load(monkeypatch)
    calls = serve(monkeypatch, gateway, metadata=STORED)

    patched = asyncio.run(gateway.memory_patch("agent", "42", related_to=supplied))
    superseded = asyncio.run(gateway.memory_supersede("agent", "42", "new", category="code", related_to=supplied))

    assert [body["related_to"] for body in writes(calls)] == [expected, expected]
    reads = [(path, params) for method, path, params, _ in calls if method == "GET"]
    assert reads == [("/memories/agent/42", {"include_document": "false"})] * 2
    for response in (patched, superseded):
        assert "97" not in json.dumps(response)


def test_links_supplied_through_metadata_keep_hidden_links(monkeypatch):
    gateway = load(monkeypatch)
    calls = serve(monkeypatch, gateway, metadata=STORED)

    asyncio.run(gateway.memory_patch("agent", "42", metadata={"related_to": '["code/5"]'}))
    asyncio.run(gateway.memory_supersede("agent", "42", "new", metadata={"related_to": "code/5"}))

    assert [body["related_to"] for body in writes(calls)] == [["code/5", *HIDDEN]] * 2


def test_omitted_related_to_needs_no_read(monkeypatch):
    gateway = load(monkeypatch)
    calls = serve(monkeypatch, gateway, metadata=STORED)

    asyncio.run(gateway.memory_patch("agent", "42", content="c"))
    asyncio.run(gateway.memory_supersede("agent", "42", "new"))
    # A blank metadata value still lets the backend inherit every stored link.
    asyncio.run(gateway.memory_supersede("agent", "42", "new", metadata={"related_to": " "}))

    assert [method for method, *_ in calls] == ["POST"] * 3
    assert all("related_to" not in body for body in writes(calls))


@pytest.mark.parametrize("read_status", [404, 500])
def test_failed_pre_read_writes_nothing(monkeypatch, read_status):
    gateway = load(monkeypatch)
    calls = serve(monkeypatch, gateway, read_status=read_status)

    for write in (
        gateway.memory_patch("agent", "42", related_to=[]),
        gateway.memory_supersede("agent", "42", "new", related_to=[]),
    ):
        with pytest.raises(HTTPException):
            asyncio.run(write)
    assert writes(calls) == []


def test_unrestricted_gateway_is_unchanged(monkeypatch):
    gateway = load(monkeypatch, ALL)
    document = "See emails/97"
    calls = serve(monkeypatch, gateway, document, STORED)

    assert gateway.mask_hidden_refs(document) == document
    assert asyncio.run(gateway.memory_get("agent", "42"))["document"] == document
    page = asyncio.run(gateway.memory_read("agent", "42", offset=4, limit=16000))
    asyncio.run(gateway.memory_patch("agent", "42", related_to=[]))
    asyncio.run(gateway.memory_supersede("agent", "42", "new", related_to=["code/5"]))

    assert page["text"] == "emails/97"
    assert calls[1][2] == {"document_offset": "4", "document_limit": "16000"}
    assert [method for method, *_ in calls[2:]] == ["POST", "POST"]
    assert [body["related_to"] for body in writes(calls)] == [[], ["code/5"]]


def test_masked_text_cannot_be_written_back(monkeypatch):
    gateway = load(monkeypatch)
    calls = serve(monkeypatch, gateway, "see emails/97")
    client = TestClient(gateway.app)
    shown = asyncio.run(gateway.memory_read("agent", "42"))["text"]
    assert shown == "see emails/••"

    patched = client.patch("/v1/memories/agent/42", headers=HEADERS, json={"content": shown})
    titled = client.patch("/v1/memories/agent/42", headers=HEADERS, json={"metadata": {"title": "emails / #••"}})
    with pytest.raises(HTTPException) as superseded:
        asyncio.run(gateway.memory_supersede("agent", "42", shown))
    assert patched.status_code == titled.status_code == superseded.value.status_code == 422
    assert "hidden by this gateway" in patched.json()["detail"]
    assert writes(calls) == []

    assert client.patch("/v1/memories/agent/42", headers=HEADERS, json={"content": "• a bullet"}).status_code == 200


def test_unrestricted_gateway_accepts_mask_characters(monkeypatch):
    gateway = load(monkeypatch, ALL)
    calls = serve(monkeypatch, gateway)
    asyncio.run(gateway.memory_supersede("agent", "42", "emails/••"))
    assert len(writes(calls)) == 1


def test_mask_hidden_refs_caches_regex_and_invalidates_on_category_change(monkeypatch):
    gateway = load(monkeypatch, "agent,code")
    gateway._hidden_ref_matcher.cache_clear()

    compile_calls = 0
    real_compile = gateway.re.compile

    def counting_compile(*args, **kwargs):
        nonlocal compile_calls
        compile_calls += 1
        return real_compile(*args, **kwargs)

    monkeypatch.setattr(gateway.re, "compile", counting_compile)

    assert gateway.mask_hidden_refs("see emails/97 and documents/3") == "see emails/•• and documents/•"
    assert gateway.mask_hidden_refs("another email/8") == "another email/•"
    assert compile_calls == 1

    # Deduplicated lowercase prefixes: "email" covers "emails".
    _, prefixes = gateway._hidden_ref_matcher(frozenset(gateway.CONFIGURED_CATEGORIES) - frozenset(gateway.DEFAULT_CATEGORIES))
    assert "email" in prefixes
    assert "emails" not in prefixes

    # Dynamic category update compiles a fresh matcher and changes masking immediately.
    monkeypatch.setattr(gateway, "DEFAULT_CATEGORIES", ["agent", "code", "documents"])
    assert gateway.mask_hidden_refs("see emails/97 and documents/3") == "see emails/•• and documents/3"
    assert compile_calls == 2

    # Reverting to the previous hidden set hits the LRU cache without recompiling.
    monkeypatch.setattr(gateway, "DEFAULT_CATEGORIES", ["agent", "code"])
    assert gateway.mask_hidden_refs("see emails/97 and documents/3") == "see emails/•• and documents/•"
    assert compile_calls == 2


def test_mask_hidden_refs_cow_and_in_place_modes(monkeypatch):
    gateway = load(monkeypatch, "agent,code")

    unchanged = {"a": "plain text", "nested": ["https://x.com/emails/97", "code/2", 42]}
    assert gateway.mask_hidden_refs(unchanged) is unchanged
    assert gateway.mask_hidden_refs(unchanged)["nested"] is unchanged["nested"]

    original = {
        "untouched": {"note": "hello world"},
        "changed": ["clean", "see emails/97"],
    }
    cow_result = gateway.mask_hidden_refs(original)
    assert cow_result is not original
    assert cow_result["changed"] is not original["changed"]
    assert cow_result["untouched"] is original["untouched"]
    assert original["changed"][1] == "see emails/97"
    assert cow_result["changed"][1] == "see emails/••"

    in_place_target = {
        "untouched": {"note": "hello world"},
        "changed": ["clean", "see emails/97"],
    }
    in_place_result = gateway.mask_hidden_refs(in_place_target, in_place=True)
    assert in_place_result is in_place_target
    assert in_place_result["changed"] is in_place_target["changed"]
    assert in_place_target["changed"][1] == "see emails/••"


def test_backend_response_masks_in_place_without_cloning(monkeypatch):
    gateway = load(monkeypatch, "agent,code")
    decoded = {"memory": {"id": "42", "document": "see emails/97", "metadata": {"tags": ["a", "b"]}}}
    response = httpx.Response(200, json=decoded)
    monkeypatch.setattr(response, "json", lambda: decoded)

    result = gateway.Backend._response(response)
    assert result is decoded
    assert result["memory"] is decoded["memory"]
    assert result["memory"]["metadata"] is decoded["memory"]["metadata"]
    assert result["memory"]["metadata"]["tags"] is decoded["memory"]["metadata"]["tags"]
    assert result["memory"]["document"] == "see emails/••"


@pytest.mark.parametrize("payload", [
    {"emails/••": "value"},
    {"nested": {"key": ["ok", ("clean", "emails / #••")]}},
    {"list_of_dicts": [{"inner": "see documents/•"}]},
    ("prefix", {"k": "EMAIL/#•"}),
])
def test_reject_masked_refs_walks_nested_keys_values_lists_and_tuples(monkeypatch, payload):
    gateway = load(monkeypatch, "agent,code")
    monkeypatch.setattr(gateway.json, "dumps", lambda *a, **kw: pytest.fail("json.dumps must not be called"))

    with pytest.raises(HTTPException) as exc:
        gateway.reject_masked_refs(payload)
    assert exc.value.status_code == 422
    assert "hidden by this gateway" in exc.value.detail


def test_reject_masked_refs_skips_json_dumps_and_only_scans_strings_with_bullet(monkeypatch):
    gateway = load(monkeypatch, "agent,code")
    monkeypatch.setattr(gateway.json, "dumps", lambda *a, **kw: pytest.fail("json.dumps must not be called"))

    searched: list[str] = []
    real_pattern = gateway.MASKED_REF_PATTERN

    class SpyPattern:
        def search(self, text: str):
            searched.append(text)
            return real_pattern.search(text)

    monkeypatch.setattr(gateway, "MASKED_REF_PATTERN", SpyPattern())

    clean_payload = {
        "content": "no bullet characters here emails/97",
        "metadata": {
            "title": "plain title",
            "bullets": ["• first item", ("plain tuple item", "• second item")],
            "count": 3,
            "flag": True,
            "empty": None,
        },
    }
    gateway.reject_masked_refs(clean_payload)
    assert searched == ["• first item", "• second item"]

