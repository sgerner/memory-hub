import asyncio
from pathlib import Path
import sys
import unittest

import aiohttp
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

WORKER_DIR = str(Path(__file__).resolve().parent)
if WORKER_DIR not in sys.path:
    sys.path.insert(0, WORKER_DIR)

import enrich_memory


class _FakeResponse:
    def __init__(self, status=200, payload=None, raise_exc=None):
        self.status = status
        self._payload = payload
        self._raise_exc = raise_exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        if self._raise_exc is not None:
            raise self._raise_exc

    async def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, response=None, post_exc=None):
        self._response = response
        self._post_exc = post_exc
        self.last_url = None
        self.last_headers = None
        self.last_json = None
        self.last_timeout = None

    def post(self, url, *, headers=None, json=None, timeout=None):
        self.last_url = url
        self.last_headers = headers or {}
        self.last_json = json
        self.last_timeout = timeout
        if self._post_exc is not None:
            raise self._post_exc
        return self._response


class CallGeminiTests(unittest.IsolatedAsyncioTestCase):
    async def test_call_gemini_sends_api_key_in_header_and_sanitizes_http_error_logs(self):
        canary_key = "CANARY_GEMINI_KEY_MARKER"
        request_url = URL(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent?key={canary_key}"
        )
        request_info = aiohttp.RequestInfo(
            url=request_url,
            method="POST",
            headers=CIMultiDictProxy(CIMultiDict()),
            real_url=request_url,
        )
        http_500 = aiohttp.ClientResponseError(
            request_info=request_info,
            history=(),
            status=500,
            message="Internal Server Error",
        )
        session = _FakeSession(response=_FakeResponse(status=500, raise_exc=http_500))

        with self.assertLogs(enrich_memory.logger, level="ERROR") as log_ctx:
            result = await enrich_memory.call_gemini(
                session=session,
                api_key=canary_key,
                model="gemini-3.1-flash-lite",
                category="documents",
                text="Sample memory text for verification.",
                text_limit=1000,
            )

        captured_logs = "\n".join(log_ctx.output)
        self.assertIsNone(result)
        self.assertEqual(
            session.last_url,
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.1-flash-lite:generateContent",
        )
        self.assertNotIn(canary_key, session.last_url)
        self.assertEqual(session.last_headers.get("x-goog-api-key"), canary_key)
        self.assertNotIn(canary_key, captured_logs)
        self.assertIn("500", captured_logs)
        self.assertIn("Internal Server Error", captured_logs)

    async def test_call_gemini_returns_text_on_success(self):
        canary_key = "CANARY_GEMINI_KEY_MARKER"
        payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": '{"summary": "ok"}'}],
                    }
                }
            ]
        }
        session = _FakeSession(response=_FakeResponse(status=200, payload=payload))

        result = await enrich_memory.call_gemini(
            session=session,
            api_key=canary_key,
            model="gemini-3.1-flash-lite",
            category="documents",
            text="Sample memory text for verification.",
            text_limit=1000,
        )

        self.assertEqual(result, '{"summary": "ok"}')
        self.assertNotIn(canary_key, session.last_url)
        self.assertEqual(session.last_headers.get("x-goog-api-key"), canary_key)

    async def test_call_gemini_preserves_rate_limit_handling(self):
        session = _FakeSession(response=_FakeResponse(status=429))

        result = await enrich_memory.call_gemini(
            session=session,
            api_key="CANARY_GEMINI_KEY_MARKER",
            model="gemini-3.1-flash-lite",
            category="documents",
            text="Sample memory text for verification.",
            text_limit=1000,
        )

        self.assertEqual(result, "RATE_LIMIT")

    async def test_call_gemini_handles_timeout_without_leaking_key(self):
        canary_key = "CANARY_GEMINI_KEY_MARKER"
        session = _FakeSession(post_exc=asyncio.TimeoutError())

        with self.assertLogs(enrich_memory.logger, level="ERROR") as log_ctx:
            result = await enrich_memory.call_gemini(
                session=session,
                api_key=canary_key,
                model="gemini-3.1-flash-lite",
                category="documents",
                text="Sample memory text for verification.",
                text_limit=1000,
            )

        captured_logs = "\n".join(log_ctx.output)
        self.assertIsNone(result)
        self.assertNotIn(canary_key, session.last_url)
        self.assertEqual(session.last_headers.get("x-goog-api-key"), canary_key)
        self.assertNotIn(canary_key, captured_logs)
        self.assertIn("TimeoutError", captured_logs)


if __name__ == "__main__":
    unittest.main()
