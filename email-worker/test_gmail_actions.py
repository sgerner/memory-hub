"""Mocked tests for gmail_actions.Gmail (no live services, no secrets)."""
import base64
import concurrent.futures
import hashlib
import json
import threading
import time
import types
import unittest
import urllib.parse
from unittest.mock import patch

import gmail_actions as ga

PROFILE_EMAIL = "you@gmail.com"
ACCOUNT = {
    "name": "acct",
    "user": PROFILE_EMAIL,
    "provider": "gmail",
    "client_id": "test-client-id",
    "client_secret": "test-client-secret",
    "refresh_token": "test-refresh-token",
}
ACCESS_TOKEN = "test-access-token"


def b64e(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return json.loads(json.dumps(self._payload))


class FakeGmailSession:
    """Stateful in-memory fake of the Gmail REST + OAuth token endpoints."""

    def __init__(self, profile_email=PROFILE_EMAIL):
        self.profile_email = profile_email
        self.calls = []
        self.messages = {}
        self.drafts = {}
        self.sent = []
        self.token_status = 200
        self.on_send = None
        self.labels = [
            {"id": "INBOX", "name": "INBOX"},
            {"id": "SENT", "name": "Sent"},
            {"id": "DRAFT", "name": "Drafts"},
            {"id": "STARRED", "name": "Starred"},
            {"id": "TRASH", "name": "Trash"},
            {"id": "SPAM", "name": "Spam"},
            {"id": "Label_42", "name": "Work"},
        ]
        self._seq = 0
        self._draft_seq = 0
        self._sent_seq = 0

    # -- seeding / inspection helpers -------------------------------------

    def add_message(self, gmail_id, headers, label_ids, thread_id=None,
                    internal_date="1767225600000"):
        self._seq += 1
        self.messages[gmail_id] = {
            "id": gmail_id,
            "threadId": thread_id or f"thread-{gmail_id}",
            "labelIds": list(label_ids),
            "headers": dict(headers),
            "internalDate": internal_date,
            "seq": self._seq,
        }
        return gmail_id

    def labels_of(self, gmail_id):
        return set(self.messages[gmail_id]["labelIds"])

    def draft_raw(self, draft_id):
        return b64d(self.drafts[draft_id]["message"]["raw"])

    def mutate_draft_raw(self, draft_id, raw):
        self.drafts[draft_id]["message"]["raw"] = b64e(raw)

    def calls_to(self, method, needle):
        return [c for c in self.calls
                if c["method"] == method and needle in c["url"]]

    def modify_calls(self):
        return [c for c in self.calls if "/modify" in c["url"]]

    # -- transport surface ---------------------------------------------------

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        return self._handle("GET", url, params, None, None, headers)

    def post(self, url, params=None, headers=None, timeout=None,
             json=None, data=None, **kwargs):
        return self._handle("POST", url, params, json, data, headers)

    def put(self, url, params=None, headers=None, timeout=None,
            json=None, data=None, **kwargs):
        return self._handle("PUT", url, params, json, data, headers)

    def delete(self, url, params=None, headers=None, timeout=None, **kwargs):
        return self._handle("DELETE", url, params, None, None, headers)

    # -- routing -------------------------------------------------------------

    def _handle(self, method, url, params, json_body, data, headers):
        self.calls.append({
            "method": method, "url": url, "params": params,
            "json": json_body, "data": data, "headers": dict(headers or {}),
        })
        if url == ga.TOKEN_URL:
            if self.token_status != 200:
                return FakeResponse(self.token_status, {"error": "invalid_grant"})
            return FakeResponse(200, {
                "access_token": ACCESS_TOKEN, "expires_in": 3600})
        if (headers or {}).get("Authorization") != f"Bearer {ACCESS_TOKEN}":
            return FakeResponse(401, {"error": "unauthorized"})

        path = urllib.parse.urlparse(url).path
        if path.endswith("/users/me/profile"):
            return FakeResponse(200, {"emailAddress": self.profile_email})
        if path.endswith("/users/me/labels") and method == "GET":
            return FakeResponse(200, {"labels": self.labels})
        if "/users/me/messages/send" in path and method == "POST":
            return self._send(json_body or {})
        if "/users/me/drafts" in path:
            return self._drafts(method, path, params, json_body)
        if "/users/me/messages" in path:
            return self._messages(method, path, params, json_body)
        return FakeResponse(404, {"error": "not found"})

    def _ordered_records(self):
        return sorted(self.messages.values(),
                      key=lambda r: r["seq"], reverse=True)

    def _messages(self, method, path, params, json_body):
        rest = path.split("/users/me/messages", 1)[1].strip("/")
        if not rest and method == "GET":
            params = params or {}
            records = self._ordered_records()
            if params.get("includeSpamTrash") is False:
                records = [r for r in records
                           if not ({"TRASH", "SPAM"} & set(r["labelIds"]))]
            label_ids = params.get("labelIds") or []
            if isinstance(label_ids, str):
                label_ids = [label_ids]
            for label in label_ids:
                records = [r for r in records if label in r["labelIds"]]
            query = params.get("q") or ""
            if query.startswith("rfc822msgid:"):
                wanted = query.split(":", 1)[1].strip()
                records = [
                    r for r in records
                    if ga.normalize_message_id(
                        r["headers"].get("Message-ID")) == wanted
                ]
            max_results = int(params.get("maxResults") or 100)
            offset = int(params.get("pageToken") or 0)
            page = records[offset:offset + max_results]
            payload = {"messages": [
                {"id": r["id"], "threadId": r["threadId"]} for r in page],
                "resultSizeEstimate": len(records)}
            if offset + max_results < len(records):
                payload["nextPageToken"] = str(offset + max_results)
            return FakeResponse(200, payload)

        segments = rest.split("/")
        gmail_id = urllib.parse.unquote(segments[0])
        record = self.messages.get(gmail_id)
        if record is None:
            return FakeResponse(404, {"error": "not found"})
        if method == "GET":
            return FakeResponse(200, self._resource(record))
        if method == "POST" and len(segments) == 2 and segments[1] == "modify":
            body = json_body or {}
            labels = record["labelIds"]
            for label in body.get("addLabelIds") or []:
                if label not in labels:
                    labels.append(label)
            for label in body.get("removeLabelIds") or []:
                if label in labels:
                    labels.remove(label)
            return FakeResponse(200, {"id": gmail_id, "labelIds": list(labels)})
        return FakeResponse(404, {"error": "not found"})

    @staticmethod
    def _resource(record):
        return {
            "id": record["id"],
            "threadId": record["threadId"],
            "labelIds": list(record["labelIds"]),
            "internalDate": record["internalDate"],
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": name, "value": value}
                    for name, value in record["headers"].items()
                ],
            },
        }

    def _drafts(self, method, path, params, json_body):
        rest = path.split("/users/me/drafts", 1)[1].strip("/")
        if not rest:
            if method != "POST":
                return FakeResponse(404, {"error": "not found"})
            self._draft_seq += 1
            draft_id = f"draft-{self._draft_seq}"
            message_body = (json_body or {}).get("message") or {}
            thread_id = message_body.get("threadId") or f"thread-{draft_id}"
            self.drafts[draft_id] = {
                "id": draft_id,
                "message": {
                    "id": f"msg-{self._draft_seq}",
                    "threadId": thread_id,
                    "raw": message_body.get("raw", ""),
                },
            }
            return FakeResponse(200, {
                "id": draft_id,
                "message": {"id": f"msg-{self._draft_seq}",
                            "threadId": thread_id}})
        draft_id = urllib.parse.unquote(rest.split("/")[0])
        draft = self.drafts.get(draft_id)
        if draft is None:
            return FakeResponse(404, {"error": "not found"})
        if method == "GET":
            return FakeResponse(200, json.loads(json.dumps(draft)))
        if method == "PUT":
            message_body = (json_body or {}).get("message") or {}
            draft["message"]["raw"] = message_body.get("raw", "")
            if message_body.get("threadId"):
                draft["message"]["threadId"] = message_body["threadId"]
            return FakeResponse(200, json.loads(json.dumps(draft)))
        if method == "DELETE":
            del self.drafts[draft_id]
            return FakeResponse(204, {})
        return FakeResponse(404, {"error": "not found"})

    def _send(self, body):
        self._sent_seq += 1
        self.sent.append({
            "raw": b64d(body.get("raw", "")),
            "threadId": body.get("threadId"),
            "json": body,
        })
        if self.on_send is not None:
            self.on_send(self)
        return FakeResponse(200, {"id": f"sent-{self._sent_seq}",
                                  "labelIds": ["SENT"]})


def identity_for(message_id, **overrides):
    identity = {
        "account": "acct",
        "folder": "[Gmail]/All Mail",
        "uid": 42,
        "uidvalidity": "12345",
        "message_id": message_id,
    }
    identity.update(overrides)
    return identity


class GmailTestCase(unittest.TestCase):
    def setUp(self):
        self.session = FakeGmailSession()
        self.session.add_message(
            "m1",
            {"Message-ID": "<one@example.test>",
             "Subject": "First",
             "From": "Alice <alice@example.test>",
             "Date": "Thu, 01 Jan 2026 10:00:00 +0000"},
            ["INBOX", "UNREAD"], thread_id="t1")
        self.session.add_message(
            "m2",
            {"Message-ID": "<two@example.test>",
             "Subject": "=?utf-8?q?H=C3=A9llo?=",
             "From": "Bob <bob@example.test>",
             "Date": "Thu, 01 Jan 2026 11:00:00 +0000"},
            ["INBOX", "STARRED"], thread_id="t2")
        self.session.add_message(
            "m3",
            {"Message-ID": "<three@example.test>",
             "Subject": "Archived",
             "From": "Carol <carol@example.test>",
             "Date": "Thu, 01 Jan 2026 12:00:00 +0000"},
            [], thread_id="t3")
        self.session.add_message(
            "m4",
            {"Message-ID": "<four@example.test>",
             "Subject": "Trashed",
             "From": "Dan <dan@example.test>",
             "Date": "Thu, 01 Jan 2026 13:00:00 +0000"},
            ["TRASH"], thread_id="t4")
        self.gmail = ga.Gmail(dict(ACCOUNT), session=self.session)


class GmailAuthTests(GmailTestCase):
    def test_token_flow_profile_verification_and_caching(self):
        self.gmail.list("INBOX", 20)
        self.gmail.list("INBOX", 20)
        token_calls = [c for c in self.session.calls if c["url"] == ga.TOKEN_URL]
        self.assertEqual(len(token_calls), 1)
        self.assertEqual(token_calls[0]["method"], "POST")
        self.assertEqual(token_calls[0]["data"]["grant_type"], "refresh_token")
        self.assertEqual(token_calls[0]["data"]["client_id"], "test-client-id")
        self.assertEqual(
            token_calls[0]["data"]["refresh_token"], "test-refresh-token")
        self.assertNotIn("Authorization", token_calls[0]["headers"])
        profile_calls = self.session.calls_to("GET", "/users/me/profile")
        self.assertEqual(len(profile_calls), 1)
        self.assertEqual(profile_calls[0]["headers"]["Authorization"],
                         f"Bearer {ACCESS_TOKEN}")

    def test_nested_config_accepted(self):
        account = {"name": "acct", "user": PROFILE_EMAIL,
                   "gmail": {"client_id": "cid", "client_secret": "cs",
                             "refresh_token": "rt"}}
        gmail = ga.Gmail(account, session=self.session)
        self.assertEqual(gmail.list("INBOX", 1)["messages"][0]["message_id"],
                         "two@example.test")

    def test_profile_mismatch_rejected_before_mail_calls(self):
        session = FakeGmailSession(profile_email="other@gmail.com")
        gmail = ga.Gmail(dict(ACCOUNT), session=session)
        with self.assertRaises(ga.GmailIdentityMismatchError):
            gmail.list("INBOX", 20)
        self.assertEqual(session.calls_to("GET", "/users/me/messages"), [])
        self.assertEqual(session.calls_to("POST", "/users/me/messages"), [])

    def test_missing_oauth_config(self):
        gmail = ga.Gmail({"name": "acct", "user": PROFILE_EMAIL},
                         session=self.session)
        with self.assertRaises(ga.GmailConfigError):
            gmail.list("INBOX", 20)
        self.assertEqual(self.session.calls, [])

    def test_token_failure_is_generic_and_secret_free(self):
        self.session.token_status = 400
        with self.assertRaises(ga.GmailUpstreamError) as caught:
            self.gmail.list("INBOX", 20)
        message = str(caught.exception)
        self.assertNotIn("test-client-secret", message)
        self.assertNotIn("test-refresh-token", message)
        self.assertNotIn(ACCESS_TOKEN, message)
        self.assertEqual(self.session.calls_to("GET", "/users/me/profile"), [])

    def test_injected_access_token_skips_token_endpoint(self):
        gmail = ga.Gmail(dict(ACCOUNT), session=self.session,
                         access_token=ACCESS_TOKEN)
        gmail.list("INBOX", 1)
        self.assertEqual(
            [c for c in self.session.calls if c["url"] == ga.TOKEN_URL], [])

    def test_default_transport_honors_patched_session_factory(self):
        fake_requests = types.SimpleNamespace(Session=lambda: self.session)
        gmail = ga.Gmail(dict(ACCOUNT))
        with patch.object(ga, "requests", fake_requests):
            page = gmail.list("INBOX", 1)
        self.assertEqual(page["messages"][0]["message_id"], "two@example.test")

    def test_transport_does_not_retry_on_type_error(self):
        with patch.object(self.session, "post", side_effect=TypeError()) as post:
            with self.assertRaises(ga.GmailUpstreamError):
                self.gmail._transport_call("POST", "https://example.test")
            self.assertEqual(post.call_count, 1)

    def test_default_session_mounts_sized_http_adapter(self):
        gmail = ga.Gmail(dict(ACCOUNT))
        session = gmail.session
        https_adapter = session.get_adapter("https://gmail.googleapis.com")
        http_adapter = session.get_adapter("http://example.test")
        self.assertEqual(https_adapter._pool_connections, ga._LIST_FETCH_WORKERS)
        self.assertEqual(https_adapter._pool_maxsize, ga._LIST_FETCH_WORKERS)
        self.assertEqual(http_adapter._pool_connections, ga._LIST_FETCH_WORKERS)
        self.assertEqual(http_adapter._pool_maxsize, ga._LIST_FETCH_WORKERS)

    def test_concurrent_token_refresh_runs_once(self):
        barrier = threading.Barrier(6)
        call_lock = threading.Lock()
        token_calls = []

        orig_handle = self.session._handle

        def slow_token_handle(method, url, params, json_body, data, headers):
            if url == ga.TOKEN_URL:
                time.sleep(0.03)
                with call_lock:
                    token_calls.append(url)
            with call_lock:
                return orig_handle(method, url, params, json_body, data, headers)

        self.session._handle = slow_token_handle
        headers_seen = []

        def worker():
            barrier.wait()
            self.gmail._ensure_ready()
            headers_seen.append(self.gmail._auth_headers()["Authorization"])

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(token_calls), 1)
        self.assertEqual(headers_seen, [f"Bearer {ACCESS_TOKEN}"] * 6)


class GmailListTests(GmailTestCase):
    def test_list_inbox_shape_flags_and_pagination(self):
        page1 = self.gmail.list("INBOX", 1)
        self.assertEqual(page1["next_before_uid"], "1")
        self.assertIsInstance(page1["next_before_uid"], str)
        self.assertEqual(page1["messages"], [{
            "folder": "INBOX",
            "uid": 1,
            "uidvalidity": "1",
            "message_id": "two@example.test",
            "subject": "Héllo",
            "sender": "Bob <bob@example.test>",
            "date": "Thu, 01 Jan 2026 11:00:00 +0000",
            "flags": ["\\Seen", "\\Flagged"],
        }])
        page2 = self.gmail.list("INBOX", 1, page1["next_before_uid"])
        self.assertIsNone(page2["next_before_uid"])
        self.assertEqual(page2["messages"][0]["message_id"], "one@example.test")
        self.assertEqual(page2["messages"][0]["flags"], [])
        list_calls = self.session.calls_to("GET", "/users/me/messages")
        first_params = [c for c in list_calls
                        if "/messages?" not in c["url"]
                        and c["params"].get("maxResults") == 1][0]["params"]
        # The list call itself (not metadata fetches) carries label filters.
        list_call = [c for c in list_calls if c["params"] and
                     c["params"].get("labelIds") == ["INBOX"]][0]
        self.assertEqual(list_call["params"]["includeSpamTrash"], False)
        self.assertEqual(first_params["maxResults"], 1)

    def test_list_all_mail_excludes_trash_and_uses_no_label_filter(self):
        page = self.gmail.list("[Gmail]/All Mail", 50)
        ids = [m["message_id"] for m in page["messages"]]
        self.assertEqual(
            ids, ["three@example.test", "two@example.test", "one@example.test"])
        list_calls = [c for c in self.session.calls_to("GET", "/users/me/messages")
                      if c["params"] and "pageToken" not in c["params"]
                      and "format" not in c["params"]]
        self.assertNotIn("labelIds", list_calls[0]["params"])

    def test_list_rejects_trash_spam_and_bad_limits_and_clamps(self):
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.list("Trash", 20)
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.list("SPAM", 20)
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.list("INBOX", 0)
        page = self.gmail.list("INBOX", 999)
        self.assertEqual(len(page["messages"]), 2)
        list_call = [c for c in self.session.calls_to("GET", "/users/me/messages")
                     if c["params"] and c["params"].get("labelIds")][0]
        self.assertEqual(list_call["params"]["maxResults"], 50)

    def test_list_parallel_fetch_preserves_order_with_out_of_order_completion(self):
        session = FakeGmailSession()
        for i in range(1, 13):
            session.add_message(
                f"msg-{i}",
                {"Message-ID": f"<m{i}@example.test>",
                 "Subject": f"Subject {i}",
                 "From": f"User {i} <u{i}@example.test>",
                 "Date": "Thu, 01 Jan 2026 10:00:00 +0000"},
                ["INBOX"], thread_id=f"t-{i}")
        gmail = ga.Gmail(dict(ACCOUNT), session=session)
        lock = threading.Lock()
        in_flight = 0
        max_in_flight = 0
        orig_get_message = gmail._get_message

        def delayed_get_message(gid, fmt="metadata"):
            nonlocal in_flight, max_in_flight
            num = int(gid.split("-")[1])
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            try:
                # Higher-numbered (earlier in list) messages sleep longer so
                # completions arrive out of order.
                time.sleep(0.002 * num)
                with lock:
                    return orig_get_message(gid, fmt=fmt)
            finally:
                with lock:
                    in_flight -= 1

        with patch.object(gmail, "_get_message", side_effect=delayed_get_message):
            page = gmail.list("INBOX", 20)

        expected = [f"m{i}@example.test" for i in range(12, 0, -1)]
        self.assertEqual([m["message_id"] for m in page["messages"]], expected)
        self.assertGreater(max_in_flight, 1)
        self.assertLessEqual(max_in_flight, ga._LIST_FETCH_WORKERS)

    def test_list_parallel_fetch_skips_404_and_preserves_remaining_order(self):
        session = FakeGmailSession()
        for i in range(1, 6):
            session.add_message(
                f"msg-{i}",
                {"Message-ID": f"<m{i}@example.test>",
                 "Subject": f"Subject {i}",
                 "From": f"User {i} <u{i}@example.test>",
                 "Date": "Thu, 01 Jan 2026 10:00:00 +0000"},
                ["INBOX"], thread_id=f"t-{i}")
        gmail = ga.Gmail(dict(ACCOUNT), session=session)
        orig_get_message = gmail._get_message

        def flaky_get_message(gid, fmt="metadata"):
            if gid in ("msg-4", "msg-2"):
                raise ga.GmailNotFoundError("vanished")
            return orig_get_message(gid, fmt=fmt)

        with patch.object(gmail, "_get_message", side_effect=flaky_get_message):
            page = gmail.list("INBOX", 10)

        self.assertEqual(
            [m["message_id"] for m in page["messages"]],
            ["m5@example.test", "m3@example.test", "m1@example.test"],
        )

    def test_list_parallel_fetch_propagates_first_non_404_error_in_input_order(self):
        session = FakeGmailSession()
        for i in range(1, 5):
            session.add_message(
                f"msg-{i}",
                {"Message-ID": f"<m{i}@example.test>",
                 "Subject": f"Subject {i}",
                 "From": f"User {i} <u{i}@example.test>",
                 "Date": "Thu, 01 Jan 2026 10:00:00 +0000"},
                ["INBOX"], thread_id=f"t-{i}")
        gmail = ga.Gmail(dict(ACCOUNT), session=session)

        # Input order from FakeGmailSession is msg-4, msg-3, msg-2, msg-1.
        # msg-3 fails slower than msg-2, but msg-3 is earlier in input order.
        def failing_get_message(gid, fmt="metadata"):
            if gid == "msg-4":
                raise ga.GmailNotFoundError("gone")
            if gid == "msg-3":
                time.sleep(0.03)
                raise ga.GmailUpstreamError("first-in-order")
            if gid == "msg-2":
                raise ga.GmailUpstreamError("second-in-order")
            return session._resource(session.messages[gid])

        with patch.object(gmail, "_get_message", side_effect=failing_get_message):
            with self.assertRaises(ga.GmailUpstreamError) as caught:
                gmail.list("INBOX", 10)
        self.assertEqual(str(caught.exception), "first-in-order")

    def test_list_single_stub_fetches_without_thread_pool(self):
        with patch.object(
            concurrent.futures, "ThreadPoolExecutor",
            side_effect=AssertionError("pool should not be created for 1 stub"),
        ):
            page = self.gmail.list("INBOX", 1)
        self.assertEqual(len(page["messages"]), 1)
        self.assertEqual(page["messages"][0]["message_id"], "two@example.test")

    def test_label_cache_refreshes_once_on_miss(self):
        self.assertEqual(self.gmail._resolve_user_label("Work"), "Label_42")
        self.assertEqual(len(self.session.calls_to("GET", "/users/me/labels")), 1)

        # Cache hit does not refetch labels.
        self.assertEqual(self.gmail._resolve_user_label("Work"), "Label_42")
        self.assertEqual(len(self.session.calls_to("GET", "/users/me/labels")), 1)

        # Add a new label after the cache was populated; miss triggers 1 refresh.
        self.session.labels.append({"id": "Label_99", "name": "Projects"})
        self.assertEqual(self.gmail._resolve_user_label("Projects"), "Label_99")
        self.assertEqual(len(self.session.calls_to("GET", "/users/me/labels")), 2)

        # Still-missing label refreshes once from warm cache, then raises.
        with self.assertRaises(ga.GmailValidationError):
            self.gmail._resolve_user_label("Nonexistent")
        self.assertEqual(len(self.session.calls_to("GET", "/users/me/labels")), 3)


class GmailLabelActionTests(GmailTestCase):
    identity = staticmethod(identity_for)

    def test_flag_seen_roundtrip_and_noop(self):
        identity = identity_for("one@example.test")
        snapshot = dict(identity)
        result = self.gmail.flag(identity, "seen", True)
        self.assertEqual(identity, snapshot)
        self.assertEqual(result["identity"], snapshot)
        self.assertNotIn("UNREAD", self.session.labels_of("m1"))
        self.assertEqual(result["undo"]["add_label_ids"], ["UNREAD"])
        self.assertEqual(result["undo"]["remove_label_ids"], [])
        modify_count = len(self.session.modify_calls())
        again = self.gmail.flag(identity, "seen", True)
        self.assertIsNone(again["undo"])
        self.assertEqual(len(self.session.modify_calls()), modify_count)
        self.gmail.undo(result["identity"], result["undo"])
        self.assertIn("UNREAD", self.session.labels_of("m1"))

    def test_flag_seen_disable_marks_unread(self):
        identity = identity_for("two@example.test")  # seen + starred
        result = self.gmail.flag(identity, "seen", False)
        self.assertIn("UNREAD", self.session.labels_of("m2"))
        self.assertEqual(result["undo"]["remove_label_ids"], ["UNREAD"])
        self.gmail.undo(result["identity"], result["undo"])
        self.assertNotIn("UNREAD", self.session.labels_of("m2"))

    def test_flag_flagged_roundtrip(self):
        identity = identity_for("two@example.test")
        result = self.gmail.flag(identity, "flagged", False)
        self.assertNotIn("STARRED", self.session.labels_of("m2"))
        self.gmail.undo(result["identity"], result["undo"])
        self.assertIn("STARRED", self.session.labels_of("m2"))
        inbox = identity_for("one@example.test")
        result = self.gmail.flag(inbox, "\\Flagged", True)
        self.assertIn("STARRED", self.session.labels_of("m1"))

    def test_flag_validation(self):
        identity = identity_for("one@example.test")
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.flag(identity, "priority", True)
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.flag(identity, "seen", "yes")
        self.assertEqual(self.session.modify_calls(), [])

    def test_archive_and_already_archived(self):
        identity = identity_for("one@example.test")
        result = self.gmail.archive(identity)
        self.assertEqual(result["identity"], identity)
        self.assertNotIn("INBOX", self.session.labels_of("m1"))
        self.assertEqual(result["undo"]["add_label_ids"], ["INBOX"])
        self.gmail.undo(result["identity"], result["undo"])
        self.assertIn("INBOX", self.session.labels_of("m1"))

        archived = identity_for("three@example.test")
        modify_count = len(self.session.modify_calls())
        result = self.gmail.archive(archived)
        self.assertIsNone(result["undo"])
        self.assertEqual(len(self.session.modify_calls()), modify_count)

    def test_move_to_user_label_and_undo(self):
        identity = identity_for("one@example.test")
        before = self.session.labels_of("m1")
        result = self.gmail.move(identity, "Work")
        self.assertEqual(result["identity"], identity)
        self.assertIn("Label_42", self.session.labels_of("m1"))
        self.assertNotIn("INBOX", self.session.labels_of("m1"))
        self.gmail.undo(result["identity"], result["undo"])
        self.assertEqual(self.session.labels_of("m1"), before)

    def test_move_to_inbox(self):
        identity = identity_for("three@example.test")
        self.gmail.move(identity, "INBOX")
        self.assertIn("INBOX", self.session.labels_of("m3"))

    def test_move_rejects_restricted_destinations(self):
        identity = identity_for("one@example.test")
        for folder in ("Trash", "Spam", "Sent", "Drafts"):
            with self.assertRaises(ga.GmailValidationError):
                self.gmail.move(identity, folder)
        self.assertEqual(self.session.labels_of("m1"), {"INBOX", "UNREAD"})
        self.assertEqual(self.session.modify_calls(), [])

    def test_no_trash_spam_or_delete_calls(self):
        identity = identity_for("one@example.test")
        result = self.gmail.flag(identity, "flagged", True)
        self.gmail.undo(result["identity"], result["undo"])
        moved = self.gmail.move(identity, "Work")
        self.gmail.undo(moved["identity"], moved["undo"])
        self.gmail.archive(identity)
        for call in self.session.calls:
            self.assertNotEqual(call["method"], "DELETE")
            self.assertNotIn("/messages/send", call["url"])
            body = call["json"] or {}
            for key in ("addLabelIds", "removeLabelIds"):
                for label in body.get(key) or []:
                    self.assertNotIn(label, {"TRASH", "SPAM"})

    def test_undo_validation_and_imap_style(self):
        identity = identity_for("two@example.test")  # currently seen
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.undo(identity, None)
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.undo(identity, {})
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.undo(identity, {
                "add_label_ids": ["TRASH"], "remove_label_ids": []})
        self.gmail.undo(identity, {"flag": "seen", "enabled": False})
        self.assertIn("UNREAD", self.session.labels_of("m2"))


class GmailLocateTests(GmailTestCase):
    def test_requires_canonical_all_mail_identity(self):
        identity = identity_for("one@example.test", folder="INBOX")
        with self.assertRaises(ga.GmailIdentityMismatchError):
            self.gmail.archive(identity)
        self.assertEqual(self.session.calls, [])

    def test_uid_and_uidvalidity_are_structural_only(self):
        identity = identity_for(
            "one@example.test", uid=999, uidvalidity="777")
        self.gmail.archive(identity)
        self.assertNotIn("INBOX", self.session.labels_of("m1"))

    def test_bracketed_message_id_is_normalized(self):
        identity = identity_for("<one@example.test>")
        result = self.gmail.archive(identity)
        self.assertEqual(result["identity"]["message_id"], "one@example.test")
        self.assertNotIn("INBOX", self.session.labels_of("m1"))

    def test_account_mismatch_rejected(self):
        identity = identity_for("one@example.test", account="other")
        with self.assertRaises(ga.GmailIdentityMismatchError):
            self.gmail.archive(identity)
        self.assertEqual(self.session.calls, [])

    def test_ambiguous_message_id_is_conflict_without_mutation(self):
        headers = {"Message-ID": "<dup@example.test>", "Subject": "Dup",
                   "From": "Eve <eve@example.test>",
                   "Date": "Thu, 01 Jan 2026 14:00:00 +0000"}
        self.session.add_message("m5", headers, ["INBOX"])
        self.session.add_message("m6", headers, ["INBOX"])
        with self.assertRaises(ga.GmailConflictError):
            self.gmail.archive(identity_for("dup@example.test"))
        self.assertEqual(self.session.modify_calls(), [])
        self.assertIn("INBOX", self.session.labels_of("m5"))
        self.assertIn("INBOX", self.session.labels_of("m6"))

    def test_missing_message_is_not_found(self):
        with self.assertRaises(ga.GmailNotFoundError):
            self.gmail.archive(identity_for("missing@example.test"))
        self.assertEqual(self.session.modify_calls(), [])

    def test_trashed_message_is_not_actionable(self):
        with self.assertRaises(ga.GmailNotFoundError):
            self.gmail.archive(identity_for("four@example.test"))


class GmailDraftTests(GmailTestCase):
    def test_draft_create_and_preview_exact_roundtrip(self):
        result = self.gmail.draft(
            "rcpt@example.test", "Héllo ☃", "Body text\nsecond line")
        self.assertTrue(result["draft_id"])
        self.assertEqual(len(result["version"]), 64)
        int(result["version"], 16)
        raw = self.session.draft_raw(result["draft_id"])
        self.assertEqual(
            ga.Gmail._parse_reviewed_raw(raw),
            {"to": "rcpt@example.test", "subject": "Héllo ☃",
             "body": "Body text\nsecond line"})
        self.assertEqual(result["version"], hashlib.sha256(raw).hexdigest())
        preview = self.gmail.preview(result["draft_id"])
        self.assertEqual(preview, {
            "to": "rcpt@example.test",
            "subject": "Héllo ☃",
            "body": "Body text\nsecond line",
            "version": result["version"],
            "draft_id": result["draft_id"],
        })

    def test_draft_validation_before_any_network(self):
        bad_calls = [
            ("a@x.test, b@y.test", "s", "b"),
            ("a@x.test", "bad\nsubject", "b"),
            ("a@x.test", "s", None),
            ("not-an-address", "s", "b"),
        ]
        for to, subject, body in bad_calls:
            with self.assertRaises(ga.GmailValidationError):
                self.gmail.draft(to, subject, body)
        self.assertEqual(self.session.calls, [])
        self.assertEqual(self.session.drafts, {})

    def test_draft_display_name_to_is_normalized_and_subject_stripped(self):
        result = self.gmail.draft(
            "Rcpt Name <rcpt@example.test>", "  spaced subject  ", "body")
        preview = self.gmail.preview(result["draft_id"])
        self.assertEqual(preview["to"], "rcpt@example.test")
        self.assertEqual(preview["subject"], "spaced subject")

    def test_draft_reply_threading(self):
        self.session.add_message(
            "m9",
            {"Message-ID": "<nine@example.test>",
             "In-Reply-To": "<eight@example.test>",
             "References": "<seven@example.test> <eight@example.test>",
             "Subject": "Re: thread", "From": "Nia <nia@example.test>",
             "Date": "Thu, 01 Jan 2026 15:00:00 +0000"},
            ["INBOX"], thread_id="t9")
        result = self.gmail.draft(
            "rcpt@example.test", "Re: thread", "reply body",
            reply_identity=identity_for("nine@example.test"))
        preview = self.gmail.preview(result["draft_id"])
        self.assertEqual(preview["reply_message_id"], "nine@example.test")
        self.gmail.draft(preview["to"], preview["subject"], "edited reply",
                         reply_identity=identity_for(preview["reply_message_id"]),
                         draft_id=result["draft_id"])
        draft = self.session.drafts[result["draft_id"]]
        self.assertEqual(draft["message"]["threadId"], "t9")
        import email as _email
        msg = _email.message_from_bytes(self.session.draft_raw(result["draft_id"]))
        self.assertEqual(msg["In-Reply-To"], "<nine@example.test>")
        self.assertEqual(
            msg["References"],
            "<seven@example.test> <eight@example.test> <nine@example.test>")

    def test_draft_reply_requires_canonical_identity(self):
        with self.assertRaises(ga.GmailIdentityMismatchError):
            self.gmail.draft(
                "rcpt@example.test", "s", "b",
                reply_identity=identity_for(
                    "one@example.test", folder="INBOX"))

    def test_draft_edit_existing(self):
        created = self.gmail.draft("rcpt@example.test", "v1", "first")
        edited = self.gmail.draft(
            "rcpt@example.test", "v2", "second", draft_id=created["draft_id"])
        self.assertEqual(edited["draft_id"], created["draft_id"])
        self.assertNotEqual(edited["version"], created["version"])
        self.assertEqual(len(self.session.drafts), 1)
        preview = self.gmail.preview(created["draft_id"])
        self.assertEqual(preview["subject"], "v2")
        self.assertEqual(preview["body"], "second")
        self.assertEqual(preview["version"], edited["version"])

    def test_preview_rejects_cc_and_multipart(self):
        created = self.gmail.draft("rcpt@example.test", "s", "b")
        cc_raw = (
            b"To: rcpt@example.test\r\nCc: sneaky@example.test\r\n"
            b"Subject: s\r\nMIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=\"utf-8\"\r\n\r\nbody\r\n")
        self.session.mutate_draft_raw(created["draft_id"], cc_raw)
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.preview(created["draft_id"])

        multipart_raw = (
            b"To: rcpt@example.test\r\nSubject: s\r\nMIME-Version: 1.0\r\n"
            b"Content-Type: multipart/mixed; boundary=\"B\"\r\n\r\n"
            b"--B\r\nContent-Type: text/plain\r\n\r\nbody\r\n"
            b"--B\r\nContent-Type: text/plain\r\n"
            b"Content-Disposition: attachment; filename=\"x.txt\"\r\n\r\n"
            b"data\r\n--B--\r\n")
        self.session.mutate_draft_raw(created["draft_id"], multipart_raw)
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.preview(created["draft_id"])

    def test_send_exact_snapshot_keeps_draft(self):
        created = self.gmail.draft("rcpt@example.test", "Ship it", "payload")
        preview = self.gmail.preview(created["draft_id"])
        snapshot = self.session.draft_raw(created["draft_id"])
        result = self.gmail.send(created["draft_id"], preview["version"])
        self.assertEqual(result["status"], "sent")
        self.assertIs(result["draft_deleted"], False)
        self.assertEqual(len(self.session.sent), 1)
        self.assertEqual(self.session.sent[0]["raw"], snapshot)
        self.assertEqual(
            ga.Gmail._parse_reviewed_raw(self.session.sent[0]["raw"]),
            {"to": "rcpt@example.test", "subject": "Ship it", "body": "payload"})
        # Sent via immutable raw snapshot, never via the mutable draft id.
        self.assertEqual(
            self.session.calls_to("POST", f"/drafts/{created['draft_id']}/send"),
            [])
        self.assertEqual(len(self.session.calls_to(
            "POST", "/users/me/messages/send")), 1)
        self.assertIn(created["draft_id"], self.session.drafts)

    def test_send_rejects_changed_draft_without_sending_or_deleting(self):
        created = self.gmail.draft("rcpt@example.test", "Original", "body")
        preview = self.gmail.preview(created["draft_id"])
        tampered = ga.Gmail._build_raw(
            "rcpt@example.test", "Tampered", "body")
        self.session.mutate_draft_raw(created["draft_id"], tampered)
        with self.assertRaises(ga.GmailConflictError):
            self.gmail.send(created["draft_id"], preview["version"])
        self.assertEqual(self.session.sent, [])
        self.assertEqual(
            self.session.draft_raw(created["draft_id"]), tampered)

    def test_send_wrong_version_sends_nothing(self):
        created = self.gmail.draft("rcpt@example.test", "s", "b")
        with self.assertRaises(ga.GmailConflictError):
            self.gmail.send(created["draft_id"], "0" * 64)
        self.assertEqual(self.session.sent, [])
        self.assertIn(created["draft_id"], self.session.drafts)

    def test_send_leaves_concurrently_modified_draft(self):
        created = self.gmail.draft("rcpt@example.test", "s", "b")
        preview = self.gmail.preview(created["draft_id"])
        tampered = ga.Gmail._build_raw("rcpt@example.test", "Later edit", "b2")

        def mutate(session):
            session.mutate_draft_raw(created["draft_id"], tampered)

        self.session.on_send = mutate
        result = self.gmail.send(created["draft_id"], preview["version"])
        self.assertEqual(result["status"], "sent")
        self.assertIs(result["draft_deleted"], False)
        self.assertEqual(len(self.session.sent), 1)
        self.assertEqual(
            self.session.draft_raw(created["draft_id"]), tampered)

    def test_send_rejects_cc_draft_even_with_matching_version(self):
        created = self.gmail.draft("rcpt@example.test", "s", "b")
        cc_raw = (
            b"To: rcpt@example.test\r\nCc: sneaky@example.test\r\n"
            b"Subject: s\r\nMIME-Version: 1.0\r\n"
            b"Content-Type: text/plain; charset=\"utf-8\"\r\n\r\nbody\r\n")
        self.session.mutate_draft_raw(created["draft_id"], cc_raw)
        version = hashlib.sha256(cc_raw).hexdigest()
        with self.assertRaises(ga.GmailValidationError):
            self.gmail.send(created["draft_id"], version)
        self.assertEqual(self.session.sent, [])
        self.assertIn(created["draft_id"], self.session.drafts)

    def test_send_presend_fetch_errors_raise_gmail_submission_not_started(self):
        created = self.gmail.draft("rcpt@example.test", "s", "b")
        preview = self.gmail.preview(created["draft_id"])

        # 1. GET draft fails with 503 before POST /messages/send.
        orig_drafts = self.session._drafts
        self.session._drafts = lambda *args, **kwargs: FakeResponse(503, {"error": "unavailable"})
        try:
            with self.assertRaises(ga.GmailSubmissionNotStarted):
                self.gmail.send(created["draft_id"], preview["version"])
        finally:
            self.session._drafts = orig_drafts
        self.assertEqual(self.session.sent, [])
        self.assertEqual(self.session.calls_to("POST", "/users/me/messages/send"), [])

        # 2. Token refresh fails before draft fetch on a fresh client.
        fresh_session = FakeGmailSession()
        fresh_session.token_status = 503
        fresh_gmail = ga.Gmail(dict(ACCOUNT), session=fresh_session)
        with self.assertRaises(ga.GmailSubmissionNotStarted):
            fresh_gmail.send(created["draft_id"], preview["version"])
        self.assertEqual(fresh_session.calls_to("POST", "/users/me/messages/send"), [])

    def test_send_post_submission_error_stays_gmail_upstream_error(self):
        created = self.gmail.draft("rcpt@example.test", "s", "b")
        preview = self.gmail.preview(created["draft_id"])
        self.session._send = lambda _body: FakeResponse(503, {"error": "backend timeout"})
        with self.assertRaises(ga.GmailUpstreamError) as caught:
            self.gmail.send(created["draft_id"], preview["version"])
        self.assertNotIsInstance(caught.exception, ga.GmailSubmissionNotStarted)
        self.assertEqual(len(self.session.calls_to("POST", "/users/me/messages/send")), 1)



class GmailHelperTests(unittest.TestCase):
    def test_normalize_message_id(self):
        self.assertEqual(ga.normalize_message_id("<a@b>"), "a@b")
        self.assertEqual(ga.normalize_message_id("<a@b> (comment)"), "a@b")
        self.assertEqual(ga.normalize_message_id("a@b"), "a@b")
        self.assertEqual(ga.normalize_message_id(""), "")
        self.assertEqual(ga.normalize_message_id(None), "")

    def test_canonical_all_mail_names(self):
        for name in ("All Mail", "[Gmail]/All Mail", "[google mail]/all mail"):
            self.assertTrue(ga.is_canonical_all_mail_folder(name))
        for name in ("INBOX", "Trash", "Work", ""):
            self.assertFalse(ga.is_canonical_all_mail_folder(name))

    def test_repr_has_no_secrets(self):
        gmail = ga.Gmail(dict(ACCOUNT), session=FakeGmailSession())
        self.assertNotIn("test-client-secret", repr(gmail))
        self.assertNotIn("test-refresh-token", repr(gmail))


if __name__ == "__main__":
    unittest.main()
