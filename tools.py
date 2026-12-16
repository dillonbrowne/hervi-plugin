"""The tool handlers: one per contract tool, each forwarding the call to the chat's phone.

A handler (`handler(args, **kwargs) -> str`, never raises):

1. checks the call runs in a foreground Hervi turn with a single viewer, else `not_available`;
2. checks the arguments against the contract (`checks.clean_arguments`), else `invalid_arguments`;
3. asks the viewer via `ctx.request_client` and waits. Hermes does not replay a request, so there is no
   notification for a card an offline viewer cannot receive;
4. returns the model result for what came back (`results`): the phone's answer, `no_answer` when nothing came by
   the deadline, `not_delivered` when the request settled early with nothing (an interrupt, an error frame from an
   app that doesn't know the method, or no client that answers requests).

The log gets one line per call: the tool, a call id prefix, the session id prefix, the outcome, the time waited
and the argument names. Never an argument value, a result or the phone's clock.
"""

from __future__ import annotations

import logging
import time
import traceback
import uuid
from typing import Any, Callable, Optional

from . import bridge as default_bridge
from . import health
from . import results
from .checks import ArgumentProblem, clean_arguments, phone_tools_enabled
from .contract import Contract, Tool

logger = logging.getLogger("hermes_plugins.hervi")

#: `None` this close to the deadline (or later) is a timeout; earlier, the request settled some other way.
DEADLINE_SLACK_S = 1.0


def available() -> bool:
    # Hermes caches check_fn per profile, not per chat. Verify the actual client in the handler.
    return phone_tools_enabled(default_bridge.read_config())


def make_handler(contract: Contract, tool: Tool, timeout: Callable[[], int], request_client: Callable, *,
                 bridge: Any = default_bridge, clock: Callable[[], float] = time.time) -> Callable[..., str]:
    """The handler for `tool`. `timeout()` gives the wait in seconds at call time (config can change)."""

    def handler(args: Optional[dict] = None, **_kwargs: Any) -> str:
        call_id = uuid.uuid4().hex
        keys = sorted(str(key)[:40] for key in args)[:12] if isinstance(args, dict) else []
        started = time.monotonic()
        sid = ""
        try:
            config = bridge.read_config()
            if not phone_tools_enabled(config):
                _log(tool, call_id, "", "phone tools are off for this profile", 0.0, keys)
                return results.render(results.error(contract, results.NOT_A_HERVI_CHAT))
            turn = bridge.current_turn()
            sid = turn.sid
            if turn.refusal:
                _log(tool, call_id, sid, f"not available: {turn.refusal}", 0.0, keys)
                return results.render(results.error(contract, results.NOT_A_HERVI_CHAT))
            if tool.family == health.FAMILY and not health.switch(config)[0]:
                _log(tool, call_id, sid, "health is off for this profile", 0.0, keys)
                return results.render(results.error(contract, results.HEALTH_OFF))
            try:
                arguments = clean_arguments(contract, tool, args)
            except ArgumentProblem as problem:
                _log(tool, call_id, sid, "invalid arguments", 0.0, keys)
                return results.render(results.error(contract, results.INVALID_ARGUMENTS, detail=str(problem)))
            seconds = int(timeout())
            params = {"schema": contract.schema_version, "call_id": call_id, "tool": tool.name,
                      "arguments": arguments, "timeout_s": seconds,
                      "expires_at": round(clock() + seconds, 3)}
            answer, waited = bridge.ask(request_client, turn.sid, params, seconds)
            if answer is not None:
                model_result, outcome = results.from_answer(contract, tool, answer, call_id)
            elif waited >= seconds - DEADLINE_SLACK_S:
                model_result, outcome = results.error(contract, results.TIMEOUT), "no answer by the deadline"
            else:
                model_result, outcome = results.error(contract, results.SETTLED_EARLY), "settled early with nothing"
            _log(tool, call_id, sid, outcome, waited, keys)
            return results.render(model_result)
        except Exception as error:
            _log(tool, call_id, sid, f"internal error {_where(error)}", time.monotonic() - started, keys,
                 level=logging.WARNING)
            return results.render(results.error(contract, results.EXCEPTION))

    handler.__name__ = f"hervi_phone_tool_{tool.name}"
    handler.__qualname__ = handler.__name__
    handler.__doc__ = f"Forwards {tool.name} to the paired iPhone through the Hervi app."
    return handler


def _log(tool: Tool, call_id: str, sid: str, outcome: str, waited: float, keys: list,
         level: int = logging.INFO) -> None:
    name = health.LOG_NAME if tool.family == health.FAMILY else tool.name  # a Health tool's name says the area
    logger.log(level, "Hervi phone tool %s call %s (chat %s): %s after %.1f s; arguments: %s", name,
               call_id[:8], (sid or "-")[:4], outcome, waited, ", ".join(keys) or "none")


def _where(error: BaseException) -> str:
    """The exception's type and innermost frame (file and line): enough to find it, with no message (a message
    can quote values)."""
    frames = traceback.extract_tb(error.__traceback__)
    if not frames:
        return type(error).__name__
    last = frames[-1]
    return f"{type(error).__name__} at {last.filename.rsplit('/', 1)[-1]}:{last.lineno}"
