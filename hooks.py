"""The push hooks: what turns an event at home into notifications when no app is attached to the chat.

Hermes calls `on_session_end` when a turn ends (a reply, when it completed and wasn't interrupted) and
`on_human_input_request` right before the agent waits for the person (`approval` notifies as approval, `clarify`
as question; a password prompt or any other kind never notifies). `tools.py` calls `phone_tool_waiting` just
before a phone-tool card goes to the phone (an approval, for as long as the card waits).

Each one only decides (`push.decide`, from what `bridge.push_chat` sees, the profile's settings and its device
registry) and queues one job per phone for `relay.Worker`, under a copy of the caller's context: it never sends,
never waits on the network and never raises. Per (phone, tag, kind) it queues at most one job every
`limits.debounce_s` seconds.
"""

from __future__ import annotations

import contextvars
import logging
import threading
from typing import Any, Optional

from . import bridge as default_bridge
from . import push, relay

logger = logging.getLogger("hermes_plugins.hervi")

_debouncer: Optional[push.Debouncer] = None
_warned: set = set()
_lock = threading.Lock()


def on_session_end(**kwargs: Any) -> None:
    """Hermes's `on_session_end`: a reply notifies when the turn completed, wasn't interrupted and didn't fail."""
    finished = kwargs.get("completed") is True and not kwargs.get("interrupted") and not kwargs.get("failed")
    notify("reply", session_id=_text(kwargs.get("session_id")), finished=finished)


def on_human_input_request(**kwargs: Any) -> None:
    """Hermes's `on_human_input_request`: an approval or a quick question waits for the person."""
    notify(push.INPUT_KINDS.get(_text(kwargs.get("kind"))), session_id=_text(kwargs.get("session_id")))


def phone_tool_waiting(timeout_s: Any, *, bridge: Any = default_bridge) -> None:
    """A phone-tool card is about to wait `timeout_s` seconds for the person (from `tools.py`)."""
    notify("approval", session_id=None, ttl_s=timeout_s, bridge=bridge)


def notify(kind: Optional[str], *, session_id: Optional[str] = None, finished: bool = True, ttl_s: Any = None,
           bridge: Any = default_bridge) -> push.Decision:
    """Decides and queues; returns the decision. Never raises."""
    try:
        return _notify(kind, session_id, finished, ttl_s, bridge)
    except Exception as error:
        logger.warning("Hervi push %s: internal error %s", kind or "-", relay._where(error))
        return push.Decision(False, "internal error")


def _notify(kind: Optional[str], session_id: Optional[str], finished: bool, ttl_s: Any,
            bridge: Any) -> push.Decision:
    if kind not in push.KINDS or not finished:  # the cheap gates first: no Hermes lookups at all
        return _skip(kind, push.decide(kind, push.Chat(), push_on=False, relay_ok=False, devices=0,
                                       finished=finished))
    contract = push.bundled()
    chat = bridge.push_chat()
    if chat.found and chat.answering is None:
        _warn_once("answering", "Hervi push is off: this Hermes can't tell whether an app is attached to a chat "
                                "(_session_answering_clients is missing)")
    config = bridge.read_config()
    push_on, _why = push.switch(config)
    target = push.relay(config, contract)
    loaded: list = []

    def devices() -> dict:
        if not loaded:
            loaded.append(push.Registry(bridge.plugin_state(), contract).devices())
        return loaded[0]

    decision = push.decide(kind, chat, push_on=push_on, relay_ok=not target.problem,
                           devices=lambda: len(devices()), session_id=session_id, finished=finished)
    if decision.reason == push.NO_RELAY:
        _warn_once("relay", f"Hervi push is off: {target.problem}")
    if not decision.send:
        return _skip(kind, decision)
    jobs = push.build_jobs(contract, devices(), kind, chat.chat_id, contract.ttl(kind, ttl_s), target.notify_url)
    debouncer = _debounce(contract)
    worker = relay.worker()
    queued = 0
    for job in jobs:
        if debouncer.allow((job.device_id, job.tag, kind)) and worker.enqueue(job, contextvars.copy_context()):
            queued += 1
    logger.info("Hervi push %s: queued for %d of %d phone%s", kind, queued, len(jobs), "" if len(jobs) == 1 else "s")
    return decision


def _skip(kind: Optional[str], decision: push.Decision) -> push.Decision:
    logger.debug("Hervi push %s: not sent (%s)", kind or "-", decision.reason)
    return decision


def _debounce(contract: push.PushContract) -> push.Debouncer:
    global _debouncer
    with _lock:
        if _debouncer is None:
            _debouncer = push.Debouncer(contract.limits.debounce_s)
        return _debouncer


def _warn_once(key: str, message: str) -> None:
    with _lock:
        if key in _warned:
            return
        _warned.add(key)
    logger.warning("%s", message)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""
