"""Session-authorized `plugin.hervi.push.*` RPCs. The contract defines the inner bodies.

Hermes authenticates the caller and checks session:control and session ownership for a named session.
The plugin refuses calls without that host-supplied session id, then validates the body:

- the body is at most `body_limit(route)` (`limits.max_route_body_bytes`, or `max_attest_body_bytes` for attest and
  renew), JSON, and fits the route's request schema, else 400
  `{detail: invalid}`; anything unexpected is 500 `{detail: unavailable}`; a request the guard refuses is 401;
- `status` answers `{schema_version, push: on|off, registered}`: the household's switch in this profile and
  whether this phone is registered;
- `register` stores the phone (token, environment, key, app version, and its pass when it sends one) only while
  the switch is on, and answers the status;
- `unregister` forgets the phone whatever the switch says, and answers the status;
- the status answers carry `pass` (`missing`, `ok`, `expired` or `refused`: the asking phone's relay pass);
- `challenge`, `attest` and `renew` are the phone's way to the relay's App Attest routes (the phone never talks to
  the relay): the body goes to the relay unchanged and the answer is always code 200 `{status, challenge|pass}`
  with `status` ok, rejected, throttled, failed, `off` (the switch is off or the relay's address can't be used:
  the relay is never called) or `unreachable` (the relay never answered).

Every id travels in the body, never the method, so no logged method carries one. The log gets the route, the
status, the time taken and, for the three relay routes, the outcome word: never a challenge, pass, attestation,
assertion, key id, token or the relay's address.

An RPC can change only the calling profile's plugin state and cannot read back tokens or keys.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Mapping, Optional

from . import bridge as default_bridge
from . import push
from . import relay as default_relay
from .push import PushContract, Registry

logger = logging.getLogger("hermes_plugins.hervi")

INVALID = {"detail": "invalid"}
UNAVAILABLE = {"detail": "unavailable"}
UNAUTHORIZED = {"detail": "Unauthorized"}


#: The routes that forward to the relay: the contract's `relay` entry and the answer field for each.
RELAY_ROUTES = {"challenge": ("attest_challenge", "challenge"), "attest": ("attest", "pass"),
                "renew": ("renew", "pass")}
#: The routes whose body may be an attestation or assertion (`limits.max_attest_body_bytes`).
LARGE_ROUTES = ("attest", "renew")


def body_limit(route: str, contract: Optional[PushContract] = None) -> int:
    limits = (contract or push.bundled()).limits
    return limits.max_attest_body_bytes if route in LARGE_ROUTES else limits.max_route_body_bytes


def handler(route: str) -> Callable:
    """Keep the host-authorized session id separate from the untrusted RPC params."""
    def rpc(params: Any, *, session_id: Optional[str] = None, **_kwargs: Any) -> dict:
        if not isinstance(session_id, str) or not session_id.strip():
            return {"code": 401, "body": dict(UNAUTHORIZED)}
        if (not isinstance(params, dict) or set(params) != {"session_id", "body"}
                or params["session_id"] != session_id or not isinstance(params["body"], dict)):
            return {"code": 400, "body": dict(INVALID)}
        try:
            body = json.dumps(params["body"], separators=(",", ":"), allow_nan=False).encode()
        except (ValueError, TypeError, RecursionError):
            return {"code": 400, "body": dict(INVALID)}
        code, payload = serve(route, body)
        return {"code": code, "body": payload}

    return rpc


def serve(route: str, body: Optional[bytes], *, bridge: Any = default_bridge) -> tuple:
    """`(code, JSON body)` for one authorized request. Never raises."""
    started = time.monotonic()
    try:
        contract = push.bundled()
        status, payload = handle(contract, route, body, config=bridge.read_config(),
                                 registry=Registry(bridge.plugin_state(), contract))
    except Exception as error:
        from .tools import _where

        logger.warning("Hervi push route %s: internal error %s", _name(route), _where(error))
        status, payload = 500, dict(UNAVAILABLE)
    outcome = payload.get("status") if route in RELAY_ROUTES and isinstance(payload, dict) else None
    logger.info("Hervi push route %s: %d after %.2f s%s", _name(route), status, time.monotonic() - started,
                f", {outcome}" if outcome in OUTCOMES else "")
    return status, payload


#: The words the log may carry for a relay route's outcome.
OUTCOMES = ("ok", "rejected", "throttled", "failed", "off", "unreachable")


def handle(contract: PushContract, route: str, body: Optional[bytes], *, config: Mapping,
           registry: Registry, forward: Optional[Callable[..., tuple]] = None) -> tuple:
    """`(HTTP status, JSON body)` for a request the guard admitted (no Hermes here)."""
    if route not in push.ROUTES:
        return 400, dict(INVALID)
    request = _parse(contract, route, body)
    if request is None:
        return 400, dict(INVALID)
    if route in RELAY_ROUTES:
        return _forward(contract, route, request, config, forward or default_relay.forward)
    # "on" only when pushes can actually go out: the household's switch, and a usable relay address (a bad
    # push_relay would otherwise read "on" on the phone while nothing is ever sent; hervi status says why).
    on = push.switch(config)[0] and not push.relay(config, contract).problem
    device_id = request["device_id"]
    if route == "register" and on:
        registry.register(device_id, request["token"], request["environment"], request["key"],
                          request["app_version"], pass_=request.get("pass"))
    elif route == "unregister":
        registry.unregister(device_id)
    return 200, {"schema_version": contract.schema_version, "push": "on" if on else "off",
                 "registered": registry.has(device_id), "pass": registry.pass_state(device_id)}


def _forward(contract: PushContract, route: str, request: dict, config: Mapping,
             forward: Callable[..., tuple]) -> tuple:
    """A relay route: `off` when the switch is off or the relay can't be used, else the relay's answer."""
    relay = push.relay(config, contract)
    if not push.switch(config)[0] or relay.problem:
        return 200, {"status": "off"}
    key, field = RELAY_ROUTES[route]
    status, extra = forward(relay.base.rstrip("/") + contract.data["relay"][key]["path"], request, contract)
    if status != "ok":
        return 200, {"status": status}
    if not contract.format_ok(field, extra.get(field)):
        return 200, {"status": "failed"}
    return 200, {"status": "ok", field: extra[field]}


def _parse(contract: PushContract, route: str, body: Optional[bytes]) -> Optional[dict]:
    if not isinstance(body, (bytes, bytearray)) or not body or len(body) > body_limit(route, contract):
        return None
    try:
        value = json.loads(bytes(body).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(value, dict) or not contract.valid(contract.route(route).get("request"), value):
        return None
    return value


def _name(route: Any) -> str:
    return route if route in push.ROUTES else "?"
