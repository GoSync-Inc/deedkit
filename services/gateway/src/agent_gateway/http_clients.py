"""Independent bounded pools; no provider libraries and no automatic retries."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager
import hashlib
import json
import logging
import time
import uuid
from urllib.parse import urlsplit

import httpx

from .adapters import agents
from .catalog import CATALOG
from .recordings_errors import failure as recordings_failure
from .policy import Denied
from .diagnostics import CONSUMPTION_OPERATIONS, backend_key_expired, consumption_failure, failure_details


def takes_wait(tool):
    return "wait_s" in tool.get("inputSchema", {}).get("properties", {})


# ANYM-544: every catalog tool that takes wait_s, and every other long wait, is admitted through a bounded wait pool,
# never the metadata pool. An entry names the pool and when the arguments make the call wait; wait_s=0 stays a plain
# call. A catalog tool with wait_s but no entry still waits in "waits" and fails test_wait_admission.
WAIT_ADMISSION = {
    ("android", "run_flow"): ("waits", lambda a: a.get("wait_s", 15) > 0),
    ("android", "execute"): ("waits", lambda a: a.get("wait_s", 15) > 0),
    ("android", "courier_chat"): ("waits", lambda a: a.get("wait_s", 15) > 0),  # ANYM-975
    ("android", "courier_call_sheet"): ("waits", lambda a: a.get("wait_s", 15) > 0),  # ANYM-976
    ("android", "agent"): ("waits", lambda a: a.get("wait_s", 0) > 0),  # ANYM-972: a get long-poll, wait_s <= 25
    ("android", "get_operation"): ("waits", lambda a: a.get("wait_s", 0) > 0),
    ("android", "observe"): ("waits", lambda a: True),
    # ANYM-532, ANYM-643: a phone or username recipient also waits, for its open_chat_by_* lookup.
    ("messaging", "send_message"): ("waits", lambda a: (a.get("wait_s") or 0) > 0 or bool(a.get("phone"))
                                    or bool(a.get("username") or a.get("contact_message_id"))),
    ("messaging", "preview_message"): ("waits", lambda a: bool(a.get("phone")) or bool(a.get("username") or a.get("contact_message_id"))),
    # ANYM-546: a dry_run may wait for a phone lookup, a send for its receipts.
    ("messaging", "messages_send"): ("waits", lambda a: (a.get("wait_s") or 0) > 0 or bool(a.get("dry_run"))),
    ("messaging", "wait_for_subscription_events"): ("waits", lambda a: True),
    # ANYM-478: a live search waits up to 20 s in its own pool.
    ("messaging", "search"): ("searches", lambda a: a.get("live", "off") != "off"),
    # ANYM-519: register and test wait up to 10 s for the signed test delivery's result.
    ("messaging", "register_delivery_endpoint"): ("waits", lambda a: True),
    ("messaging", "test_delivery_endpoint"): ("waits", lambda a: True),
    # ANYM-520: a resume waits up to 10 s for its signed test before it re-arms the endpoint.
    ("messaging", "update_delivery_endpoint"): ("waits", lambda a: a.get("action") == "resume"),
    # ANYM-549: execute waits up to wait_s for its receipt. The risk-class tools reach the backend as preview or
    # execute (dispatch), so their own entries only describe when they wait: never on dry_run.
    ("messaging", "execute_messenger_operation"): ("waits", lambda a: (a.get("wait_s") or 0) > 0),
    **{("messaging", tool): ("waits", lambda a: (a.get("wait_s") or 0) > 0 and not a.get("dry_run"))
       for tool in ("change_message", "manage_chat", "change_contacts", "read_contacts")},
    # ANYM-552: a live schedule waits 10 s by default (wait_s omitted), up to 25; a dry run never waits.
    ("calendar", "schedule"): ("waits", lambda a: not a.get("dry_run") and (a.get("wait_s") is None or a["wait_s"] > 0)),
    # ANYM-551: a call waits up to wait_s for its end, never on dry_run; call_result waits the same way.
    ("calls", "call"): ("waits", lambda a: (a.get("wait_s") or 0) > 0 and not a.get("dry_run")),
    ("calls", "call_result"): ("waits", lambda a: (a.get("wait_s") or 0) > 0),
    # ANYM-553: find_time refreshes and waits up to 20 s by default (refresh omitted); refresh=false never waits.
    ("calendar", "find_time"): ("waits", lambda a: a.get("refresh", True) is not False),
}


def wait_tools(catalog):
    return {(t["module"], t["operation"]) for t in catalog.values() if takes_wait(t)} | set(WAIT_ADMISSION)


def admission(tools, module, operation, arguments):
    """The pool of one call: uploads, searches, waits or metadata."""
    if module == "messaging" and operation == "upload_file_chunk":
        return "uploads"
    if (module, operation) == ("android", "order_source") and arguments.get("wait_s") == 29:
        return "waits"  # Private relay, never advertised as an MCP tool.
    if (module, operation) not in tools:
        return "metadata"
    pool, waits = WAIT_ADMISSION.get((module, operation), ("waits", lambda a: (a.get("wait_s") or 0) > 0))
    return pool if waits(arguments) else "metadata"


# ANYM-518: subscription waits and waiting sends share this pool; capabilities show its size.
WAIT_POOL = {"active": 2, "waiting": 4}
WAIT_RETRY_AFTER_S = 5


class Budget:
    def __init__(self, concurrency=8, waiting=24):
        self.semaphore = asyncio.Semaphore(concurrency)
        self.capacity, self.pending = concurrency + waiting, 0

    @asynccontextmanager
    async def slot(self):
        if self.pending >= self.capacity:
            raise Denied("backend_busy", 503)
        self.pending += 1
        acquired = False
        try:
            try:
                await asyncio.wait_for(self.semaphore.acquire(), timeout=0.25)
                acquired = True
            except TimeoutError:
                raise Denied("backend_busy", 503) from None
            yield
        finally:
            if acquired:
                self.semaphore.release()
            self.pending -= 1


class UploadRate:
    """Bound both byte-bearing request rate and retained credential state."""

    def __init__(self):
        self.observations = {}

    def admit(self, key):
        now = time.monotonic()
        digest = hashlib.sha256(key.encode()).digest()
        if digest not in self.observations:
            if len(self.observations) >= 1024:
                self.observations = {
                    k: times for k, times in self.observations.items() if times and times[-1] > now - 1
                }
                if len(self.observations) >= 1024:
                    raise Denied("backend_busy", 503)
            self.observations[digest] = deque()
        times = self.observations[digest]
        while times and times[0] <= now - 1:
            times.popleft()
        if len(times) >= 8:
            raise Denied("upload_rate_limited", 429)
        times.append(now)


READ_FIELDS = ('lock_ms', 'screen_ms', 'tree_ms', 'file_ms', 'encode_ms', 'gzip_ms', 'json_bytes')


@asynccontextmanager
async def backend_slot(budget, module, operation, headers):
    """Keep device read timing separate from the fixed-format MCP duration line."""
    if module != 'android' or operation not in ('observe', 'download'):
        async with budget.slot():
            yield None
        return
    started = time.monotonic()
    row = {'android_read': operation, 'trace': uuid.uuid4().hex}
    headers.update({'X-Deedkit-Read': 'timing-v1', 'Accept-Encoding': 'gzip'})
    try:
        async with budget.slot():
            row['queue_ms'] = int((time.monotonic()-started)*1000)
            yield row
    finally:
        try:
            row['total_ms'] = int((time.monotonic()-started)*1000)
            logging.getLogger('uvicorn.error').info(json.dumps(row, separators=(',', ':')))
        except Exception:  # noqa: BLE001 - diagnostics must not change a read or mask a timeout
            pass


def read_timings(row, response):
    try:
        values = json.loads(response.headers.get('X-Deedkit-Read-Timing', '{}'))
        if isinstance(values, dict):
            row.update({k: values[k] for k in READ_FIELDS if type(values.get(k)) is int and 0 <= values[k] <= 2**31})
    except (ValueError, RecursionError):
        pass


class Clients:
    def __init__(self, deployment, transports=None, *, messaging_url=None):
        self.deployment, self.transports = deployment, transports or {}
        self.messaging_url = messaging_url
        self.metadata, self.bulk, self.budgets, self.bulk_budgets = {}, {}, {}, {}
        self.uploads, self.upload_budgets = {}, {}
        self.waits, self.wait_budgets = {}, {}
        self.searches, self.search_budgets = {}, {}
        self.upload_rate = UploadRate()
        self.wait_tools = wait_tools(CATALOG)
        self.closed = False

    async def __aenter__(self):
        try:
            for module in self.deployment["modules"]:
                target = self.deployment["backends"][module]
                if module == "messaging" and self.messaging_url:
                    # Dial only the paired HTTP generation. Keep the source
                    # policy snapshot intact for dispatch and ticket guards.
                    target = {**target, "url": self.messaging_url,
                              "host_header": target.get("host_header") or urlsplit(target["url"]).netloc}
                pools = [(self.metadata, 8), (self.bulk, 2)]
                if module == "messaging":
                    pools.extend([(self.uploads, 2), (self.searches, 4)])
                if any(m == module for m, _ in self.wait_tools):
                    pools.append((self.waits, 2))
                for container, maximum in pools:
                    container[module] = httpx.AsyncClient(
                        base_url=target["url"].rstrip("/"),
                        timeout=httpx.Timeout(35, connect=5, pool=0.25),
                        trust_env=False,
                        follow_redirects=False,
                        limits=httpx.Limits(max_connections=maximum, max_keepalive_connections=maximum),
                        transport=self.transports.get(module),
                        headers={"Host": target["host_header"]} if target.get("host_header") else None,
                    )
                self.budgets[module], self.bulk_budgets[module] = Budget(), Budget(2, 4)
                if module in self.waits:
                    self.wait_budgets[module] = Budget(WAIT_POOL["active"], WAIT_POOL["waiting"])
                if module == "messaging":
                    self.upload_budgets[module] = Budget(2, 4)
                    # ANYM-478: a search with live waits up to 20 s; its own pool keeps sends and reads admitted.
                    self.search_budgets[module] = Budget(4, 4)
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def __aexit__(self, *args):
        for client in [*self.metadata.values(), *self.bulk.values(), *self.uploads.values(), *self.waits.values(), *self.searches.values()]:
            await client.aclose()
        self.upload_rate.observations.clear()
        self.closed = True

    async def call(self, module, operation, key, arguments):
        if module not in self.metadata:
            raise Denied("backend_unavailable", 503)
        pool = admission(self.wait_tools, module, operation, arguments)
        uploading = pool == "uploads"
        if uploading:
            self.upload_rate.admit(key)
        budget, client = {
            "uploads": (self.upload_budgets, self.uploads), "searches": (self.search_budgets, self.searches),
            "waits": (self.wait_budgets, self.waits), "metadata": (self.budgets, self.metadata),
        }[pool]
        budget, client = budget[module], client[module]
        # ANYM-820: the agent runner has REST routes; every other module takes POST /v1/<operation>.
        method, path, query, payload = (agents.request(operation, arguments) if module == agents.MODULE
                                     else ("POST", "/v1/" + operation, None, arguments))
        if module == 'android' and operation == 'task_capabilities':
            path = '/internal/v1/bb-conversation-capabilities'
        if module == 'android' and operation == 'order_source':
            path = '/internal/v1/order-source'  # private producer path, never a public catalog operation
            if arguments.get("wait_s") == 29:
                query = {"wait_s": 29}
                payload = {k: v for k, v in arguments.items() if k != "wait_s"}
        headers = {"Authorization": "Bearer " + key}
        async with backend_slot(budget, module, operation, headers) as timing:
            requested = time.monotonic()
            try:
                async with (
                    asyncio.timeout(10 if uploading else 35),
                    client.stream(
                        method, path, headers=headers, params=query, json=payload
                    ) as response,
                ):
                    if module == agents.MODULE:
                        return await agents_answer(response, operation, arguments)
                    if timing is not None:
                        received = time.monotonic()
                        timing.update(headers_ms=int((received-requested)*1000), status=response.status_code)
                        read_timings(timing, response)
                    failed = response.status_code >= 500 or response.status_code in (301, 302, 303, 307, 308)
                    body = bytearray()
                    maximum = 65536 if failed else 8 * 1024 * 1024
                    if not failed and module == "android" and operation == "observe":
                        maximum = 24 * 1024 * 1024  # bounded PNG base64 plus UI hierarchy
                    try:
                        async for chunk in response.aiter_bytes(65536):
                            if len(body) + len(chunk) > maximum:
                                if failed:
                                    body.clear()
                                    break
                                raise Denied("backend_response_too_large", 503)
                            body.extend(chunk)
                    finally:
                        if timing is not None:
                            timing.update(transfer_ms=int((time.monotonic()-received)*1000),
                                          wire_bytes=response.num_bytes_downloaded)
                    if failed:
                        try:
                            failure = json.loads(body)
                        except (ValueError, UnicodeDecodeError, RecursionError):
                            failure = None
                        if module == "recordings":
                            reviewed = recordings_failure(failure, response.status_code)
                            if reviewed is not None:
                                raise reviewed
                        error = Denied("backend_unavailable", 503)
                        error.detail = failure_details(response.status_code, failure, response.headers.get("x-request-id"))
                        raise error
                    result = json.loads(body)
                    if not isinstance(result, dict):
                        raise Denied("backend_unavailable", 503)
                    if response.status_code >= 400:
                        if module == "recordings":
                            reviewed = recordings_failure(result, response.status_code)
                            if reviewed is not None:
                                raise reviewed
                        error = Denied("backend_denied", response.status_code)
                        # Existing operation receipts/ACK errors remain visible, but
                        # never leak transport exceptions or arbitrary response text.
                        error.detail = (
                            backend_key_expired(module, result, response.headers.get("x-request-id"))
                            if response.status_code == 401 and result.get("error") == "key_expired"
                            else consumption_failure(response.status_code, result, response.headers.get("x-request-id"), operation)
                            if module == "messaging" and operation in CONSUMPTION_OPERATIONS else result
                        )
                        raise error
                    return result
            except (httpx.HTTPError, ValueError, TimeoutError) as failure:
                if timing is not None:
                    timing['failed'] = True
                error = Denied("backend_unavailable", 503)
                error.detail = {"error": "backend_unavailable", "reason":
                    "gateway_timeout" if isinstance(failure, (TimeoutError, httpx.TimeoutException))
                    else "invalid_backend_response" if isinstance(failure, ValueError)
                    else "backend_connection_failed"}
                # ANYM-820: only a failure before the connection carried any byte proves the request was not sent.
                error.sent = not isinstance(failure, NOT_SENT)
                raise error from None


# Failures raised before a request byte is written: no connection, or no free connection in the pool.
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


async def agents_answer(response, operation, arguments):
    """One agent-runner answer: a JSON object on 2xx; a refusal the adapter knows as its fixed error; anything else
    backend_unavailable with `sent`, so a start or stop is reported as an unknown outcome and never resent."""
    body = bytearray()
    maximum = 8 * 1024 * 1024 if response.status_code < 300 else 65536
    async for chunk in response.aiter_bytes(65536):
        if len(body) + len(chunk) > maximum:
            error = Denied("backend_response_too_large", 503)
            error.sent = True
            raise error
        body.extend(chunk)
    try:
        value = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        value = None
    if 200 <= response.status_code < 300 and isinstance(value, dict) and agents.answers(operation, value, arguments):
        return value
    known = agents.refusal(response.status_code, value) if response.status_code >= 400 else None
    if known is not None:
        raise known
    error = Denied("backend_unavailable", 503)
    error.detail = {"error": "backend_unavailable", "reason": "invalid_backend_response",
                    "backend_status": response.status_code}
    error.sent = True
    raise error
