"""Sending pushes: one lazy daemon worker per loaded copy of the plugin, with a bounded queue, POSTs each job to
the relay's `/v1/notify` and records what the relay said in the profile's device registry.

Modelled on Hermes's own `agent/outbound_webhooks.py`: urllib only, no redirects (`_NoRedirectHandler`: a
redirected POST would become a GET), `limits.relay_timeout_s` per attempt, one retry after
`limits.relay_retry_after_s` on a 5xx or a network error. The relay's address must be https (http only to this
computer, for tests). A full queue drops the job and counts it: a hook never waits.

Each job runs under the `contextvars` context captured when it was queued, so Hermes's home, plugin state and
config resolve to the profile the event came from. What the relay answers (`{status, environment?}`):

- `gone`: the phone's token is dead, so the phone is removed from the registry;
- `pass_needed` (or `rejected` for a request that carried a pass): the phone's pass is marked refused and the phone
  stays (the app renews or attests again);
- an `environment`: the token answered on the other APNs host, so the registration takes it;
- every outcome is recorded as the phone's `last_outcome`.

The log gets the kind, the outcome, the time taken and counts. Never a token, key, tag, rid, device id or the
relay's address.
"""

from __future__ import annotations

import atexit
import contextvars
import http.client
import json
import logging
import queue
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional
from urllib import error as urlerror
from urllib import request as urlrequest

from . import bridge as default_bridge
from . import push
from .push import Job, PushContract, Registry

logger = logging.getLogger("hermes_plugins.hervi")

QUEUE_MAX = 64
#: How long interpreter shutdown waits for queued pushes.
FLUSH_AT_EXIT_S = 5.0
MAX_RESPONSE_BYTES = 4096
USER_AGENT = "hervi-plugin"
#: Outcomes the plugin gives when the relay's answer never came or made no sense (the relay's own are
#: push.RELAY_STATUSES).
UNREACHABLE = "unreachable"


@dataclass(frozen=True)
class Outcome:
    """What became of one job: the relay's status (or `unreachable`), and plain facts for the log."""

    status: str
    #: The APNs environment the relay says the token belongs to, when it said one.
    environment: Optional[str] = None
    http: Optional[int] = None
    #: A fixed word or an exception type for the log ("", "redirect", "invalid response", "TimeoutError", ...).
    detail: str = ""
    attempts: int = 1
    elapsed: float = 0.0
    #: Worth one more try (a 5xx or a network error).
    retry: bool = False


class _NoRedirectHandler(urlrequest.HTTPRedirectHandler):
    """Refuse redirects: urllib would turn a redirected POST into a body-less GET. A 3xx surfaces as HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener() -> urlrequest.OpenerDirector:
    return urlrequest.build_opener(_NoRedirectHandler)


def deliver(job: Job, contract: PushContract, *, open_url: Optional[Any] = None,
            sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> Outcome:
    """POSTs one job to the relay, retrying once after a 5xx or a network error. Never raises."""
    started = clock()
    limits = contract.limits
    problem, _host = push.relay_problem(job.url)
    body = json.dumps(job.body(), separators=(",", ":")).encode("utf-8")
    if problem:
        return Outcome("rejected", detail="relay address", attempts=0)
    if len(body) > limits.max_relay_body_bytes or not contract.valid(contract.notify_request, job.body()):
        return Outcome("rejected", detail="request", attempts=0)
    open_url = open_url or opener()
    outcome = Outcome(UNREACHABLE)
    attempt = 0
    for attempt in (1, 2):
        outcome = _attempt(open_url, job.url, body, limits.relay_timeout_s)
        if not outcome.retry or attempt == 2:
            break
        sleep(limits.relay_retry_after_s)
    return replace(outcome, attempts=attempt, elapsed=clock() - started)


def _attempt(open_url: Any, url: str, body: bytes, timeout: float) -> Outcome:
    request = urlrequest.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with open_url.open(request, timeout=timeout) as response:
            code = int(getattr(response, "status", 200))
            payload = _json(response.read(MAX_RESPONSE_BYTES + 1))
    except urlerror.HTTPError as error:
        code = int(error.code)
        try:
            payload = _json(error.read(MAX_RESPONSE_BYTES + 1))
        except Exception:
            payload = None
        finally:
            error.close()
    except urlerror.URLError as error:
        reason = error.reason
        return Outcome(UNREACHABLE, detail=type(reason).__name__ if isinstance(reason, BaseException) else
                       "URLError", retry=True)
    except (OSError, http.client.HTTPException, ValueError) as error:
        return Outcome(UNREACHABLE, detail=type(error).__name__, retry=True)
    return interpret(code, payload)


#: What the relay's attestation routes answer (`relay.attest.response.status`).
ATTEST_STATUSES = ("ok", "rejected", "throttled", "failed")


def forward(path: str, body: dict, contract: PushContract, *, open_url: Optional[Any] = None,
            sleep: Optional[Callable[[float], None]] = None) -> tuple:
    """POSTs `body` to the relay URL `path` (the relay's base address and a route's path) and returns
    `(status, extra)`: the relay's status (`ok`, `rejected`, `throttled`, `failed`), or `unreachable` when it never
    answered, and `{challenge}` or `{pass}` from its JSON, only when that fits the contract's format.

    `deliver`'s rules: no redirects, `relay_timeout_s` per attempt, one retry after `relay_retry_after_s` on a 5xx
    or a network error, at most `MAX_RESPONSE_BYTES` read. Never raises; never logs (the caller does)."""
    try:
        limits = contract.limits
        problem, _host = push.relay_problem(path)
        data = json.dumps(body, separators=(",", ":")).encode("utf-8")
        if problem or len(data) > limits.max_attest_body_bytes:
            return "failed", {}
        open_url = open_url or opener()
        sleep = sleep or time.sleep
        code, payload = None, None
        for attempt in (1, 2):
            code, payload = _forward_attempt(open_url, path, data, limits.relay_timeout_s)
            if (code is not None and code < 500) or attempt == 2:
                break
            sleep(limits.relay_retry_after_s)
        if code is None:
            return UNREACHABLE, {}
        return _attest_outcome(contract, code, payload)
    except Exception:
        return "failed", {}


def _forward_attempt(open_url: Any, url: str, data: bytes, timeout: float) -> tuple:
    """`(HTTP status, JSON)` for one attempt, or `(None, None)` when no answer came (a network error)."""
    request = urlrequest.Request(url, data=data, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": USER_AGENT})
    try:
        with open_url.open(request, timeout=timeout) as response:
            return int(getattr(response, "status", 200)), _json(response.read(MAX_RESPONSE_BYTES + 1))
    except urlerror.HTTPError as error:
        try:
            return int(error.code), _json(error.read(MAX_RESPONSE_BYTES + 1))
        except Exception:
            return int(error.code), None
        finally:
            error.close()
    except (urlerror.URLError, OSError, http.client.HTTPException, ValueError):
        return None, None


def _attest_outcome(contract: PushContract, code: int, payload: Any) -> tuple:
    status = payload.get("status") if isinstance(payload, dict) else None
    if status not in ATTEST_STATUSES:
        if code == 429:
            status = "throttled"
        elif 400 <= code < 500:
            status = "rejected"
        else:
            status = "failed"
    extra: dict = {}
    if status == "ok" and isinstance(payload, dict) and 200 <= code < 300:
        for name in ("challenge", "pass"):
            if contract.format_ok(name, payload.get(name)):
                extra[name] = payload[name]
        return ("ok", extra) if extra else ("failed", {})
    return ("failed" if status == "ok" else status), {}


def interpret(code: int, payload: Any) -> Outcome:
    """The outcome for the relay's HTTP status and JSON answer (`relay.notify.response`)."""
    status = payload.get("status") if isinstance(payload, dict) else None
    environment = payload.get("environment") if isinstance(payload, dict) else None
    environment = environment if environment in push.ENVIRONMENTS else None
    if status in push.RELAY_STATUSES:
        return Outcome(status, environment, code, retry=status == "failed" and code >= 500)
    if 300 <= code < 400:
        return Outcome("failed", http=code, detail="redirect")
    if code == 410:
        return Outcome("gone", http=code)
    if code == 429:
        return Outcome("throttled", http=code)
    if 400 <= code < 500:
        return Outcome("rejected", http=code)
    if code >= 500:
        return Outcome("failed", http=code, retry=True)
    return Outcome("failed", http=code, detail="invalid response")


def _json(raw: bytes) -> Any:
    if not raw or len(raw) > MAX_RESPONSE_BYTES:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def record(registry: Registry, job: Job, outcome: Outcome) -> str:
    """Applies the relay's answer to the registry: `removed`, `corrected`, `recorded` or `missing`."""
    return registry.record(job.device_id, job.token, outcome.status, outcome.environment,
                           carried_pass=job.pass_ is not None)


def process(job: Job, *, bridge: Any = default_bridge, contract: Optional[PushContract] = None,
            open_url: Optional[Any] = None, sleep: Callable[[float], None] = time.sleep) -> Outcome:
    """Sends one job and records the answer (the worker's step; `send_now` runs it inline). Never raises."""
    started = time.monotonic()
    try:
        contract = contract or push.bundled()
        outcome = deliver(job, contract, open_url=open_url, sleep=sleep)
    except Exception as error:
        logger.warning("Hervi push %s: internal error %s", job.kind, _where(error))
        return Outcome("failed", detail="internal error", elapsed=time.monotonic() - started)
    extra = f", HTTP {outcome.http}" if outcome.http else ""
    extra += f", {outcome.detail}" if outcome.detail else ""
    level = logging.INFO if outcome.status in ("sent", "gone") else logging.WARNING
    logger.log(level, "Hervi push %s: %s after %.1f s (%d attempt%s%s)", job.kind, outcome.status,
               outcome.elapsed, outcome.attempts, "" if outcome.attempts == 1 else "s", extra)
    try:
        registry = Registry(bridge.plugin_state(), contract)
        change = record(registry, job, outcome)
        if change == "removed":
            logger.info("Hervi push: a phone's registration is gone at Apple; removed it (%d left)",
                        registry.count())
        elif change == "corrected":
            logger.info("Hervi push: a phone's notification environment was corrected")
    except Exception as error:
        logger.warning("Hervi push %s: couldn't record the outcome (%s)", job.kind, _where(error))
    return outcome


class Worker:
    """One daemon thread and a bounded queue. `enqueue` never blocks; a full queue drops the job and counts it."""

    def __init__(self, step: Optional[Callable[[Job], Any]] = None, *, maxsize: int = QUEUE_MAX,
                 name: str = "hervi-push"):
        self.step = step
        self.name = name
        self.dropped = 0
        self._queue: queue.Queue = queue.Queue(maxsize=maxsize)
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def enqueue(self, job: Job, context: Optional[contextvars.Context] = None) -> bool:
        """Queues `job` to run under `context` (default: a copy of the caller's). False when it was dropped."""
        self._ensure_started()
        try:
            self._queue.put_nowait((job, context if context is not None else contextvars.copy_context()))
        except queue.Full:
            with self._lock:
                self.dropped += 1
                dropped = self.dropped
            logger.warning("Hervi push %s: dropped, the queue is full (%d dropped so far)", job.kind, dropped)
            return False
        return True

    def flush(self, timeout: float = FLUSH_AT_EXIT_S) -> bool:
        """Waits until every queued job is done, at most `timeout` seconds; True when it drained."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._queue.all_tasks_done:
                if self._queue.unfinished_tasks == 0:
                    return True
            time.sleep(0.02)
        with self._queue.all_tasks_done:
            return self._queue.unfinished_tasks == 0

    @property
    def pending(self) -> int:
        return self._queue.qsize()

    def _ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                first = self._thread is None
                self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)
                self._thread.start()
                if first:
                    atexit.register(self.flush, FLUSH_AT_EXIT_S)

    def _run(self) -> None:
        while True:
            job, context = self._queue.get()
            try:
                context.run(self.step or process, job)
            except Exception as error:  # a step never raises; this is the last guard for the thread
                logger.warning("Hervi push %s: internal error %s", getattr(job, "kind", "-"), _where(error))
            finally:
                self._queue.task_done()


#: This copy's worker, made on first use (tests replace it).
WORKER: Optional[Worker] = None
_WORKER_LOCK = threading.Lock()


def worker() -> Worker:
    global WORKER
    if WORKER is None:
        with _WORKER_LOCK:
            if WORKER is None:
                WORKER = Worker()
    return WORKER


def send_now(jobs: list, *, step: Optional[Callable[[Job], Outcome]] = None) -> list:
    """Sends `jobs` one after another in this thread and returns their outcomes (`hermes hervi push test`)."""
    return [(step or process)(job) for job in jobs]


def _where(error: BaseException) -> str:
    from .tools import _where as where

    return where(error)
