"""Checks that need no Hermes: the model's arguments against the contract, the profile's config, the timeout.

- `clean_arguments` validates one call's arguments against the tool's schema (the contract's restricted subset:
  type, enum, minimum, maximum, minLength, maxLength, required, closed objects) and its `x-format`s (real calendar
  dates included). It returns the arguments to forward, lightly normalized, or a plain detail for the model.
- `config_findings` reads a profile's config (a plain dict) for what keeps phone tools from working.
- `effective_timeout` clamps the configured wait to the contract's bounds and Hermes's tool-call limit.

Standard library only. Details never quote argument values (they go back to the model, and they must stay out of
logs), only argument names and what's expected.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional

from .contract import Contract, Tool

TOOLSET = "hervi_phone"
PLUGIN_NAME = "hervi"
#: Local GUI sessions inherit this toolset list unless the client selects its own.
TOOLSET_PLATFORM = "cli"
#: The tool-call limit is this much longer than the plugin's wait, so Hermes never cuts the wait short.
TOOL_CALL_MARGIN_S = 30
MAX_DETAIL = 200

_LOOSE_TIME = re.compile(r"^([0-9]):([0-5][0-9])$")
_FORMAT_HINTS = {
    "day": "today, tomorrow or a date YYYY-MM-DD that exists",
    "time": "a time HH:MM on a 24-hour clock",
    "date": "a date YYYY-MM-DD that exists",
}


class ArgumentProblem(ValueError):
    """The model's arguments don't fit the tool; `str()` is the plain detail the model gets back."""


def clean_arguments(contract: Contract, tool: Tool, arguments: Any) -> dict:
    """The arguments to forward to the phone, checked and normalized; raises `ArgumentProblem`.

    Normalizing: keys set to null are left out, strings are trimmed (an optional one left empty is left out),
    `today`/`tomorrow` and enum values match without regard to case, a time like 9:05 becomes 09:05, and an
    integer may come as 3.0 or "3". Defaults are not filled in: the phone applies them.
    """
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, Mapping):
        raise ArgumentProblem("The arguments must be an object.")
    schema = tool.arguments
    properties = schema.get("properties") or {}
    problems = []
    unknown = sorted(str(key) for key in arguments if key not in properties)
    if unknown:
        problems.append(f"{_names(unknown)} {'is not an argument' if len(unknown) == 1 else 'are not arguments'}"
                        f" of {tool.name}")
    cleaned = {}
    for name, spec in properties.items():
        if name not in arguments or arguments[name] is None:
            continue
        try:
            value = _clean(contract, name, spec, arguments[name])
        except ArgumentProblem as problem:
            problems.append(str(problem))
            continue
        if value is not _ABSENT:
            cleaned[name] = value
    missing = [name for name in schema.get("required") or () if name not in cleaned
               and not any(problem.startswith(f"'{name}' ") for problem in problems)]
    for name in missing:
        problems.append(f"'{name}' is required")
    if problems:
        raise ArgumentProblem(_detail(problems))
    return cleaned


def phone_tools_enabled(config: Mapping[str, Any]) -> bool:
    """An explicit opt-in for clients that implement the Hermes 1.x transport."""
    from .push import switch_state

    return switch_state(config, "phone_tools", "Phone tools")[0]


def config_findings(config: Mapping[str, Any]) -> dict:
    """What the profile's config says about phone tools.

    Returns `{"enabled": (bool, why), "toolset": (state, why), "isolation": [problems], "notes": [notes]}`, where
    the toolset state is `on`, `default` (on, but only because no saved list leaves it out) or `off`.
    """
    config = config if isinstance(config, Mapping) else {}
    return {"enabled": plugin_enabled(config), "toolset": toolset_state(config),
            "isolation": isolation_problems(config), "notes": tool_search_notes(config)}


def plugin_enabled(config: Mapping[str, Any]) -> tuple:
    plugins = _section(config, "plugins")
    disabled = _names_in(plugins.get("disabled"))
    if PLUGIN_NAME in disabled:
        return False, "plugins.disabled lists hervi"
    if PLUGIN_NAME in _names_in(plugins.get("enabled")):
        return True, "plugins.enabled lists hervi"
    return False, "plugins.enabled doesn't list hervi"


def toolset_state(config: Mapping[str, Any]) -> tuple:
    """Whether local chats get the `hervi_phone` toolset by default."""
    if TOOLSET in _names_in(_section(config, "agent").get("disabled_toolsets")):
        return "off", "agent.disabled_toolsets lists hervi_phone"
    saved = _section(config, "platform_toolsets").get(TOOLSET_PLATFORM)
    saved = saved if isinstance(saved, (list, str)) else None  # a string is an older `hermes config set` list
    if saved is not None and TOOLSET in _names_in(saved):
        return "on", "platform_toolsets.cli lists hervi_phone"
    known = _names_in(_section(config, "known_plugin_toolsets").get(TOOLSET_PLATFORM))
    if saved is not None and TOOLSET in known:
        return "off", "a saved toolset list (platform_toolsets.cli) leaves hervi_phone out"
    return "default", "on by default; add hervi_phone to platform_toolsets.cli so a later save keeps it"


def isolation_problems(config: Mapping[str, Any]) -> list:
    """Modes in which a phone tool would run in the wrong process."""
    problems = []
    isolation = str(_section(config, "plugins").get("isolation") or "in_process").strip().lower().replace("-", "_")
    if isolation == "host":
        problems.append("plugins.isolation is host: the local session creator isn't available to the plugin")
    if _section(config, "dashboard").get("turn_isolation") is True:
        problems.append("dashboard.turn_isolation is on: chats run in a separate process that can't reach the phone")
    return problems


def tool_search_notes(config: Mapping[str, Any]) -> list:
    search = _section(_section(config, "tools"), "tool_search")
    enabled = search.get("enabled", "auto")
    if enabled is False or str(enabled).strip().lower() == "off":
        return []
    return ["The tools wait behind Hermes's tool search (tool_call), as every plugin tool does; the prompt says so"]


def effective_timeout(contract: Contract, configured: Any, tool_call_cap: Optional[float]) -> tuple:
    """`(seconds, notes)`: the configured wait (`timeout_s`, default the contract's) clamped to
    `limits.min_timeout_s`..`timeout_s`, and to Hermes's tool-call limit less 30 s."""
    notes = []
    if isinstance(configured, bool) or not isinstance(configured, (int, float)):
        if configured is not None:
            notes.append("timeout_s is not a number of seconds; using the default")
        configured = contract.timeout_s
    upper = contract.timeout_s
    if tool_call_cap is not None:
        room = int(tool_call_cap) - TOOL_CALL_MARGIN_S
        if room < upper:
            upper = max(contract.min_timeout_s, room)
            if room < contract.min_timeout_s:
                notes.append(f"Hermes's tool-call limit ({int(tool_call_cap)} s, timeouts.tools.sequential_call) is "
                             f"too short: it may end a call before the phone answers")
    seconds = int(min(max(int(configured), contract.min_timeout_s), upper))
    if seconds != int(configured):
        notes.append(f"timeout_s {int(configured)} is outside {contract.min_timeout_s}..{upper}; using {seconds}")
    return seconds, notes


# ---------------------------------------------------------------------------------------------------------------

class _Absent:
    pass


_ABSENT = _Absent()


def _clean(contract: Contract, name: str, spec: Mapping, value: Any) -> Any:
    kind = spec.get("type")
    if kind == "string":
        value = _string(contract, name, spec, value)
    elif kind == "integer":
        value = _integer(name, spec, value)
    elif kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ArgumentProblem(f"'{name}' must be a number")
        _range(name, spec, value)
    elif kind == "boolean":
        if isinstance(value, str) and value.strip().lower() in ("true", "false"):
            value = value.strip().lower() == "true"
        if not isinstance(value, bool):
            raise ArgumentProblem(f"'{name}' must be true or false")
    else:
        raise ArgumentProblem(f"'{name}' can't be checked")
    return value


def _string(contract: Contract, name: str, spec: Mapping, value: Any) -> Any:
    if not isinstance(value, str):
        raise ArgumentProblem(f"'{name}' must be text")
    value = value.strip()
    if not value:
        if spec.get("minLength", 0) >= 1:
            raise ArgumentProblem(f"'{name}' can't be empty")
        return _ABSENT
    if "enum" in spec:
        match = next((option for option in spec["enum"] if str(option).lower() == value.lower()), None)
        if match is None:
            raise ArgumentProblem(f"'{name}' must be one of {', '.join(map(str, spec['enum']))}")
        value = match
    form = spec.get("x-format")
    if form:
        if form == "day" and value.lower() in ("today", "tomorrow"):
            value = value.lower()
        if form == "time" and _LOOSE_TIME.match(value):
            value = "0" + value
        if not contract.format_ok(form, value):
            raise ArgumentProblem(f"'{name}' must be {_FORMAT_HINTS.get(form, 'in the ' + form + ' format')}")
    if len(value) < spec.get("minLength", 0):
        raise ArgumentProblem(f"'{name}' is too short")
    if "maxLength" in spec and len(value) > spec["maxLength"]:
        raise ArgumentProblem(f"'{name}' is longer than {spec['maxLength']} characters")
    return value


def _integer(name: str, spec: Mapping, value: Any) -> int:
    if isinstance(value, str) and re.fullmatch(r"\s*-?[0-9]{1,9}\s*", value):
        value = int(value)
    elif isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ArgumentProblem(f"'{name}' must be a whole number")
    _range(name, spec, value)
    return value


def _range(name: str, spec: Mapping, value: Any) -> None:
    low, high = spec.get("minimum"), spec.get("maximum")
    if (low is not None and value < low) or (high is not None and value > high):
        if low is not None and high is not None:
            raise ArgumentProblem(f"'{name}' must be from {low} to {high}")
        raise ArgumentProblem(f"'{name}' must be at least {low}" if low is not None else f"'{name}' must be at most {high}")


def _names(names: list) -> str:
    quoted = [f"'{name[:40]}'" for name in names[:5]]
    return ", ".join(quoted) + (" and others" if len(names) > 5 else "")


def _detail(problems: list) -> str:
    text = "; ".join(problems) + "."
    return text if len(text) <= MAX_DETAIL else text[:MAX_DETAIL - 3].rstrip() + "..."


def _section(config: Mapping, key: str) -> Mapping:
    value = config.get(key) if isinstance(config, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _names_in(value: Any) -> set:
    """A YAML list of names, or a comma-separated string of them."""
    if isinstance(value, str):
        value = value.strip().strip("[]").split(",")
    if not isinstance(value, (list, tuple, set)):
        return set()
    return {str(item).strip().strip("'\"") for item in value if str(item).strip()}
