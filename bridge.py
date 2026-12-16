"""Hervi's boundary with the public Hermes plugin API. All imports are lazy.

Hermes authenticates the session and routes plugin.request. Client labels describe
the wire protocol a viewer speaks; they are not credentials or user consent.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

PLUGIN_ID = "hervi"
REQUEST_NAME = "phone_tool"
DEFAULT_TOOL_CALL_CAP_S = 420.0
monotonic = time.monotonic

REFUSE_NO_SESSION = "no local gateway chat is bound to this turn"
REFUSE_NOT_HERVI = "the chat isn't from the Hervi app"
REFUSE_VIEWERS = "the chat needs one connected Hervi viewer"
REFUSE_BACKGROUND = "not a foreground client turn"


@dataclass(frozen=True)
class Probe:
    ok: bool
    missing: str = ""


@dataclass(frozen=True)
class Turn:
    sid: str = ""
    refusal: str = ""


def probe(ctx: Any) -> Probe:
    """Decline unsupported hosts. Never attempt a legacy transport."""
    if not callable(getattr(ctx, "request_client", None)):
        return Probe(False, "ctx.request_client")
    try:
        from gateway.session_context import get_session_env
        from hermes_cli.plugin_rpc import PluginClientRequestError
        from hermes_cli.plugin_session import (
            fork_origin, in_delegated_child, session_client, session_source,
            session_viewers, turn_client, turn_origin,
        )
    except ImportError as error:
        return Probe(False, error.name or "the plugin session API")
    for api in (get_session_env, PluginClientRequestError, fork_origin, in_delegated_child,
                session_client, session_source, session_viewers, turn_client, turn_origin):
        if not callable(api):
            return Probe(False, "the plugin session API")
    return Probe(True)


def probe_push(ctx: Any) -> Probe:
    if not callable(getattr(ctx, "register_rpc", None)):
        return Probe(False, "ctx.register_rpc")
    try:
        from hermes_cli.plugins_state import PluginState
    except ImportError:
        return Probe(False, "hermes_cli.plugins_state")
    return Probe(callable(PluginState), "" if callable(PluginState) else "PluginState")


def _mobile(client: Any) -> bool:
    return isinstance(client, dict) and client.get("name") == PLUGIN_ID and client.get("kind") == "mobile"


def _hervi_session() -> bool:
    """The creator of a local GUI session. Hosted plugins without a local context fail closed."""
    from hermes_cli.plugin_session import session_client, session_source

    return session_source() == "gui" and _mobile(session_client())


def _chat():
    """Resolve the calling conversation, never an id from tool arguments or another profile.

    A local chat id is stable across compression. The current agent id is
    separate and must match an event before that event can trigger a push.
    """
    from gateway.session_context import get_session_env
    from hermes_cli.plugin_session import (
        fork_origin, in_delegated_child, session_viewers, turn_client, turn_origin,
    )

    if not _hervi_session():
        return Turn(refusal=REFUSE_NOT_HERVI), None
    if in_delegated_child() or fork_origin() or turn_origin() or not _mobile(turn_client()):
        return Turn(refusal=REFUSE_BACKGROUND), None
    sid = get_session_env("HERMES_SESSION_CHAT_ID", "")
    if get_session_env("HERMES_SESSION_PLATFORM", "") != "local" or not isinstance(sid, str) or not sid.strip():
        return Turn(refusal=REFUSE_NO_SESSION), None
    viewers = session_viewers()
    return Turn(sid), viewers if isinstance(viewers, list) else None


def current_turn() -> Turn:
    turn, viewers = _chat()
    if not turn.refusal and (not viewers or len(viewers) != 1 or not _mobile(viewers[0])):
        return Turn(turn.sid, REFUSE_VIEWERS)
    return turn


def push_chat() -> Any:
    from gateway.session_context import get_session_env
    from .push import Chat

    turn, viewers = _chat()
    if turn.refusal:
        return Chat()
    return Chat(chat_id=turn.sid, agent_session_id=get_session_env("HERMES_SESSION_ID", ""),
                viewers=len(viewers) if viewers is not None else None)


def ask(request_client: Callable, sid: str, params: dict, timeout: float) -> tuple[Any, float]:
    """One session-scoped request. No retry or replay after a viewer disconnects."""
    from hermes_cli.plugin_rpc import PluginClientRequestError

    started = monotonic()
    try:
        answer = request_client(sid, REQUEST_NAME, params, timeout=timeout)
    except PluginClientRequestError:
        # A viewer's error message may quote personal data. Never log or forward it.
        answer = None
    return answer, monotonic() - started


def plugin_state() -> Any:
    from hermes_cli.plugins_state import PluginState

    return PluginState(PLUGIN_ID)


def read_config() -> dict:
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
        return config if isinstance(config, dict) else {}
    except Exception:
        return {}


def tool_call_cap() -> Optional[float]:
    """Budget from public profile configuration. Hermes enforces its own deadline."""
    timeouts = read_config().get("timeouts")
    tools = timeouts.get("tools") if isinstance(timeouts, dict) else None
    if isinstance(tools, dict):
        for key in ("sequential_call", "concurrent_batch"):
            value = tools.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                return float(value) if value > 0 else None
    return DEFAULT_TOOL_CALL_CAP_S


def hermes_version() -> str:
    """Display only. Hermes itself enforces the manifest version range."""
    try:
        from hermes_cli.version_info import hermes_user_agent

        return hermes_user_agent().partition("/")[2] or "unknown"
    except Exception:
        return "unknown"
