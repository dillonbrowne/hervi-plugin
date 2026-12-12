"""Push notifications, the pure parts: the push contract, the chat tag and `rid`, the settings, the device
registry, the gating matrix (`decide`), debouncing and the job the relay worker sends.

`contract/push.json` (a byte-identical copy of the repository's `contract/push.json`, checked by
`Tools/contract-check/push.py`) fixes everything that leaves the home computer: the kinds (`reply`, `approval`,
`question`, `test`), the relay's `/v1/notify` request (`{token, environment, kind, tag, rid, ttl_s}`), the routes
the phone registers through, and the limits. Nothing else ever goes to the relay: never a session id, a title, any
text, a name, a profile name or a URL.

- `chat_tag(key, chat_id)` is HMAC-SHA256 under the phone's key of `hervi.chat.v1:` plus the chat's id (the
  lineage root, the id the app lists the chat under), base64url, the first 22 characters; `registration_tag(key)`
  is the `rid`, the same over `hervi.reg.v1`, the first 16. Only the phone and its home computer can tell which
  chat a tag is.
- The settings are `plugins.entries.hervi.settings.push` (the household's switch, default off) and `push_relay`
  (default the contract's `default_relay`; https only, or http on this computer for tests).
- `Registry` keeps the phones of one profile in Hermes's plugin state (`PluginState("hervi")`, key
  `push_devices`): at most `limits.max_devices_per_profile`, each dropped `limits.device_stale_days` after its last
  registration.
- `decide` is the gating matrix: a push goes out only for a Hervi chat on the dashboard, from the top-level agent,
  with no app attached, the switch on, a usable relay and a registered phone.

Standard library only; nothing here touches Hermes (the plugin state comes in as an object with get/set).
"""

from __future__ import annotations

import base64
import contextlib
import copy
import functools
import hashlib
import hmac
import ipaddress
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Union
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:  # pragma: no cover - not on Linux or macOS (plugin.yaml lists only those)
    fcntl = None  # type: ignore[assignment]

#: The bundled contract (the plugin installs from `plugin/` alone, so it carries its own copy).
CONTRACT_PATH = Path(__file__).resolve().parent / "contract" / "push.json"
CONTRACT_NAME = "hervi.push"
SCHEMA_VERSION = 1
KINDS = ("reply", "approval", "question", "test")
ENVIRONMENTS = ("sandbox", "production")
#: What the relay answers (`relay.notify.response.status`).
RELAY_STATUSES = ("sent", "gone", "throttled", "rejected", "failed", "pass_needed")
ROUTES = ("status", "register", "unregister", "challenge", "attest", "renew")
#: How a phone's pass stands (`Registry.pass_state`).
PASS_STATES = ("ok", "missing", "expired", "refused")
#: The pass layout (contract `pass.pass_layout`): version 1, 143 bytes; `exp` at bytes 10..14, the SHA-256 of the
#: token's text at 14..46.
PASS_VERSION = 1
PASS_LENGTH = 143
_PASS_EXP = slice(10, 14)
_PASS_TOKEN_HASH = slice(14, 46)

#: The tag and rid algorithms (the contract must say exactly this; a change is a schema bump).
TAG_PREFIX = "hervi.chat.v1:"
TAG_LENGTH = 22
RID_MESSAGE = "hervi.reg.v1"
RID_LENGTH = 16

#: Which `on_human_input_request` kinds notify, and as what. Any other kind (a password prompt) never does.
INPUT_KINDS = {"approval": "approval", "clarify": "question"}

PLUGIN_NAME = "hervi"
STATE_KEY = "push_devices"
LAST_KEY = "push_last"
SETTING = "plugins.entries.hervi.settings.push"
RELAY_SETTING = "plugins.entries.hervi.settings.push_relay"
DAY_S = 86400

_ON = ("true", "on", "yes", "1")
_OFF = ("false", "off", "no", "0", "")


class PushContractError(ValueError):
    """The bundled push contract is missing, unreadable or not one this plugin speaks."""


@dataclass(frozen=True)
class Kind:
    """One kind of notification: how long Apple may hold it (`ttl_s`)."""

    name: str
    ttl_default: int
    ttl_max: int


@dataclass(frozen=True)
class Limits:
    max_devices_per_profile: int
    device_stale_days: int
    debounce_s: int
    relay_timeout_s: int
    relay_retry_after_s: int
    max_relay_body_bytes: int
    max_route_body_bytes: int
    max_attest_body_bytes: int


class PushContract:
    """The loaded, checked push contract."""

    def __init__(self, data: Mapping[str, Any]):
        if not isinstance(data, Mapping) or data.get("contract") != CONTRACT_NAME:
            raise PushContractError(f"not the {CONTRACT_NAME} contract")
        if data.get("schema_version") != SCHEMA_VERSION:
            raise PushContractError(f"version {data.get('schema_version')!r}, not {SCHEMA_VERSION}")
        self.data = data
        self.schema_version: int = SCHEMA_VERSION
        self.default_relay: str = _text(data, "default_relay")
        limits = _mapping(data, "limits")
        self.limits = Limits(**{name: _count(limits.get(name), f"limits.{name}")
                                for name in Limits.__dataclass_fields__})
        if self.limits.max_devices_per_profile < 1 or self.limits.relay_timeout_s < 1:
            raise PushContractError("limits allow no device or no time for the relay")

        self.formats: dict = {}
        for name, spec in _mapping(data, "formats").items():
            try:
                self.formats[name] = re.compile(spec["pattern"])
            except (TypeError, KeyError, re.error) as error:
                raise PushContractError(f"formats.{name} has no usable pattern") from error
        for name in ("token", "device_id", "key", "tag", "rid", "app_version", "pass"):
            if name not in self.formats:
                raise PushContractError(f"formats has no {name}")

        tag, rid = _mapping(data, "tag"), _mapping(data, "rid")
        if (tag.get("algorithm"), tag.get("message_prefix"), tag.get("length")) != ("HMAC-SHA256", TAG_PREFIX,
                                                                                   TAG_LENGTH):
            raise PushContractError("tag is not the algorithm this plugin computes")
        if (rid.get("algorithm"), rid.get("message"), rid.get("length")) != ("HMAC-SHA256", RID_MESSAGE, RID_LENGTH):
            raise PushContractError("rid is not the algorithm this plugin computes")

        self.kinds: dict = {}
        for name, spec in _mapping(data, "kinds").items():
            ttl = spec.get("ttl_s") if isinstance(spec, Mapping) else None
            if not isinstance(ttl, Mapping):
                raise PushContractError(f"kinds.{name} has no ttl_s")
            default, top = _count(ttl.get("default"), f"kinds.{name}.ttl_s.default"), _count(
                ttl.get("max"), f"kinds.{name}.ttl_s.max")
            if default > top:
                raise PushContractError(f"kinds.{name}.ttl_s.default is over its max")
            self.kinds[name] = Kind(name, default, top)
        missing = [name for name in KINDS if name not in self.kinds]
        if missing:
            raise PushContractError(f"kinds has no {', '.join(missing)}")

        notify = _mapping(_mapping(data, "relay"), "notify")
        self.notify_path: str = _text(notify, "path")
        if not self.notify_path.startswith("/"):
            raise PushContractError("relay.notify.path is not a path")
        self.notify_request: Mapping = _mapping(notify, "request")
        statuses = _mapping(_mapping(_mapping(notify, "response"), "properties"), "status").get("enum")
        if list(statuses or ()) != list(RELAY_STATUSES):
            raise PushContractError("relay.notify.response lists other statuses")

        routes = _mapping(data, "routes")
        self.routes_base: str = _text(routes, "base")
        self.routes: dict = {}
        for name in ROUTES:
            route = _mapping(routes, name)
            if route.get("method") != "POST" or not isinstance(route.get("path"), str):
                raise PushContractError(f"routes.{name} is not a POST route")
            self.routes[name] = route
            for part in ("request", "response"):
                if not self.resolve(route.get(part)):
                    raise PushContractError(f"routes.{name}.{part} has no schema")

    # -- reading it -----------------------------------------------------------------------------------------------

    def format_ok(self, name: str, value: Any) -> bool:
        pattern = self.formats.get(name)
        return pattern is not None and isinstance(value, str) and bool(pattern.fullmatch(value))

    def ttl(self, kind: str, requested: Any = None) -> int:
        """The `ttl_s` for `kind`: `requested` (whole seconds) clamped to 0..the kind's max, else its default."""
        spec = self.kinds[kind]
        if isinstance(requested, bool) or not isinstance(requested, (int, float)):
            return spec.ttl_default
        return int(min(max(int(requested), 0), spec.ttl_max))

    def resolve(self, schema: Any) -> Mapping:
        """`schema`, or the schema an `x-schema` reference names (`routes.status.request`)."""
        if isinstance(schema, Mapping) and isinstance(schema.get("x-schema"), str):
            target: Any = self.data
            for part in schema["x-schema"].split("."):
                target = target.get(part) if isinstance(target, Mapping) else None
            return target if isinstance(target, Mapping) and "x-schema" not in target else {}
        return schema if isinstance(schema, Mapping) else {}

    def valid(self, schema: Any, value: Any) -> bool:
        """Whether `value` fits `schema` (the contract's subset: type, properties, required, closed objects, enum,
        minimum, maximum, x-format)."""
        schema = self.resolve(schema)
        kind = schema.get("type")
        if kind == "object":
            if not isinstance(value, Mapping):
                return False
            properties = schema.get("properties") or {}
            if schema.get("additionalProperties") is False and any(key not in properties for key in value):
                return False
            if any(name not in value for name in schema.get("required") or ()):
                return False
            return all(self.valid(properties[key], item) for key, item in value.items() if key in properties)
        if kind == "string":
            if not isinstance(value, str):
                return False
        elif kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                return False
        elif kind == "boolean":
            if not isinstance(value, bool):
                return False
        else:
            return False
        if "enum" in schema and value not in schema["enum"]:
            return False
        if "minimum" in schema and value < schema["minimum"]:
            return False
        if "maximum" in schema and value > schema["maximum"]:
            return False
        form = schema.get("x-format")
        return not form or self.format_ok(form, value)

    def route(self, name: str) -> Mapping:
        return self.routes[name]


def load(path: Optional[Path] = None) -> PushContract:
    """The push contract at `path` (the bundled one by default), loaded and checked."""
    path = Path(path) if path is not None else CONTRACT_PATH
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise PushContractError(f"can't read {path.name}: {type(error).__name__}") from error
    try:
        return PushContract(data)
    except PushContractError as error:
        raise PushContractError(f"{path.name}: {error}") from None


@functools.lru_cache(maxsize=1)
def bundled() -> PushContract:
    """The bundled push contract, loaded once per process (raises PushContractError)."""
    return load()


# -- tags -------------------------------------------------------------------------------------------------------

def key_bytes(key: str) -> bytes:
    """The phone's 32-byte key from its base64url form (43 characters, no padding); ValueError otherwise."""
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", key):
        raise ValueError("not a push key")
    raw = base64.urlsafe_b64decode(key + "=")
    if len(raw) != 32:
        raise ValueError("not a push key")
    return raw


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def chat_tag(key: str, chat_id: str) -> str:
    """The chat's tag under the phone's key: what the phone turns back into the chat (contract `tag`)."""
    digest = hmac.new(key_bytes(key), (TAG_PREFIX + (chat_id or "")).encode("utf-8"), hashlib.sha256).digest()
    return _b64url(digest)[:TAG_LENGTH]


def registration_tag(key: str) -> str:
    """The registration's tag, `rid` (contract `rid`): a push with another rid comes from an old registration."""
    return _b64url(hmac.new(key_bytes(key), RID_MESSAGE.encode("utf-8"), hashlib.sha256).digest())[:RID_LENGTH]


# -- passes -----------------------------------------------------------------------------------------------------

def _pass_bytes(pass_: Any) -> Optional[bytes]:
    """The pass's 143 bytes (strict base64url, no padding, version 1), or None."""
    if not isinstance(pass_, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", pass_):
        return None
    try:
        raw = base64.urlsafe_b64decode(pass_ + "=" * (-len(pass_) % 4))
    except ValueError:
        return None
    if len(raw) != PASS_LENGTH or raw[0] != PASS_VERSION or _b64url(raw) != pass_:
        return None
    return raw


def pass_expiry(pass_: str) -> Optional[int]:
    """When the pass runs out (`exp`, seconds since the epoch), or None when it isn't a version 1 pass."""
    raw = _pass_bytes(pass_)
    return int.from_bytes(raw[_PASS_EXP], "big") if raw is not None else None


def _pass_fits(pass_: Any, token: str) -> bool:
    """Whether `pass_` is a well-formed pass for exactly this token (the relay checks the HMAC; this keeps a pass
    for another phone from being stored and sent)."""
    raw = _pass_bytes(pass_)
    return raw is not None and isinstance(token, str) and hmac.compare_digest(
        raw[_PASS_TOKEN_HASH], hashlib.sha256(token.encode("utf-8")).digest())


# -- settings ---------------------------------------------------------------------------------------------------

def settings(config: Any) -> Mapping:
    """`plugins.entries.hervi.settings` from a profile's config (a plain dict), or {}."""
    value: Any = config
    for part in ("plugins", "entries", PLUGIN_NAME, "settings"):
        value = value.get(part) if isinstance(value, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def switch_state(config: Any, key: str, name: str) -> tuple:
    """`(on, why)` for the boolean setting `plugins.entries.hervi.settings.<key>` (true, "true", "on", "yes" or 1
    is on; unset, false, null, "false", "off", "no", "0", "" and 0 are off). `name` is what the setting turns on,
    for the sentence about an unreadable value. Push and Health share it."""
    setting = f"plugins.entries.{PLUGIN_NAME}.settings.{key}"
    entries = settings(config)
    if key not in entries:
        return False, f"{setting} isn't set (off by default)"
    value = entries.get(key)
    if value is True or (isinstance(value, int) and not isinstance(value, bool) and value == 1):
        return True, f"{setting} is on"
    if isinstance(value, str) and value.strip().lower() in _ON:
        return True, f"{setting} is on"
    if value is False or value is None or (isinstance(value, int) and value == 0) or (
            isinstance(value, str) and value.strip().lower() in _OFF):
        return False, f"{setting} is off"
    return False, f"{setting} isn't true or false, so {name} is off"


def switch(config: Any) -> tuple:
    """`(on, why)`: the household's switch, `plugins.entries.hervi.settings.push` (true, "true", "on" or 1)."""
    return switch_state(config, "push", "push")


@dataclass(frozen=True)
class Relay:
    """Where pushes go: the relay's base address, its `/v1/notify` URL, its host, and what's wrong with it."""

    base: str
    notify_url: str = ""
    host: str = ""
    #: Why it can't be used; "" when it can.
    problem: str = ""
    configured: bool = False


def relay(config: Any, contract: PushContract) -> Relay:
    """The relay for this profile: `push_relay`, else the contract's `default_relay`."""
    raw = settings(config).get("push_relay")
    configured = raw is not None and not (isinstance(raw, str) and not raw.strip())
    if not configured:
        raw = contract.default_relay
    if not isinstance(raw, str):
        return Relay("", problem=f"{RELAY_SETTING} isn't an address", configured=True)
    base = raw.strip()
    problem, host = relay_problem(base)
    notify_url = "" if problem else base.rstrip("/") + contract.notify_path
    return Relay(base, notify_url, host, problem, configured)


def relay_problem(url: str) -> tuple:
    """`(problem, host)` for a relay address: https, or http only to this computer (for tests); no user, query
    or fragment."""
    try:
        parts = urlsplit(url)
        hostname, port = parts.hostname or "", parts.port
    except ValueError:
        return f"{RELAY_SETTING} isn't an address", ""
    host = hostname + (f":{port}" if port else "")
    if not hostname or parts.scheme not in ("https", "http"):
        return f"{RELAY_SETTING} must be an https address", host
    if parts.username or parts.password or parts.query or parts.fragment:
        return f"{RELAY_SETTING} must be a plain https address (no user, query or fragment)", host
    if parts.scheme == "http" and not is_loopback(hostname):
        return f"{RELAY_SETTING} must be https (http only to this computer, for tests)", host
    return "", host


def is_loopback(hostname: str) -> bool:
    if hostname.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname.strip("[]")).is_loopback
    except ValueError:
        return False


# -- the gating matrix ------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Chat:
    """What the bridge saw of the chat an event belongs to, as plain values."""

    #: A process that serves dashboard chats (`hermes serve`), not a compute-host or plugin-host child.
    dashboard: bool = False
    sid: str = ""
    #: `_sessions[sid]` exists.
    found: bool = False
    source: str = ""
    #: The chat's top-level agent's session id.
    agent_session_id: str = ""
    #: The lineage root: the id the app lists the chat under ("" when it couldn't be read).
    chat_id: str = ""
    #: Clients attached to the chat that answer server requests; None when this Hermes can't tell.
    answering: Optional[int] = None


@dataclass(frozen=True)
class Decision:
    send: bool
    #: Why nothing is sent ("" when it is): fixed words, never an id.
    reason: str = ""


# Why nothing is sent (the log says these; they never carry an id).
NO_KIND = "nothing to notify"
NOT_FINISHED = "the turn didn't finish"
NOT_DASHBOARD = "not the dashboard process"
NO_CHAT = "no dashboard chat"
NOT_HERVI = "not a Hervi chat"
SUB_AGENT = "a sub-agent's event"
NO_CHAT_ID = "no chat id"
CANT_TELL = "can't tell whether the app is attached"
ATTACHED = "the app is attached"
PUSH_OFF = "push is off"
NO_RELAY = "the relay address can't be used"
NO_DEVICES = "no phone registered"


def decide(kind: Optional[str], chat: Chat, *, push_on: bool, relay_ok: bool,
           devices: Union[int, Callable[[], int]], session_id: Optional[str] = None,
           finished: bool = True) -> Decision:
    """Whether an event notifies, and if not, why (the first gate that fails, cheapest first).

    `kind` is the push kind (None for an event that never notifies). `session_id` is the event's own session id:
    it must be the chat's top-level agent's (sub-agents never notify); None skips that check (a phone-tool card
    is on the phone whichever agent asked). `devices` is a count, or a callable the matrix calls last.
    """
    if kind not in KINDS:
        return Decision(False, NO_KIND)
    if not finished:
        return Decision(False, NOT_FINISHED)
    if not chat.dashboard:
        return Decision(False, NOT_DASHBOARD)
    if not chat.sid or not chat.found:
        return Decision(False, NO_CHAT)
    if chat.source != "hervi":
        return Decision(False, NOT_HERVI)
    if session_id is not None and (not session_id or session_id != chat.agent_session_id):
        return Decision(False, SUB_AGENT)
    if chat.answering is None:
        return Decision(False, CANT_TELL)
    if chat.answering > 0:
        return Decision(False, ATTACHED)
    if not chat.chat_id:
        return Decision(False, NO_CHAT_ID)
    if not push_on:
        return Decision(False, PUSH_OFF)
    if not relay_ok:
        return Decision(False, NO_RELAY)
    count = devices() if callable(devices) else devices
    if not count:
        return Decision(False, NO_DEVICES)
    return Decision(True)


# -- jobs and debouncing ----------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Job:
    """One notify request for one phone. Its repr shows only the kind: the rest never goes to a log."""

    kind: str
    device_id: str = field(repr=False)
    #: The relay's `/v1/notify` URL.
    url: str = field(repr=False)
    token: str = field(repr=False)
    environment: str = field(repr=False)
    tag: str = field(repr=False)
    rid: str = field(repr=False)
    ttl_s: int = field(repr=False)
    #: The phone's relay pass, when it has one.
    pass_: Optional[str] = field(default=None, repr=False)

    def body(self) -> dict:
        """The `relay.notify` request: exactly what leaves home."""
        body = {"token": self.token, "environment": self.environment, "kind": self.kind, "tag": self.tag,
                "rid": self.rid, "ttl_s": self.ttl_s}
        if self.pass_ is not None:
            body["pass"] = self.pass_
        return body


def build_jobs(contract: PushContract, devices: Mapping[str, Mapping], kind: str, chat_id: str, ttl_s: int,
               url: str) -> list:
    """One job per phone, oldest registration first, with that phone's tag of the chat and its rid."""
    jobs = []
    ordered = sorted(devices.items(), key=lambda item: (item[1].get("added_at") or 0, item[0]))
    for device_id, device in ordered:
        job = Job(kind=kind, device_id=device_id, url=url, token=device["token"],
                  environment=device["environment"], tag=chat_tag(device["key"], chat_id),
                  rid=registration_tag(device["key"]), ttl_s=int(ttl_s), pass_=device.get("pass"))
        if contract.valid(contract.notify_request, job.body()):
            jobs.append(job)
    return jobs


class Debouncer:
    """At most one push per (device, tag, kind) every `window_s` seconds (in memory, this process only)."""

    def __init__(self, window_s: float, clock: Callable[[], float] = time.monotonic):
        self.window_s = float(window_s)
        self.clock = clock
        self._last: dict = {}
        self._lock = threading.Lock()

    def allow(self, key: tuple) -> bool:
        now = self.clock()
        with self._lock:
            for old in [k for k, at in self._last.items() if now - at >= self.window_s]:
                del self._last[old]
            if key in self._last:
                return False
            self._last[key] = now
            return True


# -- the device registry ----------------------------------------------------------------------------------------

#: Serializes this copy's read-modify-writes; the lock file serializes them across processes and copies.
_REGISTRY_LOCK = threading.RLock()
LOCK_FILE = ".hervi-push.lock"


class Registry:
    """The phones registered for push in one profile, in Hermes's plugin state (`push_devices`).

    Each entry is `{token, environment, key, app_version, added_at, refreshed_at, last_outcome, last_at}` under
    the phone's device id, plus `pass` (the relay pass for that token) and `pass_refused` (the relay turned the
    phone's pass, or its lack of one, down) when there are any. Entries that don't fit the contract's formats, or
    weren't refreshed for
    `limits.device_stale_days`, are left out when read and dropped on the next write.
    """

    def __init__(self, state: Any, contract: PushContract, *, clock: Callable[[], float] = time.time):
        self.state = state
        self.contract = contract
        self.clock = clock

    def devices(self) -> dict:
        """The usable registrations: `{device_id: entry}`."""
        return self._usable(self.state.get(STATE_KEY, {}))

    def count(self) -> int:
        return len(self.devices())

    def has(self, device_id: str) -> bool:
        return device_id in self.devices()

    def last(self) -> Optional[dict]:
        """The latest send's `{outcome, at}` (any phone, including one since removed), or None."""
        value = self.state.get(LAST_KEY, None)
        if isinstance(value, Mapping) and isinstance(value.get("outcome"), str) and _is_time(value.get("at")):
            return {"outcome": value["outcome"], "at": int(value["at"])}
        return None

    def pass_state(self, device_id: str) -> str:
        """How the phone's pass stands: `missing` (no phone or no pass), `refused`, `expired` or `ok`."""
        entry = self.devices().get(device_id)
        if entry is None or "pass" not in entry:
            return "missing"
        if entry.get("pass_refused"):
            return "refused"
        expiry = pass_expiry(entry["pass"])
        if expiry is None or expiry <= self.clock():
            return "expired"
        return "ok"

    def register(self, device_id: str, token: str, environment: str, key: str, app_version: str,
                 pass_: Optional[str] = None) -> None:
        """Adds or refreshes a phone. The same token under another id is that phone's old registration (it goes);
        past the cap, the least recently refreshed phone goes.

        A `pass_` for this token is stored and clears any refusal; one that isn't a pass for this token is ignored
        as if none came. With no pass, the same token keeps its old pass (and refusal); a new token has none."""
        now = int(self.clock())
        cap = self.contract.limits.max_devices_per_profile

        def change(devices: dict) -> dict:
            previous = devices.get(device_id) or {}
            for other in [other for other, entry in devices.items() if other != device_id and
                          entry.get("token") == token]:
                del devices[other]
            entry = {"token": token, "environment": environment, "key": key, "app_version": app_version,
                     "added_at": previous.get("added_at", now) if previous.get("key") == key else now,
                     "refreshed_at": now}
            if previous.get("token") == token and previous.get("key") == key:
                entry["last_outcome"] = previous.get("last_outcome")
                entry["last_at"] = previous.get("last_at")
            if _pass_fits(pass_, token):
                entry["pass"] = pass_
            elif previous.get("token") == token:
                if "pass" in previous:
                    entry["pass"] = previous["pass"]
                if previous.get("pass_refused"):
                    entry["pass_refused"] = True
            devices[device_id] = entry
            while len(devices) > cap:
                oldest = min((other for other in devices if other != device_id),
                             key=lambda other: (devices[other].get("refreshed_at") or 0, other))
                del devices[oldest]
            return devices

        self._update(change)

    def unregister(self, device_id: str) -> bool:
        """Forgets a phone; True when it was registered."""
        removed: list = []

        def change(devices: dict) -> dict:
            if devices.pop(device_id, None) is not None:
                removed.append(device_id)
            return devices

        self._update(change)
        return bool(removed)

    def record(self, device_id: str, token: str, outcome: str, environment: Optional[str] = None,
               carried_pass: bool = False) -> str:
        """Records what the relay said for a phone, if it still has `token`: `gone` removes it, an `environment`
        corrects it, `pass_needed` (or `rejected` for a request that carried a pass) marks the pass refused (the
        phone stays; it renews or attests again), and a `sent` that carried the pass clears that mark. Returns `removed`, `corrected`, `recorded` or `missing`."""
        now = int(self.clock())
        result = ["missing"]

        def change(devices: dict) -> dict:
            entry = devices.get(device_id)
            if entry is None or entry.get("token") != token:
                return devices
            if outcome == "gone":
                del devices[device_id]
                result[0] = "removed"
                return devices
            if environment in ENVIRONMENTS and environment != entry.get("environment"):
                entry["environment"] = environment
                result[0] = "corrected"
            else:
                result[0] = "recorded"
            if outcome == "pass_needed" or (outcome == "rejected" and carried_pass):
                entry["pass_refused"] = True
            elif outcome == "sent" and carried_pass:
                entry.pop("pass_refused", None)
            entry["last_outcome"], entry["last_at"] = outcome, now
            return devices

        self._update(change, last={"outcome": outcome, "at": now})
        return result[0]

    # -- internals ----------------------------------------------------------------------------------------------

    def _usable(self, raw: Any) -> dict:
        if not isinstance(raw, Mapping):
            return {}
        horizon = self.clock() - self.contract.limits.device_stale_days * DAY_S
        contract = self.contract
        usable = {}
        for device_id, entry in raw.items():
            if not (contract.format_ok("device_id", device_id) and isinstance(entry, Mapping)):
                continue
            if not (contract.format_ok("token", entry.get("token")) and contract.format_ok("key", entry.get("key"))
                    and entry.get("environment") in ENVIRONMENTS and _is_time(entry.get("refreshed_at"))):
                continue
            if entry["refreshed_at"] < horizon:
                continue
            kept = copy.deepcopy(dict(entry))
            if not _pass_fits(kept.get("pass"), kept["token"]):
                kept.pop("pass", None)
            if kept.get("pass_refused") is not True:
                kept.pop("pass_refused", None)
            usable[device_id] = kept
        return usable

    def _update(self, change: Callable[[dict], dict], last: Optional[dict] = None) -> None:
        with self._locked():
            devices = change(self._usable(self.state.get(STATE_KEY, {})))
            self.state.set(STATE_KEY, devices)
            if last is not None:
                self.state.set(LAST_KEY, last)

    @contextlib.contextmanager
    def _locked(self):
        with _REGISTRY_LOCK:
            folder = getattr(self.state, "data_dir", None)
            if fcntl is None or folder is None:
                yield
                return
            folder = Path(folder)
            folder.mkdir(parents=True, exist_ok=True)
            with open(folder / LOCK_FILE, "a+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------------------------------------------

def _is_time(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0


def _mapping(data: Any, key: str) -> Mapping:
    value = data.get(key) if isinstance(data, Mapping) else None
    if not isinstance(value, Mapping):
        raise PushContractError(f"has no {key}")
    return value


def _text(data: Mapping, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise PushContractError(f"has no {key}")
    return value


def _count(value: Any, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PushContractError(f"{key} is not a count")
    return value
