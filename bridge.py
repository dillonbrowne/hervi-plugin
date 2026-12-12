"""The only module that touches Hermes internals. Every import of Hermes is here, inside a function.

No official plugin API lets a plugin ask the connected app something (docs/UPSTREAM_PLUGIN_REQUESTS.md proposes
one). These internals do, unchanged in Hermes 0.22.5 and 0.23.0:

- `tui_gateway.contracts.registry.server_request(...)` declares a new server-request kind at runtime; the
  `SERVER_REQUESTS` table it fills is what `server_requests.send` checks and what `client.capabilities` lists, so
  the Hervi app can tell the plugin is there.
- `gateway.session_context.get_session_env("HERMES_UI_SESSION_ID")` is the chat's runtime session id during a
  dashboard turn (`tui_gateway/prompt_turn.py` binds it; tool threads inherit it).
- `tui_gateway.server._sessions[sid]["source"]` is `"hervi"` for chats the Hervi app started.
- `tui_gateway.server_requests.send(method, sid, params, timeout=...)` writes the request to the chat's attached
  clients, keeps it in `open_requests` for a reconnecting phone, and blocks for the answer: a dict for a
  `request.answer` / result frame, `None` for a timeout (with `request.cancel`), a cancel or an error frame.
- `agent.tool_executor._resolve_sequential_tool_timeout()` (or the `agent.deadline.resolve_timeout` it wraps) is
  Hermes's limit on one tool call.

For push notifications:

- `tui_gateway.server._sessions[sid]["agent"]` is the chat's top-level agent: its `session_id` tells a sub-agent's
  event apart, and `_conversation_root_id()` is the chat's lineage root (the id the Hervi app lists it under).
- `tui_gateway.server._session_answering_clients(sid)` (from `tui_gateway.session_transports`) lists the clients
  attached to the chat that answer server requests: the plugin pushes only when it's empty. It's looked up in
  `sys.modules` when an event fires, never imported.
- `hermes_cli.plugins_state.PluginState("hervi")` is the profile's plugin state (positional: 0.23.0 renamed the
  second argument); the same file in the dashboard, a plugin host child and the CLI.
- `hermes_cli.plugin_host_http_auth.admitted_for_sensitive_route(request)` is the dashboard's own guard for
  sensitive routes (`_require_token`), which a plugin host child gets as request-local state from its parent.

`probe()` checks the names at register; if one is missing the plugin registers no tools. `probe_push()` does the
same for the push hooks. `requires_hermes` in plugin.yaml keeps the plugin to the releases it's tested on.
"""

import importlib
import os
import sys
import time
import warnings
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

METHOD = "hervi.phone_tool"
DOC = ("Hervi phone tool: ask the Hervi app to do one thing on the person's iPhone (reminders, calendar, weather, "
       "location) after they tap Allow. The answer is {status: ok|declined|failed, schema, call_id, ...}. "
       "Declared at runtime by the hervi plugin.")
HERVI_SOURCE = "hervi"
DASHBOARD_MODULE = "tui_gateway.server"
SESSION_ID_VAR = "HERMES_UI_SESSION_ID"
SESSION_SOURCE_VAR = "HERMES_SESSION_SOURCE"
#: Set in a `dashboard.turn_isolation` compute-host child: the turn runs away from the phone's socket.
COMPUTE_HOST_ENV = "HERMES_COMPUTE_HOST_CHILD"
#: Set in a `plugins.isolation: host` plugin host: plugin code runs away from the dashboard.
PLUGIN_HOST_ENV = "HERMES_PLUGIN_HOST_PROCESS"
#: Hermes's default limit on one tool call (`timeouts.tools.sequential_call`, else `concurrent_batch`).
DEFAULT_TOOL_CALL_CAP_S = 420.0
#: The clock `ask` measures the wait with (tests replace it).
monotonic = time.monotonic

#: Every internal the plugin uses, by module: probed at register.
INTERNALS = (
    ("tui_gateway.contracts.registry", ("SERVER_REQUESTS", "server_request", "validate_params")),
    ("tui_gateway.contracts.base", ("Result",)),
    ("tui_gateway.contracts.server_requests", ("ServerRequestParams",)),
    ("tui_gateway.server_requests", ("send", "resolve_response", "open_requests")),
    ("gateway.session_context", ("get_session_env",)),
)
#: What the push hooks need beyond INTERNALS: probed at register (the dashboard server itself never is).
PUSH_INTERNALS = (
    ("hermes_cli.plugins_state", ("PluginState",)),
)
PLUGIN_ID = "hervi"
#: `_session_answering_clients` lives here and the dashboard server re-exports it.
SESSION_TRANSPORTS_MODULE = "tui_gateway.session_transports"
ANSWERING_CLIENTS = "_session_answering_clients"

# Why a call can't reach a phone (the handler answers not_available; these go to the log only).
REFUSE_COMPUTE_HOST = "dashboard.turn_isolation runs this turn in a compute-host child"
REFUSE_PLUGIN_HOST = "plugins.isolation runs this plugin in a plugin host"
REFUSE_NO_DASHBOARD = "not a dashboard chat (hermes serve isn't this process)"
REFUSE_NO_SESSION = "no dashboard chat is bound to this turn"
REFUSE_NOT_HERVI = "the chat isn't from the Hervi app"


@dataclass(frozen=True)
class Probe:
    """Whether this Hermes has every internal the plugin uses."""

    ok: bool
    #: The first missing module or name ("" when ok).
    missing: str = ""
    version: str = "unknown"


@dataclass(frozen=True)
class Turn:
    """The chat a tool call belongs to, or why there is none that phone tools can reach."""

    sid: str = ""
    source: str = ""
    #: Why the call can't reach a phone; "" when it can.
    refusal: str = ""


def probe() -> Probe:
    """Imports each internal module and checks the names the plugin uses."""
    return _probe(INTERNALS)


def probe_push() -> Probe:
    """`probe()` for the push hooks' extra internals."""
    return _probe(PUSH_INTERNALS)


def _probe(internals: tuple) -> Probe:
    version = hermes_version()
    for module_name, names in internals:
        try:
            module = importlib.import_module(module_name)
        except Exception:
            return Probe(False, module_name, version)
        for name in names:
            if not hasattr(module, name):
                return Probe(False, f"{module_name}.{name}", version)
    return Probe(True, "", version)


def ensure_contract() -> bool:
    """Declares the `hervi.phone_tool` server request in this process, once. True when this call declared it.

    Idempotent and race-safe: plugins load once per profile home and are re-imported for each, so a second load
    finds the method already declared (or loses the race to declare it, which `_declare` reports as a
    RuntimeError) and leaves it alone. Runs at register rather than at import for the same reason."""
    from tui_gateway.contracts import registry

    if METHOD in registry.SERVER_REQUESTS:
        return False
    from tui_gateway.contracts.base import Result
    from tui_gateway.contracts.server_requests import ServerRequestParams

    params, result = _models(ServerRequestParams, Result)
    try:
        registry.server_request(METHOD, params=params, result=result, doc=DOC)
    except RuntimeError:
        if METHOD not in registry.SERVER_REQUESTS:
            raise
        return False
    return True


def _models(params_base: Any, result_base: Any) -> Tuple[Any, Any]:
    """The request's params and result models. `session_id` is on the params base and `send` adds it."""
    with warnings.catch_warnings():
        # `schema` is the contract's key; it shadows only pydantic's deprecated BaseModel.schema() on this class.
        warnings.filterwarnings("ignore", message=r".*Field name \"schema\".*shadows.*")

        class HerviPhoneToolParams(params_base):
            schema: int
            call_id: str
            tool: str
            arguments: Dict[str, Any]
            timeout_s: int
            expires_at: float

        class HerviPhoneToolResult(result_base):
            # Hermes never checks a server request's result; the plugin checks the answer itself.
            model_config = {"extra": "allow"}
            status: str

    return HerviPhoneToolParams, HerviPhoneToolResult


def method_registered() -> bool:
    """Whether `hervi.phone_tool` is declared in this process."""
    try:
        from tui_gateway.contracts import registry

        return METHOD in registry.SERVER_REQUESTS
    except Exception:
        return False


def in_dashboard_process() -> bool:
    """The tools' `check_fn`: true only in a process that serves dashboard chats (`hermes serve`), so the CLI,
    cron and messaging processes never offer them."""
    return DASHBOARD_MODULE in sys.modules


def current_turn() -> Turn:
    """The Hervi chat this tool call runs in, or the reason phone tools can't reach a phone from here."""
    if os.environ.get(COMPUTE_HOST_ENV) == "1":
        return Turn(refusal=REFUSE_COMPUTE_HOST)
    if os.environ.get(PLUGIN_HOST_ENV) == "1":
        return Turn(refusal=REFUSE_PLUGIN_HOST)
    server = sys.modules.get(DASHBOARD_MODULE)
    if server is None:
        return Turn(refusal=REFUSE_NO_DASHBOARD)
    from gateway.session_context import get_session_env

    sid = str(get_session_env(SESSION_ID_VAR, "") or "")
    sessions = getattr(server, "_sessions", None)
    session = sessions.get(sid) if sid and isinstance(sessions, dict) else None
    if not isinstance(session, dict):
        return Turn(sid=sid, refusal=REFUSE_NO_SESSION)
    source = str(session.get("source") or "").strip() or str(get_session_env(SESSION_SOURCE_VAR, "") or "").strip()
    if source and source != HERVI_SOURCE:
        return Turn(sid=sid, source=source, refusal=REFUSE_NOT_HERVI)
    return Turn(sid=sid, source=source)


def push_chat() -> Any:
    """What a push event can see of its chat (`push.Chat`): plain values, nothing held.

    Never trusts the platform in the hook's kwargs or `HERMES_PLATFORM`: the chat must be in the dashboard's
    `_sessions` with source `hervi`. The lineage root is read only for such a chat with no answering client."""
    from .push import Chat

    if os.environ.get(COMPUTE_HOST_ENV) == "1" or os.environ.get(PLUGIN_HOST_ENV) == "1":
        return Chat()
    server = sys.modules.get(DASHBOARD_MODULE)
    if server is None:
        return Chat()
    from gateway.session_context import get_session_env

    sid = str(get_session_env(SESSION_ID_VAR, "") or "")
    sessions = getattr(server, "_sessions", None)
    session = sessions.get(sid) if sid and isinstance(sessions, dict) else None
    if not isinstance(session, dict):
        return Chat(dashboard=True, sid=sid)
    source = str(session.get("source") or "").strip()
    agent = session.get("agent")
    answering = answering_clients(sid)
    root = conversation_root(agent) if source == HERVI_SOURCE and answering == 0 else ""
    return Chat(dashboard=True, sid=sid, found=True, source=source,
                agent_session_id=str(getattr(agent, "session_id", "") or ""), chat_id=root, answering=answering)


def answering_clients(sid: str) -> Optional[int]:
    """How many clients attached to `sid` answer server requests, or None when this Hermes can't tell."""
    lookup = getattr(sys.modules.get(DASHBOARD_MODULE), ANSWERING_CLIENTS, None)
    if not callable(lookup):
        lookup = getattr(sys.modules.get(SESSION_TRANSPORTS_MODULE), ANSWERING_CLIENTS, None)
    if not callable(lookup):
        return None
    try:
        return len(list(lookup(sid) or ()))
    except Exception:
        return None


def conversation_root(agent: Any) -> str:
    """The chat's lineage root (`agent._conversation_root_id()`), else the agent's session id, else ""."""
    try:
        root = agent._conversation_root_id()
    except Exception:
        root = None
    return str(root or getattr(agent, "session_id", "") or "")


def plugin_state() -> Any:
    """The profile's plugin state, `PluginState("hervi")` (the profile is the one this context resolves)."""
    from hermes_cli.plugins_state import PluginState

    return PluginState(PLUGIN_ID)


def route_admitted(request: Any) -> bool:
    """Whether a dashboard route request passes the dashboard's sensitive-route guard. In a plugin host child
    that's the parent's decision, carried as request-local state. False when it can't be checked."""
    try:
        from hermes_cli.plugin_host_http_auth import admitted_for_sensitive_route

        return admitted_for_sensitive_route(request) is True
    except Exception:
        return False


def ask(sid: str, params: Dict[str, Any], timeout: float) -> Tuple[Optional[dict], float]:
    """Sends one `hervi.phone_tool` request to the chat's phone and waits. `(answer, seconds waited)`.

    The answer is the `request.answer` result (a dict), or None: at or past the deadline that's a timeout
    (Hermes sent `request.cancel`); earlier it was cancelled (an interrupt) or answered with an error frame (an app
    without a handler for the method answers -32601), or no attached client answers server requests at all."""
    if not method_registered():
        ensure_contract()
    from tui_gateway import server_requests

    started = monotonic()
    answer = server_requests.send(METHOD, sid, params, timeout=timeout)
    return answer, monotonic() - started


def tool_call_cap() -> Optional[float]:
    """Hermes's limit on one tool call, in seconds (None when unlimited); 420 s when it can't be read."""
    executor = sys.modules.get("agent.tool_executor")
    resolve = getattr(executor, "_resolve_sequential_tool_timeout", None)
    if callable(resolve):
        try:
            return resolve()
        except Exception:
            pass
    try:
        from agent.deadline import resolve_timeout

        batch = resolve_timeout("tools.concurrent_batch", default=DEFAULT_TOOL_CALL_CAP_S,
                                env_var="HERMES_CONCURRENT_TOOL_TIMEOUT_S")
        return resolve_timeout("tools.sequential_call", default=batch)
    except Exception:
        return DEFAULT_TOOL_CALL_CAP_S


def read_config() -> dict:
    """The active profile's config.yaml (read-only), or {} when it can't be read."""
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
        return config if isinstance(config, dict) else {}
    except Exception:
        return {}


def hermes_version() -> str:
    """The Hermes release running here, as `requires_hermes` sees it."""
    try:
        from hermes_cli.plugins_manifest import running_hermes_version

        return str(running_hermes_version() or "unknown")
    except Exception:
        return "unknown"
