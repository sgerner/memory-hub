"""The enrichment provider chosen in the dashboard.

The dashboard writes the choice to enrichment-provider.json. It is either an API
key for a provider listed on models.dev or a ChatGPT subscription, which runs
through OpenAI's Codex app-server. Without that file the worker keeps using the
providers set in its environment.
"""
import asyncio
import json
import logging
import os
import time
import uuid

import aiohttp

logger = logging.getLogger(__name__)

SETTINGS_DIR = os.path.dirname(os.getenv("SECRETS_PATH", "/app/shared-settings/secrets.json"))
CONNECTION_PATH = os.path.join(SETTINGS_DIR, "enrichment-provider.json")
REQUEST_PATH = os.path.join(SETTINGS_DIR, "enrichment-request.json")
STATUS_PATH = os.getenv("CONNECTION_STATUS_PATH", "/app/status/enrichment-connection.json")
# Set only on the worker that has Codex installed. It also answers dashboard requests.
CODEX_HOME = os.getenv("CODEX_HOME", "")
CODEX_USER_ID = 10001

USER_AGENT = "memory-enricher/1.0"
REQUEST_TIMEOUT_SECONDS = 120
LOGIN_TIMEOUT_SECONDS = 15 * 60
REQUEST_MAX_AGE_SECONDS = 120
MAX_CONCURRENCY = {"api_key": 8, "chatgpt": 3}
MAX_RECORD_FAILURES = 3

# Notes are untrusted text, so Codex gets no shell, browser, plugins or sub-agents.
CODEX_CONFIG = """cli_auth_credentials_store = "file"
forced_login_method = "chatgpt"
approval_policy = "never"
sandbox_mode = "read-only"
web_search = "disabled"
include_environment_context = false
include_permissions_instructions = false
include_apps_instructions = false
project_doc_max_bytes = 0

[analytics]
enabled = false

[history]
persistence = "none"

[agents]
enabled = false

[features]
""" + "".join(
    f"{name} = false\n"
    for name in (
        "shell_tool", "unified_exec", "shell_snapshot", "view_image", "image_generation", "sleep_tool",
        "browser_use", "browser_use_external", "in_app_browser", "computer_use", "code_mode_host",
        "apps", "plugins", "remote_plugin", "hooks", "goals", "tool_suggest", "multi_agent_v2",
        "skill_mcp_dependency_install", "workspace_dependencies", "model_catalog_in_context", "model_catalog_lookup",
    )
)


class ProviderError(Exception):
    """A failed call. `retry_after` is the provider's own wait; `record` blames the note, not the provider."""

    def __init__(self, message, retry_after=None, record=False, rejected=False):
        super().__init__(message)
        self.retry_after = retry_after
        self.record = record
        self.rejected = rejected


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        # Parse errors can quote the file, which holds an API key.
        logger.error("Could not read %s: %s", path, type(exc).__name__)
        return {}


def load_connection():
    connection = _read_json(CONNECTION_PATH)
    required = {"api_key": ("api_key", "base_url", "protocol", "model"), "chatgpt": ("model",)}.get(connection.get("type"))
    if not required or not all(connection.get(key) for key in required):
        return None
    return connection


def describe(connection):
    return f"{connection.get('provider') or connection['type']}:{connection['model']}"


class Pause:
    """Waits longer after each failure in a row, so an outage or a spent quota is not hammered."""

    def __init__(self):
        self.connection = None
        self.generation = 0
        self.reset()

    def reset(self):
        self.generation += 1
        self.until = 0.0
        self.error = ""
        self.failures = 0
        self.record_failures = {}

    def use(self, connection):
        if connection != self.connection:
            self.connection = connection
            self.reset()

    def active(self):
        return self.until > time.time()

    def succeeded(self, generation):
        """Clear the pause, unless something failed or the provider changed since the request started."""
        if generation == self.generation:
            self.until, self.error, self.failures = 0.0, "", 0

    def failed(self, error, record_key):
        if error.record:
            # Keep skips in memory (leaving needs_enrichment=true in Postgres) so provider/model
            # switches automatically retry via Pause.use(). Tradeoff: embedding-worker's
            # enrichment_filter_sql keeps skipped rows out of vector indexing until a provider
            # succeeds, and worker restarts retry each poison row up to MAX_RECORD_FAILURES times.
            self.record_failures[record_key] = self.record_failures.get(record_key, 0) + 1
            return
        self.generation += 1
        self.error = str(error)
        # Calls run side by side, so one outage fails several of them at once.
        if self.active():
            return
        self.failures += 1
        wait = min(900, 30 * 2 ** (self.failures - 1))
        self.until = time.time() + max(wait, min(error.retry_after or 0, 6 * 3600))

    def gave_up_on(self, record_key):
        return self.record_failures.get(record_key, 0) >= MAX_RECORD_FAILURES


def _request(connection, system, user):
    model, effort = connection["model"], connection.get("effort")
    headers = {"Authorization": f"Bearer {connection['api_key']}", "User-Agent": USER_AGENT}
    messages = [{"role": "user", "content": user}]
    if connection["protocol"] == "anthropic":
        headers = {"x-api-key": connection["api_key"], "anthropic-version": "2023-06-01", "User-Agent": USER_AGENT}
        path, payload = "/messages", {"model": model, "max_tokens": 8192, "system": system, "messages": messages}
        if effort:
            payload |= {"thinking": {"type": "disabled"}} if effort == "none" else {"output_config": {"effort": effort}}
    elif connection["protocol"] == "responses":
        path, payload = "/responses", {"model": model, "instructions": system, "input": user, "store": False}
        if effort:
            payload["reasoning"] = {"effort": effort}
    else:
        path, payload = "/chat/completions", {"model": model, "messages": [{"role": "system", "content": system}, *messages]}
        if effort:
            payload["reasoning_effort"] = effort
    return connection["base_url"].rstrip("/") + path, {**headers, **opencode_headers(connection["base_url"])}, payload


def opencode_headers(base_url):
    """OpenCode rejects requests that do not name the conversation they belong to."""
    if not base_url.startswith("https://opencode.ai/"):
        return {}
    return {"User-Agent": USER_AGENT, "x-opencode-session": str(uuid.uuid4())}


def _response_text(protocol, data):
    if protocol == "anthropic":
        parts = data.get("content") or []
    elif protocol == "responses":
        parts = [part for item in data.get("output") or [] for part in item.get("content") or []]
    else:
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        parts = content if isinstance(content, list) else [{"text": content}]
    return "".join(part.get("text") or "" for part in parts if isinstance(part, dict)).strip()


def _error_message(body, api_key):
    try:
        error = json.loads(body)
        error = error[0] if isinstance(error, list) and error else error
        error = error.get("error", error)
        message = error.get("message") or error.get("detail") if isinstance(error, dict) else error
    except (ValueError, AttributeError):
        message = body
    return " ".join(str(message or "").replace(api_key, "***").split())[:300]


async def call_api(session, connection, system, user):
    try:
        return await _call_api(session, connection, system, user)
    except ProviderError as exc:
        # The model list can be wrong about reasoning settings, so a rejected request gets one try without them.
        if not (exc.rejected and connection.get("effort")):
            raise
    return await _call_api(session, {**connection, "effort": None}, system, user)


async def _call_api(session, connection, system, user):
    url, headers, payload = _request(connection, system, user)
    timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
    try:
        # A redirect would carry the key to an address the provider list did not name.
        async with session.post(url, headers=headers, json=payload, timeout=timeout, allow_redirects=False) as response:
            body = await response.text()
            if response.status != 200:
                retry_after = response.headers.get("Retry-After", "")
                raise ProviderError(
                    f"HTTP {response.status}: {_error_message(body, connection['api_key'])}",
                    retry_after=int(retry_after) if retry_after.isdigit() else None,
                    record=response.status in (400, 413, 422),
                    rejected=response.status in (400, 422),
                )
        text = _response_text(connection["protocol"], json.loads(body))
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise ProviderError(f"Could not reach the provider ({type(exc).__name__})") from exc
    except (ValueError, AttributeError, TypeError) as exc:
        raise ProviderError("The provider sent a reply in an unexpected format") from exc
    if not text:
        raise ProviderError("The model returned no text", record=True)
    return text


class Codex:
    """One long-running `codex app-server`, spoken to over JSON lines."""

    def __init__(self, home=CODEX_HOME, command=("codex", "app-server", "--listen", "stdio://")):
        self.home = home
        self.command = command
        self.process = None
        self.reader = None
        self.next_id = 0
        self.pending = {}
        self.threads = {}
        self.logins = {}
        self.lock = asyncio.Lock()

    async def _start(self):
        async with self.lock:
            if self.process and self.process.returncode is None:
                return
            os.makedirs(self.home, mode=0o700, exist_ok=True)
            with open(os.path.join(self.home, "config.toml"), "w", encoding="utf-8") as handle:
                handle.write(CODEX_CONFIG)
            # Run as a user that cannot read this container's secrets or environment.
            identity = {}
            if os.geteuid() == 0:
                for root, _, files in os.walk(self.home):
                    for path in (root, *(os.path.join(root, name) for name in files)):
                        os.chown(path, CODEX_USER_ID, CODEX_USER_ID, follow_symlinks=False)
                identity = {"user": CODEX_USER_ID, "group": CODEX_USER_ID, "extra_groups": []}
            try:
                self.process = await asyncio.create_subprocess_exec(
                    *self.command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    cwd=self.home,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.home, "CODEX_HOME": self.home},
                    limit=16 * 1024 * 1024,
                    **identity,
                )
            except OSError as exc:
                raise ProviderError("Codex could not be started on the server") from exc
            try:
                self.reader = asyncio.create_task(self._read(self.process))
                await self._send("initialize", {"clientInfo": {"name": "memory_enricher", "title": "Memory enrichment", "version": "1"}})
                self._write({"method": "initialized"})
            except BaseException:
                await self.close()
                raise

    def _write(self, message):
        self.process.stdin.write((json.dumps(message) + "\n").encode())

    async def _send(self, method, params, timeout=60):
        self.next_id += 1
        request_id = self.next_id
        future = self.pending[request_id] = asyncio.get_running_loop().create_future()
        try:
            self._write({"id": request_id, "method": method, "params": params})
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError as exc:
            raise ProviderError("Codex did not answer in time") from exc
        except (ConnectionError, RuntimeError) as exc:
            raise ProviderError("Codex stopped unexpectedly") from exc
        finally:
            self.pending.pop(request_id, None)

    async def call(self, method, params, timeout=60):
        await self._start()
        return await self._send(method, params, timeout)

    async def _read(self, process):
        try:
            while line := await process.stdout.readline():
                self._handle(json.loads(line))
        except (ValueError, OSError) as exc:
            logger.error("Codex sent an unreadable message: %s", type(exc).__name__)
        finally:
            if process.returncode is None:
                process.kill()
            # Until the exit is recorded, a new request would be written to the dead process.
            await process.wait()
            error = ProviderError("Codex stopped unexpectedly")
            for future in (*self.pending.values(), *self.logins.values()):
                if not future.done():
                    future.set_exception(error)
            for queue in self.threads.values():
                queue.put_nowait(("error", error))

    def _handle(self, message):
        method, params = message.get("method"), message.get("params") or {}
        if method and "id" in message:
            # Codex asks its client to run tools or approve actions. Enrichment needs neither.
            self._write({"id": message["id"], "error": {"code": -32000, "message": "Not available"}})
        elif method == "account/login/completed":
            future = self._login_result(params.get("loginId"))
            if not future.done():
                future.set_result(params)
        elif method:
            if queue := self.threads.get(params.get("threadId")):
                queue.put_nowait((method, params))
        elif (future := self.pending.get(message.get("id"))) and not future.done():
            if message.get("error"):
                future.set_exception(ProviderError(str(message["error"].get("message") or "Codex refused the request")[:300]))
            else:
                future.set_result(message.get("result") or {})

    async def complete(self, connection, system, user):
        thread = await self.call(
            "thread/start",
            {"model": connection["model"], "ephemeral": True, "baseInstructions": system, "cwd": self.home,
             "approvalPolicy": "never", "sandbox": "read-only"},
        )
        thread_id = thread["thread"]["id"]
        queue = self.threads[thread_id] = asyncio.Queue()
        try:
            turn = {"threadId": thread_id, "input": [{"type": "text", "text": user}]}
            if connection.get("effort"):
                turn["effort"] = connection["effort"]
            await self.call("turn/start", turn)
            return await asyncio.wait_for(self._turn_text(queue), REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise ProviderError("Codex did not finish in time") from exc
        finally:
            self.threads.pop(thread_id, None)
            if self.process and self.process.returncode is None:
                # Dropping the thread also stops a turn that is still running.
                self._write({"id": f"drop-{thread_id}", "method": "thread/unsubscribe", "params": {"threadId": thread_id}})

    async def _turn_text(self, queue):
        text = ""
        while True:
            method, params = await queue.get()
            if method == "error" and isinstance(params, ProviderError):
                raise params
            if method == "item/completed" and params["item"].get("type") == "agentMessage":
                text = params["item"].get("text") or text
            elif method == "turn/completed":
                turn = params.get("turn") or {}
                if turn.get("status") != "completed":
                    error = turn.get("error") or {}
                    limited = "LimitExceeded" in str(error.get("codexErrorInfo"))
                    raise ProviderError(str(error.get("message") or "ChatGPT did not finish")[:300], 1800 if limited else None)
                if not text.strip():
                    raise ProviderError("The model returned no text", record=True)
                return text.strip()

    async def account(self):
        """Sign-in state for the dashboard. It leaves out the email address and tokens."""
        account = (await self.call("account/read", {})).get("account")
        if not account:
            return {"state": "signed_out"}
        models = (await self.call("model/list", {"limit": 100})).get("data") or []
        return {
            "state": "signed_in",
            "plan": account.get("planType") or "",
            "models": [
                {
                    "id": model["id"],
                    "name": model.get("displayName") or model["id"],
                    "default": bool(model.get("isDefault")),
                    # Summaries need little reasoning, and less of it uses less of the plan.
                    "effort": "low"
                    if any(item.get("reasoningEffort") == "low" for item in model.get("supportedReasoningEfforts") or [])
                    else "",
                }
                for model in models
                if not model.get("hidden")
            ],
        }

    async def start_login(self):
        login = await self.call("account/login/start", {"type": "chatgptDeviceCode"})
        self._login_result(login["loginId"])
        return login

    def _login_result(self, login_id):
        # The confirmation can arrive before start_login has handled its reply.
        if login_id not in self.logins:
            self.logins[login_id] = asyncio.get_running_loop().create_future()
        return self.logins[login_id]

    async def finish_login(self, login_id):
        try:
            result = await asyncio.wait_for(self._login_result(login_id), LOGIN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError as exc:
            raise ProviderError("The code expired before it was used") from exc
        finally:
            self.logins.pop(login_id, None)
        if not result.get("success"):
            raise ProviderError(str(result.get("error") or "ChatGPT did not confirm the sign-in")[:300])

    async def close(self):
        try:
            if self.process and self.process.returncode is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass
                await self.process.wait()
            if self.reader:
                await asyncio.gather(self.reader, return_exceptions=True)
        finally:
            self.process = None
            self.reader = None


async def complete(session, codex, connection, system, user):
    if connection["type"] == "chatgpt":
        if codex is None:
            raise ProviderError("This worker cannot use a ChatGPT subscription")
        return await codex.complete(connection, system, user)
    return await call_api(session, connection, system, user)


class Control:
    """Answers the dashboard's requests to sign in, sign out or test the provider."""

    def __init__(self, codex, test):
        self.codex = codex
        self.test = test
        self.login = None
        previous = _read_json(STATUS_PATH)
        self.status = {"request_id": previous.get("request_id"), "busy": False, "chatgpt": {"state": "signed_out"}, "test": previous.get("test")}

    def publish(self, **changes):
        self.status.update(changes)
        temp_path = f"{STATUS_PATH}.tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(self.status, handle)
        os.replace(temp_path, STATUS_PATH)

    async def _refresh_account(self):
        try:
            self.publish(chatgpt=await self.codex.account())
        except ProviderError as exc:
            self.publish(chatgpt={"state": "error", "message": str(exc)})

    async def _login(self):
        try:
            login = await self.codex.start_login()
            self.publish(busy=False, chatgpt={"state": "pending", "url": login["verificationUrl"], "code": login["userCode"]})
            await self.codex.finish_login(login["loginId"])
            await self._refresh_account()
        except ProviderError as exc:
            self.publish(busy=False, chatgpt={"state": "error", "message": str(exc)})

    async def _stop_login(self):
        if self.login and not self.login.done():
            self.login.cancel()
            await asyncio.gather(self.login, return_exceptions=True)
            for login_id in list(self.codex.logins):
                self.codex.logins.pop(login_id)
                await self.codex.call("account/login/cancel", {"loginId": login_id})

    async def handle(self, request):
        action = request.get("action")
        self.publish(request_id=request["id"], busy=True)
        try:
            if action == "login":
                await self._stop_login()
                self.login = asyncio.create_task(self._login())
                return
            if action == "logout":
                await self._stop_login()
                await self.codex.call("account/logout", {})
                await self._refresh_account()
            elif action == "test":
                started = time.monotonic()
                try:
                    await self.test()
                    result = {"ok": True, "message": f"Replied in {time.monotonic() - started:.1f} seconds"}
                except ProviderError as exc:
                    result = {"ok": False, "message": str(exc)}
                self.publish(test={**result, "at": time.time()})
        except ProviderError as exc:
            self.publish(chatgpt={"state": "error", "message": str(exc)})
        self.publish(busy=False)

    async def run(self):
        await self._refresh_account()
        while True:
            request = _read_json(REQUEST_PATH)
            fresh = time.time() - float(request.get("at") or 0) < REQUEST_MAX_AGE_SECONDS
            if fresh and request.get("id") and request["id"] != self.status["request_id"]:
                try:
                    await self.handle(request)
                except Exception as exc:
                    logger.error("Enrichment request failed: %s", type(exc).__name__)
                    self.publish(busy=False)
            await asyncio.sleep(1)
