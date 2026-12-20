import asyncio
import http.server
import json
import os
import socketserver
import threading
import unittest
from unittest import mock

os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test")
os.environ.setdefault("RERANKER_ENABLED", "false")

import aiohttp
import requests
from requests.adapters import HTTPAdapter

import main
import migrate_vectors as mv


class _FakeRequestsResponse:
    def __init__(self, status_code=200, json_data=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text

    def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


class _FakeAsyncResponse:
    def __init__(self, status=200, json_data=None, text_data=""):
        self.status = status
        self._json_data = json_data if json_data is not None else {}
        self._text_data = text_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._json_data

    async def text(self):
        return self._text_data


class _FakeAsyncSession:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def post(self, url, json=None, timeout=None):
        self.calls.append((url, json, timeout))
        return self._handler(url, json, timeout)


class _CountingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls):
        super().__init__(server_address, handler_cls)
        self.lock = threading.Lock()
        self.tcp_connections = 0
        self.requests_seen = []

    def get_request(self):
        sock, addr = super().get_request()
        with self.lock:
            self.tcp_connections += 1
        return sock, addr


class MainEmbeddingPoolingBatchingTests(unittest.TestCase):
    def setUp(self):
        main._close_embed_session()
        main._clear_ollama_embed_capability_cache()

    def tearDown(self):
        main._close_embed_session()
        main._clear_ollama_embed_capability_cache()

    def test_shared_session_uses_configured_http_adapter_and_closes_on_shutdown(self):
        s1 = main._get_embed_session()
        s2 = main._get_embed_session()
        self.assertIs(s1, s2)
        self.assertIsInstance(s1, requests.Session)

        for scheme in ("http://", "https://"):
            adapter = s1.get_adapter(f"{scheme}example.com")
            self.assertIsInstance(adapter, HTTPAdapter)
            self.assertEqual(adapter._pool_connections, main.EMBED_HTTP_POOL_CONNECTIONS)
            self.assertEqual(adapter._pool_maxsize, main.EMBED_HTTP_POOL_MAXSIZE)

        with mock.patch.object(s1, "close", wraps=s1.close) as close_spy:
            with mock.patch.object(main, "db_pool", None):
                asyncio.run(main.shutdown_db_pool())
            close_spy.assert_called_once()

        self.assertIsNone(main._embed_session)
        s3 = main._get_embed_session()
        self.assertIsNot(s3, s1)

    def test_pooled_session_reuses_tcp_connection_and_does_not_replay_cookies(self):
        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                with self.server.lock:
                    self.server.requests_seen.append(
                        (self.path, payload, self.headers.get("Cookie"))
                    )
                inputs = payload.get("input", [])
                body = json.dumps({"embeddings": [[1.0, 0.0] for _ in inputs]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "session=secret-cookie; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = _CountingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host = f"http://127.0.0.1:{server.server_address[1]}"
            with (
                mock.patch.object(main, "OLLAMA_HOST", host),
                mock.patch.object(main, "VERCEL_API_KEY", ""),
                mock.patch.object(main, "split_embedding_text", return_value=["chunk-1", "chunk-2", "chunk-3"]),
                mock.patch.object(requests, "post", side_effect=AssertionError("module-level requests.post must not be called")),
            ):
                vec1 = main.get_embedding("first query")
                vec2 = main.get_embedding("second query")

            self.assertEqual(vec1, [1.0, 0.0])
            self.assertEqual(vec2, [1.0, 0.0])
            # Regression check: 1 warm TCP connection reused across both multi-chunk calls, 1 HTTP request per call
            self.assertEqual(server.tcp_connections, 1)
            self.assertEqual(len(server.requests_seen), 2)
            self.assertEqual(server.requests_seen[0][0], "/api/embed")
            self.assertEqual(server.requests_seen[0][1]["input"], ["chunk-1", "chunk-2", "chunk-3"])
            self.assertIsNone(server.requests_seen[0][2])
            self.assertIsNone(server.requests_seen[1][2])
            self.assertEqual(len(main._get_embed_session().cookies), 0)
        finally:
            server.shutdown()
            server.server_close()

    def test_vercel_gateway_batches_all_chunks_and_sorts_by_index(self):
        chunks = ["alpha", "beta", "gamma"]
        fake_session = mock.MagicMock(spec=requests.Session)
        # Return vectors out of order by index to verify sorting
        fake_session.post.return_value = _FakeRequestsResponse(
            status_code=200,
            json_data={
                "data": [
                    {"index": 2, "embedding": [0.0, 0.0, 1.0]},
                    {"index": 0, "embedding": [1.0, 0.0, 0.0]},
                    {"index": 1, "embedding": [0.0, 1.0, 0.0]},
                ]
            },
        )

        with (
            mock.patch.object(main, "_get_embed_session", return_value=fake_session),
            mock.patch.object(main, "VERCEL_API_KEY", "test-vercel-key"),
            mock.patch.object(main, "split_embedding_text", return_value=chunks),
            mock.patch.object(requests, "post", side_effect=AssertionError("unpooled requests.post must not be called")),
        ):
            vectors = main.request_embedding_chunks(chunks)
            averaged = main.get_embedding("multi-chunk text")

        self.assertEqual(vectors, [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
        self.assertEqual(averaged, main.average_embeddings(vectors))
        # One HTTP call per invocation (not 3 per invocation)
        self.assertEqual(fake_session.post.call_count, 2)
        call_url = fake_session.post.call_args_list[0].args[0]
        call_json = fake_session.post.call_args_list[0].kwargs["json"]
        self.assertEqual(call_url, "https://ai-gateway.vercel.sh/v1/embeddings")
        self.assertEqual(call_json["input"], chunks)

    def test_ollama_batch_respects_embed_batch_size(self):
        chunks = [f"chunk-{i}" for i in range(5)]
        fake_session = mock.MagicMock(spec=requests.Session)

        def fake_post(url, json=None, timeout=None, headers=None):
            self.assertTrue(url.endswith("/api/embed"))
            return _FakeRequestsResponse(
                status_code=200,
                json_data={"embeddings": [[1.0, 0.0] for _ in json["input"]]},
            )

        fake_session.post.side_effect = fake_post

        with (
            mock.patch.object(main, "_get_embed_session", return_value=fake_session),
            mock.patch.object(main, "VERCEL_API_KEY", ""),
            mock.patch.object(main, "EMBED_BATCH_SIZE", 2),
            mock.patch.object(main, "split_embedding_text", return_value=chunks),
        ):
            vec = main.get_embedding("five-chunk input")

        self.assertEqual(vec, [1.0, 0.0])
        sent_batches = [call.kwargs["json"]["input"] for call in fake_session.post.call_args_list]
        self.assertEqual(sent_batches, [["chunk-0", "chunk-1"], ["chunk-2", "chunk-3"], ["chunk-4"]])

    def test_ollama_404_and_405_fallback_to_legacy_embeddings_and_caches_host(self):
        for status_code in (404, 405):
            with self.subTest(status_code=status_code):
                main._clear_ollama_embed_capability_cache()
                chunks = ["chunk-a", "chunk-b"]
                fake_session = mock.MagicMock(spec=requests.Session)

                def fake_post(url, json=None, timeout=None, headers=None, code=status_code):
                    if url.endswith("/api/embed"):
                        return _FakeRequestsResponse(status_code=code, text="not supported")
                    if url.endswith("/api/embeddings"):
                        vec = [1.0, 0.0] if json["prompt"] == "chunk-a" else [0.0, 1.0]
                        return _FakeRequestsResponse(status_code=200, json_data={"embedding": vec})
                    raise AssertionError(f"Unexpected URL {url}")

                fake_session.post.side_effect = fake_post

                with (
                    mock.patch.object(main, "_get_embed_session", return_value=fake_session),
                    mock.patch.object(main, "VERCEL_API_KEY", ""),
                    mock.patch.object(main, "OLLAMA_HOST", f"http://legacy-{status_code}:11434"),
                    mock.patch.object(main, "split_embedding_text", return_value=chunks),
                ):
                    vec1 = main.get_embedding("doc 1")
                    vec2 = main.get_embedding("doc 2")

                expected = main.average_embeddings([[1.0, 0.0], [0.0, 1.0]])
                self.assertEqual(vec1, expected)
                self.assertEqual(vec2, expected)

                called_paths = [call.args[0].split(":11434", 1)[1] for call in fake_session.post.call_args_list]
                # First doc probes /api/embed once then falls back; second doc goes straight to /api/embeddings
                self.assertEqual(
                    called_paths,
                    ["/api/embed", "/api/embeddings", "/api/embeddings", "/api/embeddings", "/api/embeddings"],
                )

    def test_ollama_context_length_error_bisects_and_preserves_average_embeddings(self):
        chunks = ["A" * 40, "B" * 40, "C" * 40]
        sub_chunks = ["B" * 20, "b" * 20]
        vector_map = {
            chunks[0]: [1.0, 0.0],
            sub_chunks[0]: [0.0, 1.0],
            sub_chunks[1]: [0.2, 0.8],
            chunks[2]: [0.6, 0.8],
        }

        def fake_split(text, chunk_size=main.EMBED_CHUNK_SIZE, overlap=main.EMBED_CHUNK_OVERLAP):
            if text == "long-query":
                return list(chunks)
            if text == chunks[1]:
                return list(sub_chunks)
            return [text]

        fake_session = mock.MagicMock(spec=requests.Session)

        def fake_post(url, json=None, timeout=None, headers=None):
            inputs = json["input"]
            if chunks[1] in inputs:
                return _FakeRequestsResponse(status_code=400, text="input exceeds context length")
            return _FakeRequestsResponse(status_code=200, json_data={"embeddings": [vector_map[c] for c in inputs]})

        fake_session.post.side_effect = fake_post

        with (
            mock.patch.object(main, "_get_embed_session", return_value=fake_session),
            mock.patch.object(main, "VERCEL_API_KEY", ""),
            mock.patch.object(main, "EMBED_RETRY_MIN_CHUNK", 10),
            mock.patch.object(main, "split_embedding_text", side_effect=fake_split),
        ):
            actual = main.get_embedding("long-query")

        expected_b = main.average_embeddings([vector_map[sub_chunks[0]], vector_map[sub_chunks[1]]])
        expected = main.average_embeddings([vector_map[chunks[0]], expected_b, vector_map[chunks[2]]])
        self.assertEqual(actual, expected)


class MigrateVectorsBatchingPoolingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        mv._clear_ollama_embed_capability_cache()

    def tearDown(self):
        mv._clear_ollama_embed_capability_cache()

    async def test_multi_chunk_document_uses_single_api_embed_request(self):
        chunks = ["chunk-0", "chunk-1", "chunk-2", "chunk-3"]
        vectors = [[1.0, 0.0], [0.0, 1.0], [0.6, 0.8], [0.8, 0.6]]

        def handler(url, payload, timeout):
            self.assertTrue(url.endswith("/api/embed"))
            self.assertEqual(payload["input"], chunks)
            return _FakeAsyncResponse(status=200, json_data={"embeddings": vectors})

        session = _FakeAsyncSession(handler)
        with mock.patch.object(mv, "split_embedding_text", return_value=chunks):
            result = await mv.get_embedding(session, "multi-chunk document")

        # Regression assertion: must be exactly 1 HTTP request, not 4
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(result, mv.average_embeddings(vectors))

    async def test_embed_batch_size_bounds_worker_requests(self):
        chunks = [f"c{i}" for i in range(5)]

        def handler(url, payload, timeout):
            self.assertTrue(url.endswith("/api/embed"))
            return _FakeAsyncResponse(
                status=200,
                json_data={"embeddings": [[1.0, 0.0] for _ in payload["input"]]},
            )

        session = _FakeAsyncSession(handler)
        with (
            mock.patch.object(mv, "EMBED_BATCH_SIZE", 2),
            mock.patch.object(mv, "split_embedding_text", return_value=chunks),
        ):
            result = await mv.get_embedding(session, "five-chunk document")

        self.assertEqual(result, [1.0, 0.0])
        self.assertEqual([p["input"] for _, p, _ in session.calls], [["c0", "c1"], ["c2", "c3"], ["c4"]])

    async def test_404_and_405_fallback_to_api_embeddings_and_cache_per_host(self):
        for status_code in (404, 405):
            with self.subTest(status_code=status_code):
                mv._clear_ollama_embed_capability_cache()
                chunks = ["part-1", "part-2"]

                def handler(url, payload, timeout, code=status_code):
                    if url.endswith("/api/embed"):
                        return _FakeAsyncResponse(status=code, text_data="404 page not found" if code == 404 else "method not allowed")
                    if url.endswith("/api/embeddings"):
                        vec = [1.0, 0.0] if payload["prompt"] == "part-1" else [0.0, 1.0]
                        return _FakeAsyncResponse(status=200, json_data={"embedding": vec})
                    raise AssertionError(f"Unexpected URL {url}")

                session = _FakeAsyncSession(handler)
                with (
                    mock.patch.object(mv, "OLLAMA_HOST", f"http://old-ollama-{status_code}:11434"),
                    mock.patch.object(mv, "split_embedding_text", return_value=chunks),
                ):
                    r1 = await mv.get_embedding(session, "doc 1")
                    r2 = await mv.get_embedding(session, "doc 2")

                expected = mv.average_embeddings([[1.0, 0.0], [0.0, 1.0]])
                self.assertEqual(r1, expected)
                self.assertEqual(r2, expected)

                paths = [url.split(":11434", 1)[1] for url, _, _ in session.calls]
                self.assertEqual(
                    paths,
                    ["/api/embed", "/api/embeddings", "/api/embeddings", "/api/embeddings", "/api/embeddings"],
                )

    async def test_model_not_found_404_does_not_blacklist_api_embed_host(self):
        host = "http://ollama-missing-model:11434"
        session = _FakeAsyncSession(
            lambda url, payload, timeout: _FakeAsyncResponse(
                status=404, text_data='{"error":"model \'qwen3-embedding:4b\' not found"}'
            )
        )
        with mock.patch.object(mv, "OLLAMA_HOST", host):
            with self.assertRaises(mv.TransientEmbeddingError) as ctx:
                await mv.get_embedding(session, "hello")

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(len(session.calls), 1)
        self.assertTrue(session.calls[0][0].endswith("/api/embed"))
        self.assertNotIn(host, mv._ollama_embed_unsupported_hosts)

    async def test_partial_or_failed_batch_raises_without_partial_averaging(self):
        chunks = ["c1", "c2", "c3"]
        for bad_response in (
            _FakeAsyncResponse(status=200, json_data={"embeddings": [[1.0, 0.0], [0.0, 1.0]]}),
            _FakeAsyncResponse(status=200, json_data={"embeddings": [[1.0, 0.0], [], [0.0, 1.0]]}),
            _FakeAsyncResponse(status=503, text_data="service unavailable"),
        ):
            with self.subTest(bad_response=bad_response.status):
                session = _FakeAsyncSession(lambda url, payload, timeout, resp=bad_response: resp)
                with mock.patch.object(mv, "split_embedding_text", return_value=chunks):
                    with self.assertRaises(mv.TransientEmbeddingError):
                        await mv.get_embedding(session, "doc")

    async def test_context_length_bisection_preserves_exact_average_embeddings(self):
        chunks = ["A" * 40, "B" * 40, "C" * 40, "D" * 40]
        sub_chunks = ["C" * 20, "c" * 20]
        vec_map = {
            chunks[0]: [1.0, 0.0],
            chunks[1]: [0.8, 0.6],
            sub_chunks[0]: [0.0, 1.0],
            sub_chunks[1]: [0.6, 0.8],
            chunks[3]: [0.3, 0.4],
        }

        def fake_split(text, chunk_size=mv.EMBED_CHUNK_SIZE, overlap=mv.EMBED_CHUNK_OVERLAP):
            if text == "doc":
                return list(chunks)
            if text == chunks[2]:
                return list(sub_chunks)
            return [text]

        def handler(url, payload, timeout):
            inputs = payload["input"]
            if chunks[2] in inputs:
                return _FakeAsyncResponse(status=400, text_data="context length exceeded")
            return _FakeAsyncResponse(status=200, json_data={"embeddings": [vec_map[item] for item in inputs]})

        session = _FakeAsyncSession(handler)
        with (
            mock.patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 10),
            mock.patch.object(mv, "split_embedding_text", side_effect=fake_split),
        ):
            actual = await mv.get_embedding(session, "doc")

        expected_c = mv.average_embeddings([vec_map[sub_chunks[0]], vec_map[sub_chunks[1]]])
        expected = mv.average_embeddings([vec_map[chunks[0]], vec_map[chunks[1]], expected_c, vec_map[chunks[3]]])
        self.assertEqual(actual, expected)

    async def test_create_http_session_configures_keepalive_connector_and_dummy_cookie_jar(self):
        async with mv._create_http_session() as session:
            self.assertIsInstance(session, aiohttp.ClientSession)
            self.assertIsInstance(session.connector, aiohttp.TCPConnector)
            self.assertGreaterEqual(session.connector.limit, 16)
            self.assertGreaterEqual(session.connector.limit_per_host, 8)
            self.assertIsInstance(session.cookie_jar, aiohttp.DummyCookieJar)

    def test_pack_rows_for_embedding_respects_batch_bound_and_never_splits_normal_rows(self):
        rows = [
            {"id": 1, "document": "a"},
            {"id": 2, "document": "b"},
            {"id": 3, "document": "c"},
            {"id": 4, "document": "oversized"},
            {"id": 5, "document": "d"},
        ]
        chunk_map = {
            "a": ["a0", "a1"],
            "b": ["b0", "b1", "b2"],
            "c": ["c0"],
            "oversized": ["o0", "o1", "o2", "o3", "o4"],
            "d": ["d0", "d1"],
        }
        with mock.patch.object(mv, "split_embedding_text", side_effect=lambda t, *a, **kw: list(chunk_map[t])):
            groups = mv._pack_rows_for_embedding(rows, embed_batch_size=4)

        self.assertEqual([g["chunks"] for g in groups], [
            ["a0", "a1"],
            ["b0", "b1", "b2", "c0"],
            ["o0", "o1", "o2", "o3", "o4"],
            ["d0", "d1"],
        ])
        self.assertEqual(
            [[(r["id"], s, e) for r, s, e in g["row_slices"]] for g in groups],
            [
                [(1, 0, 2)],
                [(2, 0, 3), (3, 3, 4)],
                [(4, 0, 5)],
                [(5, 0, 2)],
            ],
        )

    async def test_embed_row_slices_bisects_permanent_error_without_stranding_siblings(self):
        rows = [{"id": i, "document": f"doc-{i}"} for i in range(1, 5)]
        all_chunks = ["c1", "bad-c2", "c3", "c4"]
        row_slices = [(rows[i], i, i + 1) for i in range(4)]

        def handler(url, payload, timeout):
            inputs = payload["input"]
            if "bad-c2" in inputs:
                return _FakeAsyncResponse(status=400, text_data="context length exceeded")
            return _FakeAsyncResponse(
                status=200,
                json_data={"embeddings": [[1.0, 0.0] for _ in inputs]},
            )

        session = _FakeAsyncSession(handler)
        breaker = mv._BatchCircuitBreaker(3)
        with mock.patch.object(mv, "EMBED_RETRY_MIN_CHUNK", 256):
            outcomes = await mv._embed_row_slices(session, row_slices, all_chunks, 64, breaker)

        self.assertEqual([(r["id"], emb, type(err) if err else None) for r, emb, err in outcomes], [
            (1, [1.0, 0.0], None),
            (2, None, mv.PermanentEmbeddingError),
            (3, [1.0, 0.0], None),
            (4, [1.0, 0.0], None),
        ])
        self.assertFalse(breaker.tripped)
        self.assertEqual(breaker.consecutive_failures, 0)

    def test_pack_rows_for_embedding_isolates_retried_rows_into_single_row_groups(self):
        rows = [
            {"id": 1, "document": "f1", "embedding_attempts": 1},
            {"id": 2, "document": "r1", "embedding_attempts": 2},
            {"id": 3, "document": "f2", "embedding_attempts": 0},
            {"id": 4, "document": "r2", "embedding_attempts": 5},
            {"id": 5, "document": "f3"},
            {"id": 6, "document": "", "embedding_attempts": 2},
            {"id": 7, "document": "r_big", "embedding_attempts": 3},
        ]
        chunk_map = {
            "f1": ["f1-0"],
            "r1": ["r1-0"],
            "f2": ["f2-0", "f2-1"],
            "r2": ["r2-0", "r2-1"],
            "f3": ["f3-0"],
            "": [],
            "r_big": ["b0", "b1", "b2", "b3", "b4"],
        }
        with mock.patch.object(mv, "split_embedding_text", side_effect=lambda t, *a, **kw: list(chunk_map[t])):
            groups = mv._pack_rows_for_embedding(rows, embed_batch_size=4)

        # Fresh rows (ids 1, 3, 5) pack together into a single 4-chunk group.
        # Every retried row (ids 2, 4, 6, 7) is isolated in its own standalone single-row group.
        self.assertEqual(
            [[(r["id"], s, e) for r, s, e in g["row_slices"]] for g in groups],
            [
                [(1, 0, 1), (3, 1, 3), (5, 3, 4)],
                [(2, 0, 1)],
                [(4, 0, 2)],
                [(6, 0, 0)],
                [(7, 0, 5)],
            ],
        )
        self.assertEqual(groups[0]["chunks"], ["f1-0", "f2-0", "f2-1", "f3-0"])
        self.assertEqual(groups[1]["chunks"], ["r1-0"])
        self.assertEqual(groups[2]["chunks"], ["r2-0", "r2-1"])
        self.assertEqual(groups[3]["chunks"], [])
        self.assertEqual(groups[4]["chunks"], ["b0", "b1", "b2", "b3", "b4"])

    async def test_embed_row_slices_salvages_valid_vectors_from_partial_http_200_batch(self):
        rows = [{"id": i, "document": f"doc-{i}"} for i in range(1, 11)]
        all_chunks = [f"c{i}" for i in range(1, 11)]
        row_slices = [(rows[i], i, i + 1) for i in range(10)]

        def handler(url, payload, timeout):
            vectors = [[] if chunk == "c5" else [1.0, 0.0] for chunk in payload["input"]]
            return _FakeAsyncResponse(status=200, json_data={"embeddings": vectors})

        session = _FakeAsyncSession(handler)
        breaker = mv._BatchCircuitBreaker(3)
        breaker.consecutive_failures = 2
        outcomes = await mv._embed_row_slices(session, row_slices, all_chunks, 64, breaker)

        self.assertEqual(len(session.calls), 1)
        self.assertEqual(
            [(r["id"], emb, type(err) if err else None) for r, emb, err in outcomes],
            [
                (i, None, mv.TransientEmbeddingError) if i == 5 else (i, [1.0, 0.0], None)
                for i in range(1, 11)
            ],
        )
        self.assertFalse(breaker.tripped)
        self.assertEqual(breaker.consecutive_failures, 0)

    async def test_embed_row_slices_fails_multi_chunk_row_with_empty_chunk_without_partial_averaging(self):
        rows = [
            {"id": 1, "document": "healthy"},
            {"id": 2, "document": "partial"},
            {"id": 3, "document": "healthy2"},
        ]
        all_chunks = ["c1", "c2a", "c2b", "c3"]
        row_slices = [(rows[0], 0, 1), (rows[1], 1, 3), (rows[2], 3, 4)]

        session = _FakeAsyncSession(
            lambda url, payload, timeout: _FakeAsyncResponse(
                status=200,
                json_data={"embeddings": [[1.0, 0.0], [0.5, 0.5], [], [0.0, 1.0]]},
            )
        )
        outcomes = await mv._embed_row_slices(session, row_slices, all_chunks, 64)

        self.assertEqual(
            [(r["id"], emb, type(err) if err else None) for r, emb, err in outcomes],
            [
                (1, [1.0, 0.0], None),
                (2, None, mv.TransientEmbeddingError),
                (3, [0.0, 1.0], None),
            ],
        )

    async def test_embed_row_slices_rejects_whole_batch_on_missing_or_mismatched_embeddings(self):
        rows = [{"id": 1, "document": "a"}, {"id": 2, "document": "b"}]
        all_chunks = ["c1", "c2"]
        row_slices = [(rows[0], 0, 1), (rows[1], 1, 2)]

        for bad_payload in (
            {},
            {"embeddings": None},
            {"embeddings": [[1.0, 0.0]]},
            {"embeddings": [[1.0, 0.0], [0.0, 1.0], [0.5, 0.5]]},
        ):
            with self.subTest(bad_payload=bad_payload):
                session = _FakeAsyncSession(
                    lambda url, payload, timeout, data=bad_payload: _FakeAsyncResponse(
                        status=200, json_data=data
                    )
                )
                outcomes = await mv._embed_row_slices(session, row_slices, all_chunks, 64)
                self.assertEqual(
                    [(r["id"], emb, type(err) if err else None) for r, emb, err in outcomes],
                    [
                        (1, None, mv.TransientEmbeddingError),
                        (2, None, mv.TransientEmbeddingError),
                    ],
                )

    def test_compute_failed_cooldown_delay_applies_bounded_jitter(self):
        with (
            mock.patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0),
            mock.patch.object(mv, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.2),
        ):
            with mock.patch.object(mv.random, "uniform", return_value=-1.0):
                self.assertEqual(mv._compute_failed_cooldown_delay(), 1440.0)
            with mock.patch.object(mv.random, "uniform", return_value=1.0):
                self.assertEqual(mv._compute_failed_cooldown_delay(), 2160.0)
            for _ in range(50):
                delay = mv._compute_failed_cooldown_delay()
                self.assertGreaterEqual(delay, 1440.0)
                self.assertLessEqual(delay, 2160.0)

        with (
            mock.patch.object(mv, "EMBEDDING_FAILED_COOLDOWN_SECONDS", 1800.0),
            mock.patch.object(mv, "EMBEDDING_BACKOFF_JITTER_RATIO", 0.0),
        ):
            self.assertEqual(mv._compute_failed_cooldown_delay(), 1800.0)


if __name__ == "__main__":
    unittest.main()
