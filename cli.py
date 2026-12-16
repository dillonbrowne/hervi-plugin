"""`hermes -p <profile> hervi status` and `hermes -p <profile> hervi push test`.

`status` says whether phone tools can work for this profile, in plain text: the plugin and contract versions, the
Hermes version, the public API probe, the required client protocol, the profile's plugin
and toolset config, the isolation modes that would break phone tools, and the wait the plugin uses; then push:
the switch, the relay's host, how many phones are registered and the last push's outcome. It prints no secrets:
only the config keys it checks, never a token, key, tag or device id. Exit status 0 when nothing blocks phone
tools, 1 otherwise (push is optional and only adds notes). `--json` prints the same facts as JSON.

`push test` sends the `test` notification ("Notifications are working.") to every phone registered in this
profile, now, and prints what the relay said for each, in registration order ("2 phones: sent, gone"). Exit
status 0 when every phone's was sent.

Run them with the profile's Hermes home (`hermes -p <profile> ...`). `status` changes nothing and starts nothing;
`push test` contacts only the relay, and records its answers like any push.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from . import health, push
from .checks import config_findings, effective_timeout, phone_tools_enabled
from .contract import Contract

MANIFEST = Path(__file__).resolve().parent / "plugin.yaml"
COMMAND = "hervi"
HELP = "Hervi phone tools and notifications (status, push test)"
DESCRIPTION = ("The Hervi plugin gives the assistant the paired iPhone's reminders, calendar, weather and rough "
               "location, through the Hervi app. Every request shows a card on the phone first. It can also "
               "notify the phone when the app is closed.\n\n"
               "  hermes -p <profile> hervi status       check this profile's setup\n"
               "  hermes -p <profile> hervi push test    send a test notification to this profile's phones")


def manifest_field(name: str, path: Path = MANIFEST) -> str:
    """A top-level scalar from plugin.yaml (`version`, `requires_hermes`), or ""."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(rf"^{re.escape(name)}:\s*(.+?)\s*(#.*)?$", text, re.MULTILINE)
    return match.group(1).strip().strip("'\"") if match else ""


def setup(parser: argparse.ArgumentParser) -> None:
    """Builds `hermes hervi` (Hermes calls this when it loads the plugin)."""
    commands = parser.add_subparsers(dest="hervi_command")
    status = commands.add_parser("status", help="Check whether phone tools and notifications can work here")
    status.add_argument("--json", action="store_true", help="Print the facts as JSON")
    notifications = commands.add_parser("push", help="Notifications when the Hervi app is closed")
    actions = notifications.add_subparsers(dest="hervi_push_command")
    actions.add_parser("test", help="Send a test notification to every phone registered in this profile")


def make_command(collect: Callable[[], dict], output: Callable[[str], None] = print,
                 push_test: Optional[Callable[[], tuple]] = None) -> Callable[[Any], int]:
    """The `hermes hervi` handler; `collect()` gathers the facts when `status` runs, and `push_test()` sends the
    test notification (`(exit status, lines)`)."""

    def command(args: Any) -> int:
        name = getattr(args, "hervi_command", None)
        if name == "push":
            if getattr(args, "hervi_push_command", None) != "test" or push_test is None:
                output("usage: hermes hervi push test")
                return 2
            code, lines = push_test()
            output("\n".join(lines))
            return code
        if name not in (None, "status"):
            output(f"unknown command: hervi {name}")
            return 2
        facts = collect()
        if getattr(args, "json", False):
            output(json.dumps(facts, indent=2, sort_keys=True))
        else:
            output("\n".join(report(facts)))
        return 0 if facts["ready"] else 1

    command.__name__ = "hervi_command"
    return command


def facts(contract: Optional[Contract], *, contract_problem: str = "", probe: Any = None,
          config: Optional[Mapping] = None, configured_timeout: Any = None, tool_call_cap: Optional[float] = None,
          version: str = "unknown", push_facts: Optional[dict] = None) -> dict:
    """Everything `status` reports, as plain data (no config values beyond the keys it checks). `push_facts`
    comes from `push_status`."""
    findings = config_findings(config or {})
    enabled, enabled_why = findings["enabled"]
    toolset, toolset_why = findings["toolset"]
    problems, warnings = [], []
    if contract is None:
        problems.append(f"The plugin's contract can't be read: {contract_problem}")
    if probe is None or not getattr(probe, "ok", False):
        missing = getattr(probe, "missing", "") or "the plugin API"
        problems.append(f"This Hermes ({version}) lacks {missing}, which the plugin needs: phone tools are off")
    if not enabled:
        problems.append(f"The plugin isn't enabled for this profile ({enabled_why}): "
                        "run hermes -p <profile> plugins enable hervi, or add hervi to plugins.enabled")
    if toolset == "off":
        problems.append(f"The hervi_phone toolset is off ({toolset_why})")
    elif toolset == "default":
        warnings.append(f"The hervi_phone toolset is {toolset_why}")
    problems.extend(findings["isolation"])
    wait, wait_notes = (effective_timeout(contract, configured_timeout, tool_call_cap) if contract else (None, []))
    warnings.extend(wait_notes)
    if push_facts is not None:
        warnings.extend(push_facts.get("warnings") or [])
    return {
        "plugin": {"name": "hervi", "version": manifest_field("version"),
                   "requires_hermes": manifest_field("requires_hermes")},
        "contract": {"schema_version": contract.schema_version, "method": contract.method,
                     "toolset": contract.toolset, "tools": list(contract.tool_names)} if contract else None,
        "hermes": {"version": version, "plugin_api": "ok" if getattr(probe, "ok", False) else
                   f"missing {getattr(probe, 'missing', '') or 'unknown'}"},
        "transport": {"method": "plugin.request", "plugin": "hervi", "name": "phone_tool"},
        "phone_tools": phone_tools_enabled(config or {}) and bool(getattr(probe, "ok", False)),
        "plugin_enabled": {"enabled": enabled, "why": enabled_why},
        "toolset": {"state": toolset, "why": toolset_why},
        "isolation": findings["isolation"],
        "wait": {"seconds": wait, "configured": configured_timeout if _is_number(configured_timeout) else None,
                 "tool_call_limit": tool_call_cap},
        "notes": findings["notes"],
        "push": push_facts,
        "health": dict(zip(("on", "why"), health.switch(config or {}))),
        "problems": problems,
        "warnings": warnings,
        "ready": not problems,
    }


def push_status(contract: Optional[push.PushContract], config: Optional[Mapping], registry: Any = None, *,
                problem: str = "", probe: Any = None, clock: Callable[[], float] = time.time) -> dict:
    """The push part of `status`: the switch, the relay's host (never its full address), the phones registered,
    the last push, and notes. `registry` None means the phones weren't looked up (the startup self-check)."""
    if contract is None:
        return {"available": False, "setting": "off", "why": "", "relay": None, "phones": None, "last": None,
                "warnings": [f"Push can't work: the plugin's push contract can't be read ({problem})"]}
    config = config or {}
    on, why = push.switch(config)
    target = push.relay(config, contract)
    warnings = []
    if on and probe is not None and not getattr(probe, "ok", False):
        warnings.append(f"This Hermes lacks {getattr(probe, 'missing', '') or 'a public API'}, which push needs: "
                        "no notifications go out")
    if target.problem:
        warnings.append(f"{target.problem}" + (": no notifications go out" if on else ""))
    phones, last, passes = None, None, None
    if registry is not None:
        try:
            phones, last = registry.count(), registry.last()
            passes = {state: 0 for state in push.PASS_STATES}
            for device_id in registry.devices():
                passes[registry.pass_state(device_id)] += 1
        except Exception as error:
            warnings.append(f"The phones registered for notifications can't be read ({type(error).__name__})")
    if on and phones == 0:
        warnings.append("Push is on, but no phone has registered yet: on the phone, turn on Settings > "
                        "Notifications > Even when Hervi is closed")
    if passes and (passes["refused"] or passes["expired"]):
        warnings.append("Some phones need to open Hervi to renew their notification pass.")
    if last is not None:
        last = {**last, "ago_s": max(0, int(clock() - last["at"]))}
        if last["outcome"] != "sent":
            warnings.append(f"The last notification wasn't sent ({last['outcome']}); "
                            "hermes -p <profile> hervi push test tries again")
    return {"available": True, "schema_version": contract.schema_version, "setting": "on" if on else "off",
            "why": why,
            "relay": {"host": target.host, "default": not target.configured, "problem": target.problem},
            "phones": phones, "phones_passes": passes, "max_phones": contract.limits.max_devices_per_profile,
            "last": last,
            "warnings": warnings}


def push_test(contract: Optional[push.PushContract], config: Optional[Mapping], registry: Any,
              send: Callable[[list], list], *, problem: str = "") -> tuple:
    """`hermes hervi push test`: `(exit status, lines)`. Sends the `test` kind (the tag of the empty chat id) to
    every registered phone through `send(jobs)` and reports each outcome, in registration order, without ids."""
    if contract is None:
        return 1, [f"Push can't work: the plugin's push contract can't be read ({problem})."]
    config = config or {}
    on, why = push.switch(config)
    if not on:
        return 1, [f"Push is off for this profile ({why}).",
                   f"To turn it on, set {push.SETTING}: true in the profile's config.yaml."]
    target = push.relay(config, contract)
    if target.problem:
        return 1, [f"No notification can go out: {target.problem}."]
    devices = registry.devices()
    if not devices:
        return 1, ["No phone has registered for notifications in this profile yet.",
                   "On the phone, turn on Settings > Notifications > Even when Hervi is closed, then try again."]
    jobs = push.build_jobs(contract, devices, "test", "", contract.ttl("test"), target.notify_url)
    outcomes = send(jobs)
    statuses = [getattr(outcome, "status", "failed") for outcome in outcomes]
    lines = [f"{len(statuses)} phone{'' if len(statuses) == 1 else 's'}: {', '.join(statuses)} "
             f"(relay {target.host})"]
    if "gone" in statuses:
        lines.append("A phone that's gone was removed: it registers again the next time Hervi opens.")
    if any(status not in ("sent", "gone") for status in statuses):
        lines.append("Some weren't sent: check that this computer can reach the relay, then try again.")
    return (0 if statuses and all(status == "sent" for status in statuses) else 1), lines


def report(facts: Mapping) -> list:
    """The plain-text status."""
    plugin, contract = facts["plugin"], facts["contract"]
    pushing = facts.get("push") or {}
    versions = []
    if contract:
        versions.append(f"phone tools contract {contract['schema_version']}, {len(contract['tools'])} tools")
    if pushing.get("available"):
        versions.append(f"push contract {pushing.get('schema_version', 1)}")
    lines = [f"Hervi plugin {plugin['version'] or '?'}" + (f" ({'; '.join(versions)})" if versions else "")]
    rows = [
        ("Hermes", f"{facts['hermes']['version']} (this plugin supports {plugin['requires_hermes'] or '?'})"),
        ("Plugin API", facts["hermes"]["plugin_api"]),
        ("Server request", "plugin.request (hervi / phone_tool); requires a compatible mobile client"),
        ("Phone tools", "on" if facts["phone_tools"] else "off (plugins.entries.hervi.settings.phone_tools)"),
        ("Plugin", ("enabled" if facts["plugin_enabled"]["enabled"] else "not enabled")
         + f" ({facts['plugin_enabled']['why']})"),
        ("Toolset", f"{facts['toolset']['state']} ({facts['toolset']['why']})"),
        ("Isolation", "; ".join(facts["isolation"]) or "none (in-process plugins and turns)"),
    ]
    wait = facts["wait"]
    if wait["seconds"] is not None:
        limit = wait["tool_call_limit"]
        rows.append(("Wait", f"{wait['seconds']} s for an answer on the phone"
                     + (f" (Hermes's tool-call limit: {int(limit)} s)" if limit else " (no tool-call limit)")))
    rows.extend(_push_rows(facts.get("push")))
    apple = facts.get("health")
    if apple:
        rows.append(("Apple Health", f"{'on' if apple['on'] else 'off'} ({apple['why']})"))
    width = max(len(name) for name, _ in rows)
    lines += [f"  {name.ljust(width)}  {value}" for name, value in rows]
    if facts["problems"]:
        lines += ["", "Problems:"] + [f"  - {problem}" for problem in facts["problems"]]
    if facts["warnings"] or facts["notes"]:
        lines += ["", "Notes:"] + [f"  - {note}" for note in facts["warnings"] + facts["notes"]]
    lines.append("")
    lines.append("Profile ready. Client not checked. The current App Store build needs plugin 0.4.2."
                 if facts["ready"] else "Not ready: fix the problems above, then restart the gateway.")
    return lines


def _push_rows(facts: Optional[Mapping]) -> list:
    if not facts:
        return []
    if not facts.get("available"):
        return [("Push", "unavailable (see the notes)")]
    relay = facts["relay"]
    rows = [("Push", f"{facts['setting']} ({facts['why']})"),
            ("Relay", (relay["host"] or "?") + (" (the default)" if relay["default"] else "")
             + (" (not usable)" if relay["problem"] else ""))]
    if facts.get("phones") is not None:
        rows.append(("Phones", f"{facts['phones']} registered for notifications (at most {facts['max_phones']})"))
    passes = facts.get("phones_passes")
    if passes is not None:
        counts = [f"{passes[state]} {state}" for state in push.PASS_STATES if passes.get(state)]
        rows.append(("Passes", ", ".join(counts) or "\u2014"))
    last = facts.get("last")
    if facts.get("phones") is not None:
        rows.append(("Last push", f"{last['outcome']}, {_ago(last['ago_s'])}" if last else "none yet"))
    return rows


def _ago(seconds: int) -> str:
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    days = seconds // 86400
    return f"{days} day{'' if days == 1 else 's'} ago"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
