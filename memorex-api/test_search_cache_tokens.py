import asyncio
import contextlib
import importlib.util
import os
import re
import socket
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


def _ensure_stub_modules():
    if "aiohttp" not in sys.modules:
        try:
            import aiohttp  # noqa: F401
        except ModuleNotFoundError:
            aiohttp_stub = types.ModuleType("aiohttp")

            class _DummyClientSession:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

            aiohttp_stub.ClientSession = _DummyClientSession
            sys.modules["aiohttp"] = aiohttp_stub

    if "psycopg2" not in sys.modules:
        try:
            import psycopg2  # noqa: F401
        except ModuleNotFoundError:
            psycopg2_stub = types.ModuleType("psycopg2")
            psycopg2_stub.__path__ = []

            class _UndefinedTable(Exception):
                pass

            class _UndefinedColumn(Exception):
                pass

            class _QueryCanceled(Exception):
                pass

            errors_stub = types.SimpleNamespace(
                UndefinedTable=_UndefinedTable,
                UndefinedColumn=_UndefinedColumn,
                QueryCanceled=_QueryCanceled,
            )
            extras_stub = types.ModuleType("psycopg2.extras")
            extras_stub.RealDictCursor = object
            pool_stub = types.ModuleType("psycopg2.pool")
            pool_stub.ThreadedConnectionPool = MagicMock()

            psycopg2_stub.errors = errors_stub
            psycopg2_stub.extras = extras_stub
            psycopg2_stub.pool = pool_stub
            psycopg2_stub.connect = MagicMock()
            sys.modules["psycopg2"] = psycopg2_stub
            sys.modules["psycopg2.extras"] = extras_stub
            sys.modules["psycopg2.pool"] = pool_stub

    if "requests" not in sys.modules:
        try:
            import requests  # noqa: F401
        except ModuleNotFoundError:
            requests_stub = types.ModuleType("requests")
            requests_stub.post = MagicMock()
            requests_stub.get = MagicMock()
            sys.modules["requests"] = requests_stub


_ensure_stub_modules()
os.environ.setdefault("POSTGRES_PASSWORD", "test")
os.environ.setdefault("AGENTMEMORY_TOKEN", "test-token")
os.environ.setdefault("REDIS_URL", "")
os.environ.setdefault("RERANKER_ENABLED", "false")


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


api = _load_module("memorex_api_main_cache_test", "main.py")
mv = _load_module("migrate_vectors_cache_test", "migrate_vectors.py")


class FakeRedis:
    """Minimal in-memory Redis stub supporting MGET, GET, SET (with NX), SETEX, and DELETE."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.mget_calls: list[list[str]] = []
        self.get_calls: list[str] = []
        self.set_calls: list[tuple[str, str, bool]] = []
        self.setex_calls: list[tuple[str, int, str]] = []
        self.fail_on: set[str] = set()
        self.fail_next_set_nx_with: dict[str, str] = {}

    def mget(self, keys):
        key_list = list(keys)
        self.mget_calls.append(key_list)
        if "mget" in self.fail_on:
            raise RuntimeError("Redis MGET unavailable")
        return [self.store.get(k) for k in key_list]

    def get(self, key: str):
        self.get_calls.append(key)
        if "get" in self.fail_on:
            raise RuntimeError("Redis GET unavailable")
        return self.store.get(key)

    def set(self, key: str, value: str, nx: bool = False):
        self.set_calls.append((key, value, nx))
        if "set" in self.fail_on:
            raise RuntimeError("Redis SET unavailable")
        if nx:
            if key in self.fail_next_set_nx_with:
                self.store[key] = self.fail_next_set_nx_with.pop(key)
                return False
            if key in self.store:
                return False
        self.store[key] = str(value)
        return True

    def setex(self, key: str, ttl: int, value: str):
        self.setex_calls.append((key, ttl, value))
        if "setex" in self.fail_on:
            raise RuntimeError("Redis SETEX unavailable")
        self.store[key] = str(value)
        return True

    def delete(self, key: str):
        return 1 if self.store.pop(key, None) is not None else 0


class _SimpleCursor:
    def __init__(self, rowcount: int = 1, fetchone_results=None, fetchall_results=None):
        self.rowcount = rowcount
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_results = list(fetchall_results or [])
        self.executed: list[tuple[str, object]] = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        if self._fetchone_results:
            return self._fetchone_results.pop(0)
        return {"id": 101, "to_regclass": "memory_agent"}

    def fetchall(self):
        if self._fetchall_results:
            return self._fetchall_results.pop(0)
        return []


class _SimpleConnection:
    def __init__(self, cursor: _SimpleCursor):
        self._cursor = cursor
        self.commit_count = 0
        self.rollback_count = 0
        self.closed = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commit_count += 1

    def rollback(self):
        self.rollback_count += 1


def _make_candidate(mem_id: int, category: str, document: str) -> dict:
    return {
        "id": mem_id,
        "category": category,
        "document": document,
        "metadata": {"lifecycle_status": "active"},
        "similarity": 0.91,
        "distance": 0.09,
        "lexical_score": 0.5,
        "combined_score": 0.85,
    }


def _simulate_worker_restart(module):
    with module.search_cache_lock:
        module.search_generation = 0
        module.local_search_generations.clear()
        module.search_cache.clear()
        module.pending_dirty_search_categories.clear()
        module._pending_dirty_search_versions.clear()
        module._redis_recovery_epoch = 0
    module._reset_redis_cooldown()


def _reset_mv_redis_state(module):
    with module._redis_cooldown_lock:
        module.pending_dirty_search_categories.clear()
        module._pending_dirty_search_versions.clear()
    module._reset_redis_cooldown()


@contextlib.contextmanager
def _blackhole_tcp_server():
    """Local TCP listener that accepts connections and never replies."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(16)
    server.settimeout(0.05)
    port = server.getsockname()[1]
    stop_event = threading.Event()
    accepted: list[socket.socket] = []

    def _accept_loop():
        while not stop_event.is_set():
            try:
                conn, _addr = server.accept()
                accepted.append(conn)
            except socket.timeout:
                continue
            except OSError:
                break

    thread = threading.Thread(target=_accept_loop, daemon=True)
    thread.start()
    try:
        yield f"redis://127.0.0.1:{port}/0"
    finally:
        stop_event.set()
        thread.join(timeout=1.0)
        for conn in accepted:
            try:
                conn.close()
            except OSError:
                pass
        try:
            server.close()
        except OSError:
            pass


class SearchCacheGenerationTokenTests(unittest.TestCase):
    def setUp(self):
        self.fake_redis = FakeRedis()
        _simulate_worker_restart(api)
        _reset_mv_redis_state(mv)
        self._orig_api_redis = api.redis_client
        self._orig_mv_redis = mv.redis_client
        api.redis_client = self.fake_redis
        mv.redis_client = self.fake_redis

    def tearDown(self):
        api.redis_client = self._orig_api_redis
        mv.redis_client = self._orig_mv_redis
        _simulate_worker_restart(api)
        _reset_mv_redis_state(mv)

    def _run_search_multi(self, query_obj, db_state_by_category: dict[str, list[dict]], call_log: list[str]):
        def fake_search_category_parallel(category, *args, **kwargs):
            call_log.append(category)
            return [dict(item) for item in db_state_by_category.get(category, [])]

        with patch.object(api, "get_cached_embedding", return_value=[0.1, 0.2, 0.3]), \
             patch.object(api, "search_category_parallel", side_effect=fake_search_category_parallel), \
             patch.object(api, "hydrate_candidates", side_effect=lambda items, **kw: items), \
             patch.object(api, "rerank_candidates", side_effect=lambda q, items, limit, **kw: items[:limit]):
            return api.search_multi(query_obj, token="test-token")

    def test_search_cache_key_uses_single_batched_mget_and_set_nx(self):
        q = api.MultiSearchQuery(query="deployment checklist", categories=["agent", "emails", "code"])
        key1 = api.search_cache_key(q, ["agent", "emails", "code"], 10)

        self.assertEqual(
            self.fake_redis.mget_calls,
            [["memorex:search:gen:agent", "memorex:search:gen:emails", "memorex:search:gen:code"]],
        )
        # All three missing tokens were initialized with SET ... NX.
        nx_keys = [k for k, _v, nx in self.fake_redis.set_calls if nx]
        self.assertEqual(
            nx_keys,
            ["memorex:search:gen:agent", "memorex:search:gen:emails", "memorex:search:gen:code"],
        )

        # Second call uses existing tokens with one MGET and no additional SET calls.
        prev_set_count = len(self.fake_redis.set_calls)
        key2 = api.search_cache_key(q, ["agent", "emails", "code"], 10)
        self.assertEqual(key1, key2)
        self.assertEqual(len(self.fake_redis.mget_calls), 2)
        self.assertEqual(len(self.fake_redis.set_calls), prev_set_count)

    def test_set_nx_race_uses_existing_token_from_winning_worker(self):
        self.fake_redis.fail_next_set_nx_with["memorex:search:gen:agent"] = "winner-token-123"
        tokens, use_redis = api._get_search_generation_tokens(["agent"])
        self.assertTrue(use_redis)
        self.assertEqual(tokens, {"mode": "redis", "tokens": {"agent": "winner-token-123"}})
        self.assertIn("memorex:search:gen:agent", self.fake_redis.get_calls)

    def test_evicted_generation_key_never_collides_with_older_cached_entry(self):
        q = api.MultiSearchQuery(query="release notes", categories=["agent"])
        key_before = api.search_cache_key(q, ["agent"], 5)
        token_before = self.fake_redis.store["memorex:search:gen:agent"]

        # Simulate Redis allkeys-lfu evicting the generation key while leaving cached entry intact.
        self.fake_redis.delete("memorex:search:gen:agent")
        self.assertNotIn("memorex:search:gen:agent", self.fake_redis.store)

        key_after = api.search_cache_key(q, ["agent"], 5)
        token_after = self.fake_redis.store["memorex:search:gen:agent"]

        self.assertNotEqual(token_before, token_after)
        self.assertNotEqual(key_before, key_after)

    def test_worker_restart_misses_stale_redis_after_delete_update_and_supersede(self):
        q = api.MultiSearchQuery(query="rotate credentials", categories=["agent"])
        db_state = {"agent": [_make_candidate(1, "agent", "old secret"), _make_candidate(2, "agent", "active note")]}
        db_calls: list[str] = []

        # Populate Redis cache via Worker 1.
        res1 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res1["cache_hit"])
        self.assertEqual([r["id"] for r in res1["results"]], [1, 2])

        # Simulated restart / peer worker hits Redis before mutation.
        _simulate_worker_restart(api)
        res2 = self._run_search_multi(q, db_state, db_calls)
        self.assertTrue(res2["cache_hit"])
        self.assertEqual(len(db_calls), 1)

        # 1) /delete mutates agent and rotates Redis token.
        conn = _SimpleConnection(_SimpleCursor(rowcount=1))

        @contextlib.contextmanager
        def fake_db():
            yield conn

        with patch.object(api, "get_db_connection", fake_db):
            api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test-token")

        db_state["agent"] = [_make_candidate(2, "agent", "active note")]
        _simulate_worker_restart(api)
        res_after_delete = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res_after_delete["cache_hit"])
        self.assertEqual([r["id"] for r in res_after_delete["results"]], [2])

        # 2) /update archives memory 2 and rotates Redis token.
        update_conn = _SimpleConnection(_SimpleCursor(rowcount=1))

        @contextlib.contextmanager
        def fake_update_db():
            yield update_conn

        with patch.object(api, "get_db_connection", fake_update_db), \
             patch.object(api, "_ensure_table"):
            api.update(
                api.MemoryUpdate(id="2", category="agent", metadata={"lifecycle_status": "archived"}),
                token="test-token",
            )

        db_state["agent"] = []
        _simulate_worker_restart(api)
        res_after_update = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res_after_update["cache_hit"])
        self.assertEqual(res_after_update["results"], [])

        # 3) /supersede across categories rotates both previous_category and category tokens.
        q_docs = api.MultiSearchQuery(query="rotate credentials", categories=["documents"])
        db_state["documents"] = [_make_candidate(10, "documents", "v1 doc")]
        self._run_search_multi(q_docs, db_state, db_calls)
        tok_agent_before = self.fake_redis.store["memorex:search:gen:agent"]
        tok_docs_before = self.fake_redis.store["memorex:search:gen:documents"]

        sup_cur = _SimpleCursor(
            rowcount=1,
            fetchone_results=[
                {"to_regclass": "memory_agent", "id": 99},
                {"to_regclass": "memory_agent", "id": 99},
                {"to_regclass": "memory_agent", "id": 99},
            ],
        )
        sup_conn = _SimpleConnection(sup_cur)

        @contextlib.contextmanager
        def fake_sup_db():
            yield sup_conn

        with patch.object(api, "get_db_connection", fake_sup_db), \
             patch.object(api, "_ensure_table"):
            api.supersede(
                api.MemorySupersede(
                    previous_id="2",
                    previous_category="agent",
                    category="documents",
                    content="v2 doc",
                ),
                token="test-token",
            )

        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:agent"], tok_agent_before)
        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:documents"], tok_docs_before)

        db_state["documents"] = [_make_candidate(99, "documents", "v2 doc")]
        _simulate_worker_restart(api)
        res_after_supersede = self._run_search_multi(q_docs, db_state, db_calls)
        self.assertFalse(res_after_supersede["cache_hit"])
        self.assertEqual([r["id"] for r in res_after_supersede["results"]], [99])

    def test_remember_delete_email_and_mail_relocate_invalidate_target_categories_only(self):
        self.fake_redis.store["memorex:search:gen:agent"] = "agent-tok-0"
        self.fake_redis.store["memorex:search:gen:emails"] = "emails-tok-0"
        self.fake_redis.store["memorex:search:gen:code"] = "code-tok-0"

        # /remember on code rotates only code.
        rem_conn = _SimpleConnection(_SimpleCursor(rowcount=1, fetchone_results=[{"id": 55}]))

        @contextlib.contextmanager
        def fake_rem_db():
            yield rem_conn

        with patch.object(api, "get_db_connection", fake_rem_db), \
             patch.object(api, "_ensure_table"):
            api.remember(api.MemoryCreate(category="code", content="new snippet"), token="test-token")

        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:code"], "code-tok-0")
        self.assertEqual(self.fake_redis.store["memorex:search:gen:agent"], "agent-tok-0")
        self.assertEqual(self.fake_redis.store["memorex:search:gen:emails"], "emails-tok-0")

        # /delete-email rotates only emails.
        del_email_conn = _SimpleConnection(
            _SimpleCursor(
                rowcount=1,
                fetchone_results=[{"to_regclass": "memory_emails"}],
                fetchall_results=[[{"id": 7}]],
            )
        )

        @contextlib.contextmanager
        def fake_del_email_db():
            yield del_email_conn

        with patch.object(api, "get_db_connection", fake_del_email_db), \
             patch.object(api, "existing_columns", return_value={"account", "message_id"}):
            api.delete_email(
                api.EmailDelete(account="acct@example.com", message_id="<m1@example.com>"),
                token="test-token",
            )

        emails_tok_1 = self.fake_redis.store["memorex:search:gen:emails"]
        self.assertNotEqual(emails_tok_1, "emails-tok-0")
        self.assertEqual(self.fake_redis.store["memorex:search:gen:agent"], "agent-tok-0")

        # /mail/relocate rotates only emails.
        reloc_cur = _SimpleCursor(
            rowcount=1,
            fetchone_results=[
                {
                    "account": "acct@example.com",
                    "message_id": "<m2@example.com>",
                    "folder": "INBOX",
                    "uid": "10",
                    "uidvalidity": "1",
                }
            ],
            fetchall_results=[[]],
        )
        reloc_conn = _SimpleConnection(reloc_cur)

        @contextlib.contextmanager
        def fake_reloc_db():
            yield reloc_conn

        with patch.object(api, "get_db_connection", fake_reloc_db), \
             patch.object(
                 api,
                 "_mail_columns",
                 return_value={"account", "message_id", "folder", "uid", "uidvalidity"},
             ):
            api.mail_relocate(
                api.MailRelocateRequest(
                    memory_id="12",
                    account="acct@example.com",
                    message_id="<m2@example.com>",
                    folder="Archive",
                    uid="20",
                    uidvalidity="1",
                ),
                token="test-token",
            )

        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:emails"], emails_tok_1)
        self.assertEqual(self.fake_redis.store["memorex:search:gen:agent"], "agent-tok-0")

    def test_cached_empty_search_bypassed_after_migrate_vectors_commits_embedding(self):
        q = api.MultiSearchQuery(query="freshly remembered fact", categories=["agent"])
        db_state = {"agent": []}
        db_calls: list[str] = []

        # While embedding_status='pending', /search-multi caches empty results.
        res1 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res1["cache_hit"])
        self.assertEqual(res1["results"], [])

        res2 = self._run_search_multi(q, db_state, db_calls)
        self.assertTrue(res2["cache_hit"])
        self.assertEqual(len(db_calls), 1)

        # embedding-worker commits embedding_status='done' for memory_agent.
        mv_conn = _SimpleConnection(_SimpleCursor(rowcount=1))
        updated = mv._update_row_embedding(
            mv_conn, "memory_agent", "[0.1,0.2]", "1700000000.0", 42, "1699999999.0", 1
        )
        self.assertTrue(updated)
        self.assertEqual(mv_conn.commit_count, 1)

        # Now the row is visible in Postgres and immediately returned (bypassing stale empty cache).
        db_state["agent"] = [_make_candidate(42, "agent", "freshly remembered fact")]
        res3 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res3["cache_hit"])
        self.assertEqual([r["id"] for r in res3["results"]], [42])

    def test_migrate_vectors_does_not_rotate_token_when_lease_not_updated(self):
        self.fake_redis.store["memorex:search:gen:agent"] = "unchanged-token"
        mv_conn = _SimpleConnection(_SimpleCursor(rowcount=0))
        updated = mv._update_row_embedding(
            mv_conn, "memory_agent", "[0.1,0.2]", "1700000000.0", 42, "stale", 1
        )
        self.assertFalse(updated)
        self.assertEqual(self.fake_redis.store["memorex:search:gen:agent"], "unchanged-token")

    def test_invalidating_emails_does_not_invalidate_agent_cache(self):
        q_agent = api.MultiSearchQuery(query="project status", categories=["agent"])
        q_emails = api.MultiSearchQuery(query="project status", categories=["emails"])
        db_state = {
            "agent": [_make_candidate(1, "agent", "agent status")],
            "emails": [_make_candidate(2, "emails", "email status")],
        }
        db_calls: list[str] = []

        self._run_search_multi(q_agent, db_state, db_calls)
        self._run_search_multi(q_emails, db_state, db_calls)
        self.assertEqual(db_calls, ["agent", "emails"])

        # Invalidate only emails (both via API helper and via embedding worker).
        api.invalidate_search_cache("emails")

        # Agent-scoped search still hits Redis without hitting Postgres.
        res_agent = self._run_search_multi(q_agent, db_state, db_calls)
        self.assertTrue(res_agent["cache_hit"])
        self.assertEqual(db_calls, ["agent", "emails"])

        # Emails-scoped search misses and queries Postgres.
        res_emails = self._run_search_multi(q_emails, db_state, db_calls)
        self.assertFalse(res_emails["cache_hit"])
        self.assertEqual(db_calls, ["agent", "emails", "emails"])

    def test_redis_error_during_token_lookup_skips_redis_reads_and_writes(self):
        q = api.MultiSearchQuery(query="incident report", categories=["agent"])
        db_state = {"agent": [_make_candidate(1, "agent", "stale entry")]}
        db_calls: list[str] = []

        # Prime Redis cache while healthy.
        self._run_search_multi(q, db_state, db_calls)
        get_count_before = len(self.fake_redis.get_calls)
        setex_count_before = len(self.fake_redis.setex_calls)

        # Simulate Redis outage during token lookup.
        self.fake_redis.fail_on.add("mget")
        db_state["agent"] = [_make_candidate(2, "agent", "fresh entry")]

        res = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res["cache_hit"])
        self.assertEqual([r["id"] for r in res["results"]], [2])
        # Redis GET and SETEX were completely skipped for this request.
        self.assertEqual(len(self.fake_redis.get_calls), get_count_before)
        self.assertEqual(len(self.fake_redis.setex_calls), setex_count_before)

    def test_redis_unset_and_migrate_vectors_redis_error_are_resilient(self):
        # 1) REDIS_URL unset (redis_client is None)
        api.redis_client = None
        mv.redis_client = None
        q = api.MultiSearchQuery(query="local fallback", categories=["agent"])
        db_state = {"agent": [_make_candidate(1, "agent", "local doc")]}
        db_calls: list[str] = []

        res1 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res1["cache_hit"])
        res2 = self._run_search_multi(q, db_state, db_calls)
        self.assertTrue(res2["cache_hit"])

        api.invalidate_search_cache("agent")
        res3 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res3["cache_hit"])

        # migrate_vectors completes cleanly with redis_client=None.
        mv_conn_no_redis = _SimpleConnection(_SimpleCursor(rowcount=1))
        self.assertTrue(
            mv._update_row_embedding(
                mv_conn_no_redis, "memory_agent", "[0.1]", "1700000000.0", 1, "1699999999.0", 1
            )
        )
        self.assertEqual(mv_conn_no_redis.commit_count, 1)
        self.assertEqual(mv_conn_no_redis.rollback_count, 0)

        # 2) migrate_vectors with failing Redis logs a warning and does NOT roll back committed DB write.
        self.fake_redis.fail_on.add("set")
        mv.redis_client = self.fake_redis
        mv_conn_fail_redis = _SimpleConnection(_SimpleCursor(rowcount=1))
        with self.assertLogs(mv.logger, level="WARNING") as logs:
            updated = mv._update_row_embedding(
                mv_conn_fail_redis, "memory_agent", "[0.1]", "1700000000.0", 2, "1699999999.0", 1
            )
        self.assertTrue(updated)
        self.assertEqual(mv_conn_fail_redis.commit_count, 1)
        self.assertEqual(mv_conn_fail_redis.rollback_count, 0)
        self.assertTrue(any("Redis search cache invalidation failed" in msg for msg in logs.output))

    def test_compose_wires_redis_url_to_both_embedding_workers_without_auth_token(self):
        compose_text = (Path(__file__).resolve().parent.parent / "compose.yml").read_text(encoding="utf-8")

        def service_block(service_name: str) -> str:
            pattern = rf"^  {re.escape(service_name)}:\n(.*?)(?=^  [a-zA-Z0-9_-]+:\n|^networks:\n|\Z)"
            match = re.search(pattern, compose_text, flags=re.MULTILINE | re.DOTALL)
            self.assertIsNotNone(match, f"Service {service_name} not found in compose.yml")
            return match.group(1)

        for svc in ("embedding-worker", "embedding-worker-remote"):
            block = service_block(svc)
            self.assertIn("REDIS_URL: ${REDIS_URL:-redis://search-cache:6379/0}", block)
            self.assertNotIn("AGENTMEMORY_TOKEN", block)

    def test_redis_client_timeout_arguments_and_env_clamping(self):
        for mod in (api, mv):
            self.assertEqual(mod.REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS, 0.25)
            self.assertEqual(mod.REDIS_SOCKET_TIMEOUT_SECONDS, 0.25)
            self.assertEqual(mod.REDIS_FAILURE_COOLDOWN_SECONDS, 10.0)

            # Empty/whitespace REDIS_URL disables Redis cleanly.
            self.assertIsNone(mod._create_redis_client(""))
            self.assertIsNone(mod._create_redis_client("   "))

            # Invalid, non-finite, or non-positive env values clamp to safe defaults.
            for bad_val in ("", "   ", "0", "-1", "-0.5", "not-a-number", "nan", "inf", "-inf"):
                with patch.dict(os.environ, {"TEST_REDIS_FLOAT_ENV": bad_val}, clear=False):
                    self.assertEqual(mod._parse_positive_float_env("TEST_REDIS_FLOAT_ENV", 0.25), 0.25)
                    self.assertEqual(mod._parse_positive_float_env("TEST_REDIS_FLOAT_ENV", 10.0), 10.0)

            with patch.dict(os.environ, {"TEST_REDIS_FLOAT_ENV": "0.75"}, clear=False):
                self.assertEqual(mod._parse_positive_float_env("TEST_REDIS_FLOAT_ENV", 0.25), 0.75)

            # Client factory passes bounded timeout kwargs and retry_on_timeout=False.
            fake_redis_mod = types.SimpleNamespace(
                Redis=types.SimpleNamespace(from_url=MagicMock(return_value="client-sentinel"))
            )
            with patch.object(mod, "redis", fake_redis_mod):
                client = mod._create_redis_client(
                    "redis://search-cache:6379/0",
                    connect_timeout=0.25,
                    socket_timeout=0.25,
                )
            self.assertEqual(client, "client-sentinel")
            fake_redis_mod.Redis.from_url.assert_called_once_with(
                "redis://search-cache:6379/0",
                decode_responses=True,
                socket_connect_timeout=0.25,
                socket_timeout=0.25,
                retry_on_timeout=False,
            )

    def test_blackhole_tcp_socket_bounds_api_and_worker_stalls_under_threshold(self):
        if api.redis is None or mv.redis is None:
            self.skipTest("redis package not installed")

        with _blackhole_tcp_server() as blackhole_url:
            api_client = api._create_redis_client(
                blackhole_url, connect_timeout=0.25, socket_timeout=0.25
            )
            mv_client = mv._create_redis_client(
                blackhole_url, connect_timeout=0.25, socket_timeout=0.25
            )
            try:
                api.redis_client = api_client
                mv.redis_client = mv_client

                # Multi-category invalidation times out on first category, activates cooldown, and breaks.
                api._reset_redis_cooldown()
                t0 = time.monotonic()
                with self.assertLogs(api.logger, level="WARNING"):
                    api.invalidate_search_cache(["agent", "emails", "code"])
                api_inv_elapsed = time.monotonic() - t0
                self.assertLess(api_inv_elapsed, 1.5)
                self.assertTrue(api._redis_in_cooldown())

                # Token lookup also bounds stall and falls back to local tokens.
                api._reset_redis_cooldown()
                t1 = time.monotonic()
                with self.assertLogs(api.logger, level="WARNING"):
                    tokens, use_redis = api._get_search_generation_tokens(["agent", "emails"])
                api_tok_elapsed = time.monotonic() - t1
                self.assertLess(api_tok_elapsed, 1.5)
                self.assertFalse(use_redis)
                self.assertEqual(tokens["mode"], "local")
                self.assertTrue(api._redis_in_cooldown())

                # Embedding worker invalidation also bounds stall and activates cooldown.
                mv._reset_redis_cooldown()
                t2 = time.monotonic()
                with self.assertLogs(mv.logger, level="WARNING"):
                    mv.invalidate_search_cache_category("agent")
                mv_elapsed = time.monotonic() - t2
                self.assertLess(mv_elapsed, 1.5)
                self.assertTrue(mv._redis_in_cooldown())
            finally:
                api_client.close()
                mv_client.close()

    def test_cooldown_short_circuits_multi_category_invalidation_and_recovers_after_expiry(self):
        # 1) API multi-category invalidation breaks after first failure and updates all local tokens.
        self.fake_redis.fail_on.add("set")
        with self.assertLogs(api.logger, level="WARNING"):
            api.invalidate_search_cache(["agent", "emails", "code"])

        # Only the first category attempted Redis SET before breaking out of the loop.
        self.assertEqual(len(self.fake_redis.set_calls), 1)
        self.assertEqual(self.fake_redis.set_calls[0][0], "memorex:search:gen:agent")
        self.assertTrue(api._redis_in_cooldown())

        # Local tokens were updated for every requested category.
        local_tokens = api._local_search_generation_tokens(["agent", "emails", "code"])["tokens"]
        self.assertNotEqual(local_tokens["agent"], "0")
        self.assertNotEqual(local_tokens["emails"], "0")
        self.assertNotEqual(local_tokens["code"], "0")

        # Subsequent calls during cooldown short-circuit without touching Redis.
        api.invalidate_search_cache(["documents", "obsidian"])
        tokens, use_redis = api._get_search_generation_tokens(["agent"])
        self.assertFalse(use_redis)
        self.assertEqual(tokens["mode"], "local")
        self.assertIsNone(api.get_cached_search("memorex:search:missing-key", use_redis=True))
        api.put_cached_search("memorex:search:local-only", {"results": []}, use_redis=True)

        self.assertEqual(len(self.fake_redis.set_calls), 1)
        self.assertEqual(len(self.fake_redis.mget_calls), 0)
        self.assertEqual(len(self.fake_redis.get_calls), 0)
        self.assertEqual(len(self.fake_redis.setex_calls), 0)

        # Once cooldown expires and Redis recovers, Redis calls resume and flush all queued dirty categories.
        self.fake_redis.fail_on.clear()
        with api.search_cache_lock:
            api.redis_cooldown_until = time.monotonic() - 1.0
        api.invalidate_search_cache(["agent", "emails"])
        # 1 initial failed SET + 5 flushed categories (agent, emails, code, documents, obsidian).
        self.assertEqual(len(self.fake_redis.set_calls), 6)
        self.assertEqual(
            {k for k, _v, _nx in self.fake_redis.set_calls[1:]},
            {
                "memorex:search:gen:agent",
                "memorex:search:gen:emails",
                "memorex:search:gen:code",
                "memorex:search:gen:documents",
                "memorex:search:gen:obsidian",
            },
        )
        self.assertEqual(api.pending_dirty_search_categories, set())

        # 2) Worker invalidation short-circuits during cooldown and flushes all queued categories after expiry.
        self.fake_redis.set_calls.clear()
        self.fake_redis.fail_on.add("set")
        with self.assertLogs(mv.logger, level="WARNING"):
            mv.invalidate_search_cache_category("agent")
        self.assertEqual(len(self.fake_redis.set_calls), 1)
        self.assertTrue(mv._redis_in_cooldown())
        self.assertEqual(mv.pending_dirty_search_categories, {"agent"})

        mv.invalidate_search_cache_category("emails")
        self.assertEqual(len(self.fake_redis.set_calls), 1)
        self.assertEqual(mv.pending_dirty_search_categories, {"agent", "emails"})

        self.fake_redis.fail_on.clear()
        with mv._redis_cooldown_lock:
            mv.redis_cooldown_until = time.monotonic() - 1.0
        mv.invalidate_search_cache_category("emails")
        # 1 initial failed SET + 2 flushed categories (emails, agent).
        self.assertEqual(len(self.fake_redis.set_calls), 3)
        self.assertEqual(
            {k for k, _v, _nx in self.fake_redis.set_calls[1:]},
            {"memorex:search:gen:agent", "memorex:search:gen:emails"},
        )
        self.assertEqual(mv.pending_dirty_search_categories, set())

    def test_process_row_releases_db_lock_before_cache_invalidation(self):
        invalidation_started = threading.Event()
        allow_invalidation_finish = threading.Event()
        invalidated_categories: list[str] = []

        def blocking_invalidate(category: str) -> None:
            invalidated_categories.append(category)
            invalidation_started.set()
            allow_invalidation_finish.wait(timeout=2.0)

        async def _scenario():
            db_lock = asyncio.Lock()
            conn = _SimpleConnection(_SimpleCursor(rowcount=1))
            row = {
                "id": 77,
                "document": "hello world",
                "embedding_started_at": "1699999999.0",
                "embedding_attempts": 1,
            }

            with patch.object(mv, "get_embedding", return_value=[0.1, 0.2]), \
                 patch.object(mv, "invalidate_search_cache_category", side_effect=blocking_invalidate):
                task = asyncio.create_task(
                    mv.process_row(None, "memory_agent", row, conn, db_lock)
                )

                # Wait until DB update finished and invalidation has started in thread pool.
                deadline = time.monotonic() + 2.0
                while not invalidation_started.is_set():
                    if time.monotonic() > deadline:
                        self.fail("Timed out waiting for cache invalidation to start")
                    await asyncio.sleep(0.01)

                # db_lock MUST already be unlocked while Redis invalidation is blocked.
                acquired_while_invalidating = False
                try:
                    await asyncio.wait_for(db_lock.acquire(), timeout=0.5)
                    acquired_while_invalidating = True
                finally:
                    if acquired_while_invalidating:
                        db_lock.release()

                allow_invalidation_finish.set()
                updated = await task

            self.assertTrue(acquired_while_invalidating)
            self.assertTrue(updated)
            self.assertEqual(conn.commit_count, 1)
            self.assertEqual(invalidated_categories, ["agent"])

        asyncio.run(_scenario())

    def test_process_row_skips_cache_invalidation_when_lease_not_updated(self):
        async def _scenario():
            db_lock = asyncio.Lock()
            conn = _SimpleConnection(_SimpleCursor(rowcount=0))
            row = {
                "id": 78,
                "document": "stale lease doc",
                "embedding_started_at": "1699999999.0",
                "embedding_attempts": 1,
            }
            with patch.object(mv, "get_embedding", return_value=[0.1, 0.2]), \
                 patch.object(mv, "invalidate_search_cache_category") as mock_invalidate:
                updated = await mv.process_row(None, "memory_agent", row, conn, db_lock)
            self.assertFalse(updated)
            mock_invalidate.assert_not_called()

        asyncio.run(_scenario())

    def test_single_category_cooldown_write_flushes_on_recovery_without_extra_normal_round_trips(self):
        q = api.MultiSearchQuery(query="rotate credentials", categories=["agent"])
        db_state = {"agent": [_make_candidate(1, "agent", "old secret"), _make_candidate(2, "agent", "active note")]}
        db_calls: list[str] = []

        # Populate and verify Redis cache hit.
        res1 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res1["cache_hit"])
        res2 = self._run_search_multi(q, db_state, db_calls)
        self.assertTrue(res2["cache_hit"])
        token_before = self.fake_redis.store["memorex:search:gen:agent"]

        # Enter cooldown and perform a single-category /delete.
        api._mark_redis_failure()
        set_calls_before_delete = len(self.fake_redis.set_calls)
        conn = _SimpleConnection(_SimpleCursor(rowcount=1))

        @contextlib.contextmanager
        def fake_db():
            yield conn

        with patch.object(api, "get_db_connection", fake_db):
            api.delete_item(api.MemoryDelete(id="1", category="agent"), token="test-token")

        self.assertEqual(len(self.fake_redis.set_calls), set_calls_before_delete)
        self.assertEqual(self.fake_redis.store["memorex:search:gen:agent"], token_before)
        self.assertEqual(api.pending_dirty_search_categories, {"agent"})

        # Cooldown expires; search must flush dirty token before MGET and miss stale Redis entry.
        db_state["agent"] = [_make_candidate(2, "agent", "active note")]
        with api.search_cache_lock:
            api.redis_cooldown_until = time.monotonic() - 1.0

        res3 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res3["cache_hit"])
        self.assertEqual([r["id"] for r in res3["results"]], [2])
        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:agent"], token_before)
        self.assertEqual(api.pending_dirty_search_categories, set())

        # Subsequent normal search hits Redis with zero extra SET round trips.
        set_calls_after_recovery = len(self.fake_redis.set_calls)
        res4 = self._run_search_multi(q, db_state, db_calls)
        self.assertTrue(res4["cache_hit"])
        self.assertEqual(len(self.fake_redis.set_calls), set_calls_after_recovery)

    def test_multi_category_set_error_queues_remaining_categories_and_flushes_on_recovery(self):
        q_agent = api.MultiSearchQuery(query="policy doc", categories=["agent"])
        q_docs = api.MultiSearchQuery(query="policy doc", categories=["documents"])
        db_state = {
            "agent": [_make_candidate(1, "agent", "v1 agent")],
            "documents": [_make_candidate(10, "documents", "v1 doc")],
        }
        db_calls: list[str] = []

        self._run_search_multi(q_agent, db_state, db_calls)
        self._run_search_multi(q_docs, db_state, db_calls)
        tok_agent_before = self.fake_redis.store["memorex:search:gen:agent"]
        tok_docs_before = self.fake_redis.store["memorex:search:gen:documents"]

        # Fail Redis SET on the first write of a multi-category invalidation.
        self.fake_redis.fail_on.add("set")
        with self.assertLogs(api.logger, level="WARNING"):
            api.invalidate_search_cache(["agent", "documents"])

        self.assertTrue(api._redis_in_cooldown())
        self.assertEqual(api.pending_dirty_search_categories, {"agent", "documents"})
        self.assertEqual(self.fake_redis.store["memorex:search:gen:agent"], tok_agent_before)
        self.assertEqual(self.fake_redis.store["memorex:search:gen:documents"], tok_docs_before)

        # Recover Redis and expire cooldown; searching documents must flush BOTH agent and documents.
        self.fake_redis.fail_on.clear()
        with api.search_cache_lock:
            api.redis_cooldown_until = time.monotonic() - 1.0
        db_state["agent"] = []
        db_state["documents"] = [_make_candidate(99, "documents", "v2 doc")]

        res_docs = self._run_search_multi(q_docs, db_state, db_calls)
        self.assertFalse(res_docs["cache_hit"])
        self.assertEqual([r["id"] for r in res_docs["results"]], [99])
        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:agent"], tok_agent_before)
        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:documents"], tok_docs_before)
        self.assertEqual(api.pending_dirty_search_categories, set())

        res_agent = self._run_search_multi(q_agent, db_state, db_calls)
        self.assertFalse(res_agent["cache_hit"])
        self.assertEqual(res_agent["results"], [])

    def test_failed_recovery_flush_keeps_unflushed_categories_queued_and_forces_local_fallback(self):
        # Queue 3 categories during cooldown.
        api._mark_redis_failure()
        api.invalidate_search_cache(["agent", "code", "emails"])
        self.assertEqual(api.pending_dirty_search_categories, {"agent", "code", "emails"})

        # Expire cooldown, but make Redis fail on the 2nd SET ("code") after succeeding on "agent".
        with api.search_cache_lock:
            api.redis_cooldown_until = time.monotonic() - 1.0

        orig_set = self.fake_redis.set

        def fail_on_code(key: str, value: str, nx: bool = False):
            if key == "memorex:search:gen:code":
                raise RuntimeError("Redis SET failed mid-recovery")
            return orig_set(key, value, nx=nx)

        mget_before = len(self.fake_redis.mget_calls)
        with patch.object(self.fake_redis, "set", side_effect=fail_on_code), \
             self.assertLogs(api.logger, level="WARNING"):
            tokens, use_redis = api._get_search_generation_tokens(["agent", "emails"])

        self.assertFalse(use_redis)
        self.assertEqual(tokens["mode"], "local")
        self.assertTrue(api._redis_in_cooldown())
        # MGET was not attempted because recovery flush failed.
        self.assertEqual(len(self.fake_redis.mget_calls), mget_before)
        # "agent" succeeded and was removed; "code" and "emails" remain queued.
        self.assertEqual(api.pending_dirty_search_categories, {"code", "emails"})
        self.assertIn("memorex:search:gen:agent", self.fake_redis.store)
        self.assertNotIn("memorex:search:gen:code", self.fake_redis.store)
        self.assertNotIn("memorex:search:gen:emails", self.fake_redis.store)

        # Once cooldown expires again and Redis accepts writes, remaining categories flush and Redis resumes.
        with api.search_cache_lock:
            api.redis_cooldown_until = time.monotonic() - 1.0
        tokens_recovered, use_redis_recovered = api._get_search_generation_tokens(["agent", "emails"])
        self.assertTrue(use_redis_recovered)
        self.assertEqual(tokens_recovered["mode"], "redis")
        self.assertEqual(api.pending_dirty_search_categories, set())
        self.assertIn("memorex:search:gen:code", self.fake_redis.store)
        self.assertIn("memorex:search:gen:emails", self.fake_redis.store)

    def test_worker_flushes_pending_dirty_categories_at_cycle_end_with_bounded_sleep_when_idle(self):
        q = api.MultiSearchQuery(query="freshly embedded fact", categories=["agent"])
        db_state = {"agent": []}
        db_calls: list[str] = []

        # Populate empty search result in Redis while row is pending embedding.
        res1 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res1["cache_hit"])
        res2 = self._run_search_multi(q, db_state, db_calls)
        self.assertTrue(res2["cache_hit"])
        token_before = self.fake_redis.store["memorex:search:gen:agent"]

        # Worker finishes embedding during Redis cooldown; category is queued as dirty.
        mv._mark_redis_failure()
        mv_conn = _SimpleConnection(_SimpleCursor(rowcount=1))
        updated = mv._update_row_embedding(
            mv_conn, "memory_agent", "[0.1,0.2]", "1700000000.0", 42, "1699999999.0", 1
        )
        self.assertTrue(updated)
        self.assertEqual(mv.pending_dirty_search_categories, {"agent"})
        self.assertEqual(self.fake_redis.store["memorex:search:gen:agent"], token_before)

        # Run worker main() loop with zero remaining rows to embed across 2 idle cycles.
        sleep_durations: list[float] = []

        class _StopWorkerLoop(BaseException):
            pass

        async def fake_connect():
            return _SimpleConnection(_SimpleCursor(rowcount=0))

        async def fake_migrate_table(category, conn=None):
            return 0

        async def fake_save_status(payload):
            return None

        async def fake_sleep(seconds):
            sleep_durations.append(seconds)
            if len(sleep_durations) == 1:
                # Simulate cooldown expiring during the short sleep.
                with mv._redis_cooldown_lock:
                    mv.redis_cooldown_until = time.monotonic() - 1.0
            else:
                raise _StopWorkerLoop()

        async def _run_worker():
            with patch.object(mv, "connect_db_with_retry", side_effect=fake_connect), \
                 patch.object(mv, "migrate_table", side_effect=fake_migrate_table), \
                 patch.object(mv, "_check_remaining_work", return_value=(False, False, 0)), \
                 patch.object(mv, "save_status_async", side_effect=fake_save_status), \
                 patch.object(mv.asyncio, "sleep", side_effect=fake_sleep):
                with self.assertRaises(_StopWorkerLoop):
                    await mv.main()

        asyncio.run(_run_worker())

        # Cycle 1 slept bounded by REDIS_FAILURE_COOLDOWN_SECONDS; Cycle 2 flushed dirty category and slept 60s.
        self.assertEqual(sleep_durations, [mv.REDIS_FAILURE_COOLDOWN_SECONDS, 60.0])
        self.assertEqual(mv.pending_dirty_search_categories, set())
        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:agent"], token_before)

        # /search-multi now misses the stale empty Redis cache and returns the newly embedded row.
        db_state["agent"] = [_make_candidate(42, "agent", "freshly embedded fact")]
        res3 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res3["cache_hit"])
        self.assertEqual([r["id"] for r in res3["results"]], [42])

    def test_pending_dirty_categories_bounded_to_valid_category_names(self):
        api._mark_redis_failure()
        api.invalidate_search_cache(["agent", "not_allowed_cat", "bad!cat", "../etc", ""])
        self.assertEqual(api.pending_dirty_search_categories, {"agent"})

        mv._mark_redis_failure()
        mv.invalidate_search_cache_category("agent")
        mv.invalidate_search_cache_category("bad!cat")
        mv.invalidate_search_cache_category("../etc")
        mv.invalidate_search_cache_category("")
        self.assertEqual(mv.pending_dirty_search_categories, {"agent"})

    def test_concurrent_failure_after_recovery_flush_before_mget_rejects_stale_tokens(self):
        q = api.MultiSearchQuery(query="concurrent recovery", categories=["agent"])
        db_state = {"agent": [_make_candidate(1, "agent", "old secret")]}
        db_calls: list[str] = []

        # Populate Redis cache and verify cache hit.
        res1 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res1["cache_hit"])
        res2 = self._run_search_multi(q, db_state, db_calls)
        self.assertTrue(res2["cache_hit"])
        token_before = self.fake_redis.store["memorex:search:gen:agent"]

        # Queue an unrelated dirty category during cooldown, then expire cooldown.
        api._mark_redis_failure()
        api.invalidate_search_cache(["code"])
        self.assertEqual(api.pending_dirty_search_categories, {"code"})
        with api.search_cache_lock:
            api.redis_cooldown_until = time.monotonic() - 1.0

        db_state["agent"] = [_make_candidate(2, "agent", "fresh value")]

        flush_completed = threading.Event()
        writer_failed = threading.Event()
        writer_errors: list[BaseException] = []

        orig_flush = api._flush_pending_dirty_search_categories
        orig_set = self.fake_redis.set

        def fail_agent_set(key: str, value: str, nx: bool = False):
            if key == "memorex:search:gen:agent":
                raise RuntimeError("Redis SET failed concurrently")
            return orig_set(key, value, nx=nx)

        def wrapped_flush(extra_categories=None):
            result = orig_flush(extra_categories)
            if extra_categories is None:
                flush_completed.set()
                self.assertTrue(writer_failed.wait(timeout=5.0))
            return result

        def writer():
            try:
                if not flush_completed.wait(timeout=5.0):
                    raise TimeoutError("Timed out waiting for recovery flush")
                with self.assertLogs(api.logger, level="WARNING"):
                    api.invalidate_search_cache(["agent"])
            except BaseException as exc:
                writer_errors.append(exc)
            finally:
                writer_failed.set()

        mget_before = len(self.fake_redis.mget_calls)
        writer_thread = threading.Thread(target=writer)
        writer_thread.start()
        try:
            with patch.object(self.fake_redis, "set", side_effect=fail_agent_set), \
                 patch.object(api, "_flush_pending_dirty_search_categories", side_effect=wrapped_flush):
                res3 = self._run_search_multi(q, db_state, db_calls)
        finally:
            writer_thread.join(timeout=5.0)

        self.assertEqual(writer_errors, [])
        self.assertFalse(writer_thread.is_alive())
        # Pre-MGET recheck caught cooldown + pending dirty category and skipped MGET entirely.
        self.assertEqual(len(self.fake_redis.mget_calls), mget_before)
        self.assertFalse(res3["cache_hit"])
        self.assertEqual([r["id"] for r in res3["results"]], [2])
        self.assertTrue(api._redis_in_cooldown())
        self.assertEqual(api.pending_dirty_search_categories, {"agent"})
        self.assertEqual(self.fake_redis.store["memorex:search:gen:agent"], token_before)

    def test_concurrent_failure_during_mget_rejects_stale_tokens_even_after_flush(self):
        q = api.MultiSearchQuery(query="in-flight mget race", categories=["agent"])
        db_state = {"agent": [_make_candidate(1, "agent", "old secret")]}
        db_calls: list[str] = []

        # Populate Redis cache and verify cache hit.
        res1 = self._run_search_multi(q, db_state, db_calls)
        self.assertFalse(res1["cache_hit"])
        res2 = self._run_search_multi(q, db_state, db_calls)
        self.assertTrue(res2["cache_hit"])
        token_before = self.fake_redis.store["memorex:search:gen:agent"]

        mget_read_stale = threading.Event()
        writer_done = threading.Event()
        writer_errors: list[BaseException] = []

        orig_mget = self.fake_redis.mget
        orig_set = self.fake_redis.set
        fail_next_agent_set = {"armed": True}

        def fail_once_on_agent(key: str, value: str, nx: bool = False):
            if key == "memorex:search:gen:agent" and fail_next_agent_set["armed"]:
                fail_next_agent_set["armed"] = False
                raise RuntimeError("Redis SET failed during MGET")
            return orig_set(key, value, nx=nx)

        def paused_mget(keys):
            raw_values = orig_mget(keys)
            mget_read_stale.set()
            self.assertTrue(writer_done.wait(timeout=5.0))
            return raw_values

        def writer():
            try:
                if not mget_read_stale.wait(timeout=5.0):
                    raise TimeoutError("Timed out waiting for MGET to read stale token")
                with self.assertLogs(api.logger, level="WARNING"):
                    api.invalidate_search_cache(["agent"])
                # Even if cooldown expires and another recovery flushes "agent" before MGET returns,
                # the in-flight reader holding the pre-failure token must still reject it.
                with api.search_cache_lock:
                    api.redis_cooldown_until = time.monotonic() - 1.0
                self.assertTrue(api._flush_pending_dirty_search_categories())
            except BaseException as exc:
                writer_errors.append(exc)
            finally:
                writer_done.set()

        writer_thread = threading.Thread(target=writer)
        writer_thread.start()
        try:
            with patch.object(self.fake_redis, "set", side_effect=fail_once_on_agent), \
                 patch.object(self.fake_redis, "mget", side_effect=paused_mget):
                tokens, use_redis = api._get_search_generation_tokens(["agent"])
        finally:
            writer_thread.join(timeout=5.0)

        self.assertEqual(writer_errors, [])
        self.assertFalse(writer_thread.is_alive())
        self.assertFalse(use_redis)
        self.assertEqual(tokens["mode"], "local")
        self.assertNotEqual(self.fake_redis.store["memorex:search:gen:agent"], token_before)
        self.assertEqual(api.pending_dirty_search_categories, set())

    def test_scoped_l1_invalidation_preserves_unaffected_hits_in_local_and_redis_modes(self):
        for mode in ("local", "redis"):
            with self.subTest(mode=mode):
                _simulate_worker_restart(api)
                if mode == "local":
                    api.redis_client = None
                else:
                    self.fake_redis = FakeRedis()
                    api.redis_client = self.fake_redis

                q_agent = api.MultiSearchQuery(query="architecture notes", categories=["agent"])
                q_code = api.MultiSearchQuery(query="parser refactor", categories=["code"])
                q_emails = api.MultiSearchQuery(query="weekly digest", categories=["emails"])
                q_multi_overlap = api.MultiSearchQuery(query="release thread", categories=["agent", "emails"])
                q_multi_unaffected = api.MultiSearchQuery(query="design docs", categories=["agent", "code"])
                db_state = {
                    "agent": [_make_candidate(1, "agent", "agent doc")],
                    "code": [_make_candidate(2, "code", "code doc")],
                    "emails": [_make_candidate(3, "emails", "email doc")],
                }
                db_calls: list[str] = []

                for q in (q_agent, q_code, q_emails, q_multi_overlap, q_multi_unaffected):
                    res = self._run_search_multi(q, db_state, db_calls)
                    self.assertFalse(res["cache_hit"])

                self.assertEqual(len(api.search_cache), 5)

                # Invalidate only "emails": emails and [agent, emails] must be evicted immediately,
                # while agent, code, and [agent, code] remain in L1.
                api.invalidate_search_cache("emails")
                self.assertEqual(len(api.search_cache), 3)

                if mode == "redis":
                    self.fake_redis.get_calls.clear()
                db_calls_before = len(db_calls)

                # Unaffected queries hit L1 directly with zero Redis GET calls and zero DB calls.
                for q in (q_agent, q_code, q_multi_unaffected):
                    res = self._run_search_multi(q, db_state, db_calls)
                    self.assertTrue(res["cache_hit"])

                self.assertEqual(len(db_calls), db_calls_before)
                if mode == "redis":
                    self.assertEqual(self.fake_redis.get_calls, [])

                # Affected single-category and overlapping multi-category queries miss and re-query DB.
                res_emails = self._run_search_multi(q_emails, db_state, db_calls)
                self.assertFalse(res_emails["cache_hit"])
                res_overlap = self._run_search_multi(q_multi_overlap, db_state, db_calls)
                self.assertFalse(res_overlap["cache_hit"])

                # Global invalidation (categories=None) clears all L1 entries.
                api.invalidate_search_cache()
                self.assertEqual(len(api.search_cache), 0)

    def test_scoped_l1_invalidation_handles_empty_categories_and_untagged_entries(self):
        api.put_cached_search("k-agent", {"results": [1]}, use_redis=False, categories=["agent"])
        api.put_cached_search("k-emails", {"results": [2]}, use_redis=False, categories=["emails"])
        api.put_cached_search("k-untagged", {"results": [3]}, use_redis=False)

        # Empty or blank category inputs must not evict any L1 entries.
        api.invalidate_search_cache([])
        api.invalidate_search_cache(["", "   "])
        self.assertEqual(set(api.search_cache.keys()), {"k-agent", "k-emails", "k-untagged"})

        # Category-scoped invalidation evicts only matching tagged entries and leaves untagged entries untouched.
        api.invalidate_search_cache("emails")
        self.assertEqual(set(api.search_cache.keys()), {"k-agent", "k-untagged"})

        # Global invalidation clears everything including untagged entries.
        api.invalidate_search_cache(None)
        self.assertEqual(api.search_cache, {})

    def test_l1_cache_prunes_expired_entries_on_get_and_before_capacity_eviction(self):
        now = 1_000_000.0
        ttl = api.SEARCH_RESULT_CACHE_TTL_SECONDS

        with patch.object(api.time, "time", return_value=now):
            api.put_cached_search("k-expiring", {"results": ["old"]}, use_redis=False, categories=["agent"])

        # Reading an expired entry removes it from L1 and returns None.
        with patch.object(api.time, "time", return_value=now + ttl + 1.0):
            self.assertIsNone(api.get_cached_search("k-expiring", use_redis=False))
            self.assertNotIn("k-expiring", api.search_cache)

        # Before evicting the oldest live entry at capacity, put_cached_search prunes expired entries first.
        with patch.object(api, "SEARCH_RESULT_CACHE_MAX_ITEMS", 2):
            with patch.object(api.time, "time", return_value=now):
                api.put_cached_search("k-expired", {"results": ["stale"]}, use_redis=False, categories=["agent"])
            with patch.object(api.time, "time", return_value=now + ttl):
                api.put_cached_search("k-live", {"results": ["fresh"]}, use_redis=False, categories=["code"])
            with patch.object(api.time, "time", return_value=now + ttl + 5.0):
                api.put_cached_search("k-new", {"results": ["newest"]}, use_redis=False, categories=["documents"])

            self.assertNotIn("k-expired", api.search_cache)
            self.assertIn("k-live", api.search_cache)
            self.assertIn("k-new", api.search_cache)

    def test_migrate_table_coalesces_redis_invalidation_to_once_per_batch_and_skips_when_zero_updated(self):
        claimed_rows = [
            {
                "id": i,
                "document": f"doc {i}",
                "embedding_source_text": None,
                "embedding_started_at": "1699999999.0",
                "embedding_attempts": 1,
            }
            for i in range(1, 101)
        ]

        class _BatchCursor:
            def __init__(self, update_rowcount: int):
                self._update_rowcount = update_rowcount
                self.rowcount = 1
                self._result = None

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def execute(self, query, params=None):
                if "to_regclass" in query:
                    self._result = {"to_regclass": "memory_agent"}
                    self.rowcount = 1
                elif "information_schema.columns" in query and "column_name=%s" in query:
                    self._result = None
                    self.rowcount = 0
                elif "information_schema.columns" in query:
                    self._result = [{"column_name": c} for c in mv.INTERNAL_CONTROL_COLUMNS]
                    self.rowcount = len(self._result)
                elif "SELECT COUNT(*) as count" in query:
                    self._result = {"count": len(claimed_rows)}
                    self.rowcount = 1
                elif "WITH claimed AS" in query:
                    self._result = list(claimed_rows)
                    self.rowcount = len(claimed_rows)
                elif "FROM unnest(" in query and "SET embedding = v.embedding" in query:
                    self._result = None
                    batch_len = len(params[2]) if params and isinstance(params[2], (list, tuple)) else 1
                    self.rowcount = batch_len * self._update_rowcount
                elif "SET embedding = %s" in query:
                    self._result = None
                    self.rowcount = self._update_rowcount
                else:
                    self._result = None
                    self.rowcount = 1

            def fetchone(self):
                if isinstance(self._result, list):
                    return self._result[0] if self._result else None
                return self._result

            def fetchall(self):
                return list(self._result) if isinstance(self._result, list) else []

        class _BatchConnection:
            def __init__(self, update_rowcount: int):
                self._update_rowcount = update_rowcount
                self.closed = 0
                self.commit_count = 0

            def cursor(self):
                return _BatchCursor(self._update_rowcount)

            def commit(self):
                self.commit_count += 1

            def rollback(self):
                pass

            def close(self):
                self.closed = 1

        async def _fake_embed(session, text):
            return [0.1, 0.2]

        async def _run_batch(update_rowcount: int):
            mv._clear_table_schema_cache()
            conn = _BatchConnection(update_rowcount)

            async def _fake_connect():
                return conn

            class _DummySession:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, exc_type, exc, tb):
                    return False

            with patch.object(mv, "CONCURRENCY", 4), \
                 patch.object(mv, "COMMIT_BATCH_SIZE", 50), \
                 patch.object(mv, "connect_db_with_retry", side_effect=_fake_connect), \
                 patch.object(mv, "get_embedding", side_effect=_fake_embed), \
                 patch.object(mv, "save_status", side_effect=lambda s: None), \
                 patch.object(mv.aiohttp, "ClientSession", return_value=_DummySession()):
                processed = await mv.migrate_table("agent")
            return processed, conn

        # 1) 100 updated rows -> 2 embedding commits (+2 setup commits) and exactly 1 Redis SET.
        self.fake_redis.set_calls.clear()
        processed_ok, conn_ok = asyncio.run(_run_batch(update_rowcount=1))
        self.assertEqual(processed_ok, 100)
        self.assertEqual(conn_ok.commit_count, 4)
        self.assertEqual(len(self.fake_redis.set_calls), 1)
        self.assertEqual(self.fake_redis.set_calls[0][0], "memorex:search:gen:agent")

        # 2) All 100 CAS checks fail (rowcount=0) -> 0 committed rows and 0 Redis SET calls.
        self.fake_redis.set_calls.clear()
        processed_zero, conn_zero = asyncio.run(_run_batch(update_rowcount=0))
        self.assertEqual(processed_zero, 0)
        self.assertEqual(conn_zero.commit_count, 4)
        self.assertEqual(self.fake_redis.set_calls, [])

    def test_search_cache_key_isolates_document_max_chars(self):
        q_full = api.MultiSearchQuery(query="cache isolation", categories=["agent"])
        q_short = api.MultiSearchQuery(query="cache isolation", categories=["agent"], document_max_chars=260)
        q_compact = api.MultiSearchQuery(query="cache isolation", categories=["agent"], document_max_chars=1024)
        q_compact_same = api.MultiSearchQuery(query="cache isolation", categories=["agent"], document_max_chars=1024)

        tokens = {"mode": "local", "tokens": {"agent": "tok-1"}}
        k_full = api.search_cache_key(q_full, ["agent"], 10, generation_tokens=tokens)
        k_short = api.search_cache_key(q_short, ["agent"], 10, generation_tokens=tokens)
        k_compact = api.search_cache_key(q_compact, ["agent"], 10, generation_tokens=tokens)
        k_compact_same = api.search_cache_key(q_compact_same, ["agent"], 10, generation_tokens=tokens)

        self.assertEqual(len({k_full, k_short, k_compact}), 3)
        self.assertEqual(k_compact, k_compact_same)

        long_doc = "Z" * 2000
        db_state = {"agent": [_make_candidate(1, "agent", long_doc)]}
        db_calls: list[str] = []

        def fake_hydrate(items, document_max_chars=None):
            out = []
            for item in items:
                row = dict(item)
                row["document"] = long_doc[:document_max_chars] if document_max_chars is not None else long_doc
                row["metadata"] = {}
                out.append(row)
            return out

        def run_with_hydrate(query_obj):
            def fake_search_category_parallel(category, *args, **kwargs):
                db_calls.append(category)
                return [dict(item) for item in db_state.get(category, [])]

            with patch.object(api, "get_cached_embedding", return_value=[0.1, 0.2, 0.3]), \
                 patch.object(api, "search_category_parallel", side_effect=fake_search_category_parallel), \
                 patch.object(api, "hydrate_candidates", side_effect=fake_hydrate), \
                 patch.object(api, "rerank_candidates", side_effect=lambda q, items, limit, **kw: items[:limit]):
                return api.search_multi(query_obj, token="test-token")

        res_short = run_with_hydrate(q_short)
        self.assertFalse(res_short["cache_hit"])
        self.assertEqual(len(res_short["results"][0]["document"]), 260)

        res_full = run_with_hydrate(q_full)
        self.assertFalse(res_full["cache_hit"])
        self.assertEqual(len(res_full["results"][0]["document"]), 2000)

        res_short_cached = run_with_hydrate(q_short)
        self.assertTrue(res_short_cached["cache_hit"])
        self.assertEqual(len(res_short_cached["results"][0]["document"]), 260)


if __name__ == "__main__":
    unittest.main()
