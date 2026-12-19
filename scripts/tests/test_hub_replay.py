"""Tests for scripts/hub-replay.py (stdlib only; stub server is loopback)."""

import importlib.util
import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "hub-replay.py"
spec = importlib.util.spec_from_file_location("hub_replay", MODULE_PATH)
hub = importlib.util.module_from_spec(spec)
sys.modules["hub_replay"] = hub  # dataclasses look the module up by name
spec.loader.exec_module(hub)

SECRET_QUERY = "SECRET-QUERY-DO-NOT-LOG"
SECRET_TEXT = "SECRET-RESULT-TEXT-DO-NOT-LOG"
SECRET_TOKEN = "secret-token-value"


def line(obj):
    return json.dumps(obj) + "\n"


def load(*rows):
    return hub.load_cases(io.StringIO("".join(line(r) for r in rows)))


# --------------------------------------------------------------------------
# Case loading
# --------------------------------------------------------------------------

def test_load_canonical_and_alias_forms():
    cases = hub.load_cases(io.StringIO(
        line({"case_id": "c1", "query": "q one",
              "expected_ids": [{"category": "agent", "id": 123}]})
        + line({"id": "c2", "q": "q two", "expected": [456]})
        + line({"task_id": "c3", "query": "q three",
                "expected_id": "emails:789"})
        + line({"query": "q abstain", "abstain": True, "notes": "ignored"})
    ))
    assert [c.case_id for c in cases] == ["c1", "c2", "c3", "case-004"]
    assert cases[0].expected[0].label() == "agent:123"
    assert cases[1].expected[0].label() == "456"
    assert cases[2].expected[0].label() == "emails:789"
    assert cases[3].abstain and cases[3].expected == ()


@pytest.mark.parametrize("rows,msg", [
    ([{"case_id": "x", "query": "q", "expected_ids": [1]},
      {"case_id": "x", "query": "q2", "expected_ids": [2]}], "duplicate case id"),
    ([{"case_id": "x", "query": "q", "abstain": True, "expected_ids": [1]}],
     "abstain cases must not list expected ids"),
    ([{"case_id": "x", "query": "q"}], "expected_ids"),
    ([{"case_id": "x", "query": "  ", "expected_ids": [1]}], "query must be a non-empty string"),
    ([{"case_id": "x", "query": "q", "expected_ids": []}], "must not be empty"),
    ([{"case_id": "has space", "query": "q", "expected_ids": [1]}], "opaque"),
    ([{"case_id": "x", "query": "q", "abstain": "yes"}], "abstain must be boolean"),
    ([{"case_id": "x", "query": "q", "expected_ids": [1, 1]}], "duplicate expected ids"),
    ([{"case_id": "x", "query": "q", "expected_ids": [True]}], "expected ids must be"),
])
def test_load_rejects_bad_cases(rows, msg):
    with pytest.raises(hub.ReplayError, match=msg):
        load(*rows)


def test_load_rejects_empty_and_bad_json():
    with pytest.raises(hub.ReplayError, match="no cases"):
        hub.load_cases(io.StringIO("\n\n"))
    with pytest.raises(hub.ReplayError, match="invalid JSON"):
        hub.load_cases(io.StringIO("{not json}\n"))


# --------------------------------------------------------------------------
# URL policy
# --------------------------------------------------------------------------

def test_url_defaults_and_env_override():
    assert hub.resolve_endpoint_url(environ={}) == "http://127.0.0.1:3122/tools/knowledge"
    assert hub.resolve_endpoint_url(environ={"HUB_AGENT_URL": "https://hub.example.com/"}) \
        == "https://hub.example.com/tools/knowledge"
    assert hub.resolve_endpoint_url("http://localhost:9999", environ={}) \
        == "http://localhost:9999/tools/knowledge"
    assert hub.resolve_endpoint_url("http://127.0.0.1:3122/tools/knowledge", environ={}) \
        == "http://127.0.0.1:3122/tools/knowledge"
    assert hub.resolve_endpoint_url("http://[::1]:3122/prefix/", environ={}) \
        == "http://[::1]:3122/prefix/tools/knowledge"


@pytest.mark.parametrize("url", [
    "http://hub.example.com:3122",        # plain http off loopback
    "http://192.168.1.10:3122",           # private is not loopback
    "ftp://127.0.0.1:3122",
    "https://user:pass@hub.example.com",
    "https://hub.example.com/?token=x",
    "https://hub.example.com/#frag",
    "",
    "hub.example.com",
])
def test_url_rejected(url):
    with pytest.raises(hub.ReplayError, match="hub agent URL|plain http"):
        hub.build_endpoint_url(url)


# --------------------------------------------------------------------------
# Scoring with a fake fetch (no network)
# --------------------------------------------------------------------------

def fake_fetch(mapping):
    def fetch(query):
        value = mapping[query]
        if isinstance(value, hub.ReplayError):
            raise value
        results, latency, context = value
        return hub.FetchResult(
            results=tuple(hub.MemoryRef(cat, str(i)) for cat, i in results),
            latency_ms=latency, context_bytes=context)
    return fetch


def test_scoring_hit_miss_abstain_and_aggregates():
    cases = load(
        {"case_id": "hit2", "query": "hitq",
         "expected_ids": [{"category": "agent", "id": 123}]},
        {"case_id": "partial", "query": "partialq", "expected_ids": [10, 20]},
        {"case_id": "miss", "query": "missq", "expected_ids": [999]},
        {"case_id": "absok", "query": "absq1", "abstain": True},
        {"case_id": "absbad", "query": "absq2", "expect_abstain": True},
        {"case_id": "err", "query": "errq", "expected_ids": [1]},
    )
    fetch = fake_fetch({
        # Expected hit at rank 2 (rank 1 is another category with same id).
        "hitq": ([("emails", 123), ("agent", 123), ("agent", 123)], 10.0, 100),
        "partialq": ([("agent", 10)], 20.0, 200),
        "missq": ([("agent", 5), ("agent", 6)], 30.0, 300),
        "absq1": ([], 40.0, 2),
        "absq2": ([("agent", 7)], 50.0, 50),
        "errq": hub.ReplayError("boom", kind="http_503", latency_ms=5.0),
    })
    report = hub.evaluate_cases(cases, fetch)
    per = {row["case_id"]: row for row in report["per_case"]}

    assert per["hit2"]["status"] == "hit"
    assert per["hit2"]["reciprocal_rank"] == 0.5
    assert per["hit2"]["recall"] == 1.0
    assert per["hit2"]["retrieved_count"] == 2  # duplicate deduplicated
    assert per["hit2"]["precision"] == 0.5

    assert per["partial"]["status"] == "hit"
    assert per["partial"]["recall"] == 0.5

    assert per["miss"]["status"] == "miss"
    assert per["miss"]["reciprocal_rank"] == 0.0

    assert per["absok"]["status"] == "abstain_correct"
    assert per["absok"]["recall"] is None
    assert per["absbad"]["status"] == "abstain_false_positive"
    assert per["err"]["status"] == "error"
    assert per["err"]["error_kind"] == "http_503"
    assert per["err"]["context_bytes"] is None

    assert report["cases"] == 6 and report["errors"] == 1
    assert report["evaluated"] == 3 and report["hits"] == 2 and report["misses"] == 1
    assert report["hit_rate"] == pytest.approx(2 / 3, abs=0.001)
    assert report["mean_recall_at_k"] == pytest.approx((1.0 + 0.5 + 0.0) / 3, abs=0.001)
    assert report["mrr"] == pytest.approx((0.5 + 1.0 + 0.0) / 3, abs=0.001)
    assert report["abstain_total"] == 2 and report["abstain_correct"] == 1
    assert report["abstain_accuracy"] == 0.5
    assert report["latency_ms"]["p50"] == 20.0  # nearest-rank of [5,10,20,30,40,50]
    assert report["latency_ms"]["max"] == 50.0
    assert report["context_bytes"]["total"] == 652
    assert report["mean_context_bytes"] == pytest.approx(652 / 5, abs=0.001)

    markdown = hub.render_markdown(report)
    assert "hit2" in markdown and "error:http_503" in markdown
    blob = json.dumps(report) + markdown
    assert SECRET_QUERY not in blob  # queries are never in the report at all


def test_bare_expected_id_matches_any_category_but_ref_requires_its_category():
    cases = load(
        {"case_id": "bare", "query": "b", "expected_ids": [123]},
        {"case_id": "ref", "query": "r",
         "expected_ids": [{"category": "agent", "id": 123}]},
    )
    fetch = fake_fetch({
        "b": ([("emails", 123)], 1.0, 10),
        "r": ([("emails", 123)], 1.0, 10),
    })
    per = {r["case_id"]: r for r in hub.evaluate_cases(cases, fetch)["per_case"]}
    assert per["bare"]["status"] == "hit"
    assert per["ref"]["status"] == "miss"


# --------------------------------------------------------------------------
# Transport against a loopback stub server
# --------------------------------------------------------------------------

class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # keep test output clean
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.server.target_hits += 1
        self._json(200, {"results": [{"category": "agent", "id": 123}]})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        self.server.requests.append({
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "body": json.loads(raw) if raw else None,
        })
        mode = self.server.mode
        if mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif mode == "http500":
            self._json(500, {"detail": SECRET_TEXT})
        elif mode == "incomplete":
            code, obj = self.server.responses.pop(0)
            self._json(code, obj)
        elif mode == "malformed":
            self._json(200, {"results": {"nope": True}})
        elif mode == "noid":
            self._json(200, {"results": [{"category": "agent", "summary": SECRET_TEXT}]})
        else:
            self._json(200, {"results": [
                {"category": "agent", "id": 123, "summary": SECRET_TEXT},
                {"category": "emails", "id": 9, "summary": "other"},
            ]})


@pytest.fixture()
def stub_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    server.requests = []
    server.target_hits = 0
    server.mode = "ok"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def stub_url(server):
    return f"http://127.0.0.1:{server.server_address[1]}"


def test_search_uses_stub_server(stub_server):
    endpoint = hub.resolve_endpoint_url(stub_url(stub_server))
    fetched = hub.search_knowledge(endpoint, SECRET_TOKEN, SECRET_QUERY, limit=3)
    assert [r.label() for r in fetched.results] == ["agent:123", "emails:9"]
    assert fetched.latency_ms > 0
    expected_context = hub.context_bytes_for([
        {"category": "agent", "id": 123, "summary": SECRET_TEXT},
        {"category": "emails", "id": 9, "summary": "other"},
    ])
    assert fetched.context_bytes == expected_context
    assert len(stub_server.requests) == 1
    sent = stub_server.requests[0]
    assert sent["path"] == "/tools/knowledge"
    assert sent["authorization"] == f"Bearer {SECRET_TOKEN}"
    assert sent["body"] == {"action": "search",
                            "args": {"query": SECRET_QUERY, "limit": 3}}
    assert SECRET_QUERY not in json.dumps(fetched.results[0].label())
    assert SECRET_TEXT not in repr(fetched)


def test_search_refuses_redirect(stub_server):
    stub_server.mode = "redirect"
    endpoint = hub.resolve_endpoint_url(stub_url(stub_server))
    with pytest.raises(hub.ReplayError) as excinfo:
        hub.search_knowledge(endpoint, None, SECRET_QUERY)
    assert excinfo.value.kind == "redirect_refused"
    assert stub_server.target_hits == 0


def test_search_http_error_hides_body(stub_server):
    stub_server.mode = "http500"
    endpoint = hub.resolve_endpoint_url(stub_url(stub_server))
    with pytest.raises(hub.ReplayError) as excinfo:
        hub.search_knowledge(endpoint, SECRET_TOKEN, SECRET_QUERY)
    assert excinfo.value.kind == "http_500"
    assert SECRET_TEXT not in str(excinfo.value)
    assert SECRET_TOKEN not in str(excinfo.value)


@pytest.mark.parametrize("mode", ["malformed", "noid"])
def test_search_invalid_response(stub_server, mode):
    stub_server.mode = mode
    endpoint = hub.resolve_endpoint_url(stub_url(stub_server))
    with pytest.raises(hub.ReplayError) as excinfo:
        hub.search_knowledge(endpoint, None, SECRET_QUERY)
    assert excinfo.value.kind == "invalid_response"
    assert SECRET_TEXT not in str(excinfo.value)


# --------------------------------------------------------------------------
# CLI end-to-end (against the stub)
# --------------------------------------------------------------------------

def write_cases(tmp_path, rows):
    path = tmp_path / "cases.jsonl"
    path.write_text("".join(line(r) for r in rows), encoding="utf-8")
    return path


def test_cli_json_all_pass_exit_zero_and_privacy(stub_server, tmp_path, monkeypatch, capsys):
    cases = write_cases(tmp_path, [
        {"case_id": "c1", "query": SECRET_QUERY,
         "expected_ids": [{"category": "agent", "id": 123}]},
    ])
    monkeypatch.setenv("HUB_AGENT_URL", stub_url(stub_server))
    monkeypatch.setenv("HUB_AGENT_TOKEN", SECRET_TOKEN)
    rc = hub.main([str(cases), "--format", "json"])
    captured = capsys.readouterr()
    assert rc == 0
    report = json.loads(captured.out)
    assert report["hits"] == 1 and report["hit_rate"] == 1.0
    assert report["per_case"][0]["retrieved_ids"] == ["agent:123", "emails:9"]
    for secret in (SECRET_QUERY, SECRET_TEXT, SECRET_TOKEN):
        assert secret not in captured.out
        assert secret not in captured.err


def test_cli_markdown_and_miss_exit_codes(stub_server, tmp_path, monkeypatch, capsys):
    cases = write_cases(tmp_path, [
        {"case_id": "c1", "query": SECRET_QUERY, "expected_ids": [999]},
    ])
    monkeypatch.setenv("HUB_AGENT_URL", stub_url(stub_server))
    monkeypatch.delenv("HUB_AGENT_TOKEN", raising=False)
    assert hub.main([str(cases)]) == 1
    out = capsys.readouterr().out
    assert "# Hub replay evaluation" in out
    assert "| c1 | miss |" in out
    assert SECRET_QUERY not in out and SECRET_TEXT not in out

    assert hub.main([str(cases), "--no-fail"]) == 0
    capsys.readouterr()


def test_cli_output_file_and_limit(stub_server, tmp_path, monkeypatch, capsys):
    cases = write_cases(tmp_path, [
        {"case_id": "c1", "query": "q", "expected_ids": [123]},
    ])
    out_path = tmp_path / "report.json"
    monkeypatch.setenv("HUB_AGENT_URL", stub_url(stub_server))
    assert hub.main([str(cases), "--format", "json", "--limit", "5",
                     "--output", str(out_path)]) == 0
    assert capsys.readouterr().out == ""
    report = json.loads(out_path.read_text(encoding="utf-8"))
    assert report["limit"] == 5
    assert stub_server.requests[-1]["body"]["args"]["limit"] == 5


def test_cli_unsafe_url_and_bad_cases_exit_two(tmp_path, monkeypatch, capsys):
    cases = write_cases(tmp_path, [
        {"case_id": "c1", "query": "q", "expected_ids": [1]},
    ])
    monkeypatch.setenv("HUB_AGENT_URL", "http://hub.example.com:3122")
    assert hub.main([str(cases)]) == 2
    err = capsys.readouterr().err
    assert "loopback" in err

    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:3122")
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"case_id": "c1"}\n', encoding="utf-8")
    assert hub.main([str(bad)]) == 2
    assert "line 1" in capsys.readouterr().err

    assert hub.main([str(tmp_path / "missing.jsonl")]) == 2
    capsys.readouterr()


def test_cli_rejects_bad_limit(tmp_path, monkeypatch):
    cases = write_cases(tmp_path, [
        {"case_id": "c1", "query": "q", "expected_ids": [1]},
    ])
    monkeypatch.setenv("HUB_AGENT_URL", "http://127.0.0.1:3122")
    with pytest.raises(SystemExit) as excinfo:
        hub.main([str(cases), "--limit", "0"])
    assert excinfo.value.code == 2


def test_cli_min_score_forwarding_abstention_and_validation(tmp_path, monkeypatch, capsys):
    class ScoredStubHandler(StubHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            body = json.loads(raw) if raw else None
            self.server.requests.append({
                "path": self.path,
                "authorization": self.headers.get("Authorization"),
                "body": body,
            })
            args = (body or {}).get("args") or {}
            cutoff = args.get("min_score")
            if args.get("query") == SECRET_QUERY:
                rows = [{"category": "agent", "id": 123, "summary": SECRET_TEXT, "score": 0.9}]
            else:
                rows = [{"category": "agent", "id": 999, "summary": SECRET_TEXT, "score": 0.2}]
            if cutoff is not None and cutoff > 0.0:
                rows = [r for r in rows if r["score"] >= cutoff]
            self._json(200, {"results": rows})

    server = ThreadingHTTPServer(("127.0.0.1", 0), ScoredStubHandler)
    server.requests = []
    server.target_hits = 0
    server.mode = "ok"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cases = write_cases(tmp_path, [
            {"case_id": "hit1", "query": SECRET_QUERY, "expected_ids": ["agent:123"]},
            {"case_id": "abs1", "query": "unrelated-secret-query", "abstain": True},
        ])
        monkeypatch.setenv("HUB_AGENT_URL", stub_url(server))
        monkeypatch.setenv("HUB_AGENT_TOKEN", SECRET_TOKEN)

        # Without --min-score: min_score is omitted and abstain case is false positive
        rc_no_cutoff = hub.main([str(cases), "--format", "json"])
        out_no_cutoff = capsys.readouterr().out
        assert rc_no_cutoff == 1
        assert "min_score" not in server.requests[-1]["body"]["args"]
        report_no_cutoff = json.loads(out_no_cutoff)
        assert report_no_cutoff["abstain_correct"] == 0
        assert report_no_cutoff["abstain_accuracy"] == 0.0

        # With --min-score 0.5: min_score is forwarded and abstain case succeeds
        rc_cutoff = hub.main([str(cases), "--format", "json", "--min-score", "0.5"])
        captured = capsys.readouterr()
        assert rc_cutoff == 0
        assert server.requests[-1]["body"]["args"]["min_score"] == 0.5
        report_cutoff = json.loads(captured.out)
        assert report_cutoff["hits"] == 1
        assert report_cutoff["abstain_correct"] == 1
        assert report_cutoff["abstain_accuracy"] == 1.0
        per = {row["case_id"]: row for row in report_cutoff["per_case"]}
        assert per["abs1"]["status"] == "abstain_correct"
        for secret in (SECRET_QUERY, SECRET_TEXT, SECRET_TOKEN, "unrelated-secret-query"):
            assert secret not in captured.out
            assert secret not in captured.err

        # Invalid --min-score values exit with code 2
        for bad in ("-0.1", "1.1", "nan", "inf", "abc"):
            with pytest.raises(SystemExit) as excinfo:
                hub.main([str(cases), "--min-score", bad])
            assert excinfo.value.code == 2
            capsys.readouterr()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)



@pytest.mark.parametrize(("markers", "kind"), [
    ({"partial": True}, "partial_search"),
    ({"partial": "false"}, "partial_search"),
    ({"failed_categories": [SECRET_TEXT]}, "partial_search"),
    ({"timed_out_categories": [SECRET_TEXT]}, "partial_search"),
    ({"searched_categories": []}, "partial_search"),
    ({"complete": False}, "partial_search"),
    ({"status": "failed"}, "failed_search"),
    ({"error": SECRET_TEXT}, "failed_search"),
    ({"success": False}, "failed_search"),
    ({"ok": False}, "failed_search"),
])
def test_incomplete_response_has_no_scorable_references(markers, kind):
    for results in ([], [{"category": "agent", "id": 123}]):
        with pytest.raises(hub.ReplayError) as error:
            hub.parse_results({"results": results, **markers})
        assert error.value.kind == kind
        assert SECRET_TEXT not in str(error.value)


def test_incomplete_cli_responses_do_not_score_or_disclose_results(stub_server, tmp_path, capsys):
    cases = write_cases(tmp_path, [
        {"case_id": "empty", "query": SECRET_QUERY, "abstain": True},
        {"case_id": "hit", "query": SECRET_QUERY, "expected_ids": [123]},
        {"case_id": "failed", "query": SECRET_QUERY, "abstain": True},
        {"case_id": "range", "query": SECRET_QUERY, "expected_ids": [123]},
        {"case_id": "complete", "query": SECRET_QUERY, "expected_ids": [9]},
        {"case_id": "clean", "query": SECRET_QUERY, "abstain": True},
    ])
    stub_server.mode = "incomplete"
    replies = [
        (200, {"results": [], "partial": True}),
        (200, {"results": [{"id": 123}, {"id": SECRET_TEXT}], "failed_categories": [SECRET_TEXT]}),
        (200, {"results": [], "error": SECRET_TEXT}),
        (206, {"results": [{"id": 123}]}),
        (200, {"results": [{"id": 9}], "partial": False, "failed_categories": []}),
        (200, {"results": [], "timed_out_categories": [], "searched_categories": ["agent"]}),
    ]
    args = [str(cases), "--url", stub_url(stub_server)]
    stub_server.responses = list(replies)
    assert hub.main(args + ["--format", "json"]) == 1
    output = capsys.readouterr()
    assert not output.err
    assert SECRET_TEXT not in output.out and SECRET_QUERY not in output.out
    report = json.loads(output.out)
    assert report["unknowns"] == 4 and report["errors"] == 0
    assert report["hits"] == report["evaluated"] == report["abstain_total"] == 1
    assert report["abstain_correct"] == 1 and report["misses"] == 0
    assert report["context_bytes"]["runs"] == 2 and report["latency_ms"]["runs"] == 6
    for row in report["per_case"][:4]:
        assert row["status"] == "unknown"
        assert row["retrieved_ids"] == []
        assert row["matched_count"] is row["retrieved_count"] is row["recall"] is None
        assert row["precision"] is row["reciprocal_rank"] is row["context_bytes"] is None
    subset = hub.build_report(report["per_case"][:4])
    assert subset["hit_rate"] is subset["mrr"] is subset["abstain_accuracy"] is None
    stub_server.responses = list(replies)
    assert hub.main(args + ["--no-fail"]) == 0
    markdown = capsys.readouterr().out
    assert "4 unknown" in markdown and "unknown:failed_search" in markdown
    assert "unknown:partial_search" in markdown
    assert SECRET_TEXT not in markdown and SECRET_QUERY not in markdown
