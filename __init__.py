"""Hervi phone tools: a Hermes plugin that lets the assistant ask the person's iPhone, through the Hervi app.

Every tool call becomes one `hervi.phone_tool` server request to the Hervi app attached to the chat. The app shows a
card (Allow / Not now), does the work on the phone after Allow (Reminders, Calendar, Weather, Location), and
answers through `request.answer`. The tools, the request and the answers are defined once in
`contract/phone-tools.json`, a byte-identical copy of the repository's `contract/phone-tools.json`.

It also notifies the phone when the app is closed (push, opt-in): a reply is ready, an approval or a phone-tool
card waits, or the assistant has a quick question, in a Hervi chat with no app attached. What leaves the home
computer is fixed by `contract/push.json`: the phone's APNs token, the kind and two opaque tags, sent to a relay
that holds Apple's keys. The phone registers through the plugin's dashboard routes (`dashboard/plugin_api.py`).

Modules: `contract` (loads the contract), `checks` (arguments, config, timeout), `health` (the Apple Health setting), `bridge` (the only one
that touches Hermes internals), `tools` (the handlers), `results` (what the model gets back), `prompt` (the
system-prompt section for Hervi chats), `cli` (`hermes hervi status`, `hermes hervi push test`); for push, `push`
(the push contract, tags, settings, device registry, gating), `hooks` (decide and queue), `relay` (the worker
that sends) and `routes` (the dashboard routes' handlers).

Standard library only, valid on Python 3.11 (Hermes requires >=3.11). Hermes imports this folder as the package
`hermes_plugins.hervi`; nothing here imports Hermes at module level.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from . import bridge, checks, cli, health, hooks, prompt, push, relay, routes, tools
from . import contract as contract_module
from .contract import CONTRACT_NAME, CONTRACT_PATH, METHOD, SCHEMA_VERSION, Contract, ContractError

__all__ = ["CONTRACT_NAME", "CONTRACT_PATH", "METHOD", "SCHEMA_VERSION", "ContractError", "load_contract", "register"]

logger = logging.getLogger("hermes_plugins.hervi")

EMOJI = "\U0001F4F1"  # mobile phone


def load_contract(path: Optional[Any] = None) -> Contract:
    """The bundled contract (or the one at `path`), loaded and checked."""
    return contract_module.load(path)


def register(ctx: Any) -> None:
    """Hermes's entry point, run once per profile home that enables the plugin. Never raises.

    1. Loads the bundled contract; on a problem, logs once and registers nothing.
    2. Registers `hermes hervi status` and `hermes hervi push test`, which work even when the next step fails.
    3. Probes the Hermes internals (`bridge.probe`); if one is missing, logs once and registers no tools or hooks.
    4. Declares the `hervi.phone_tool` server request in this process (idempotent).
    5. Registers the 20 tools in the `hervi_phone` toolset, offered only in the dashboard process; the 13 Apple Health
       tools only while the profile's `health` setting is on (`health.tools_available`).
    6. Registers the system-prompt section, which renders only in Hervi chats. The files note, its own section for Hervi
       chats, is registered right after step 2, since it needs none of Hermes's internals.
    7. Registers the push hooks `on_session_end` and `on_human_input_request` (when the push contract loads and
       `bridge.probe_push` passes). They check the profile's `push` setting each time they fire, and only queue.
    8. Checks the profile's config and logs what would keep phone tools or push from working.
    """
    try:
        _register(ctx)
    except Exception as error:  # a broken plugin must never take a profile down
        logger.warning("Hervi phone tools are off: %s", tools._where(error))


def _register(ctx: Any) -> None:
    try:
        spec = contract_module.load()
    except ContractError as error:
        logger.warning("Hervi phone tools are off: %s", error)
        return
    probe = bridge.probe()
    _register_command(ctx, spec, probe)
    try:
        ctx.register_system_prompt_section(prompt.FILES_SECTION_ID, prompt.render_files,
                                           position=prompt.POSITION, max_chars=prompt.MAX_CHARS)
    except Exception as error:  # e.g. already registered by this manager (a reload): keep the first
        logger.debug("Hervi: files note not registered: %s", tools._where(error))
    if not probe.ok:
        logger.warning("Hervi phone tools are off: this Hermes (%s) lacks %s", probe.version, probe.missing)
        return
    try:
        bridge.ensure_contract()
    except Exception as error:
        logger.warning("Hervi phone tools are off: can't declare %s (%s)", METHOD, tools._where(error))
        return

    def timeout() -> int:
        return current_timeout(ctx, spec)

    registered = 0
    for tool in spec.tools:
        try:
            ctx.register_tool(name=tool.name, toolset=spec.toolset, schema=tool.model_schema(),
                              handler=tools.make_handler(spec, tool, timeout),
                              check_fn=(health.tools_available if tool.family == health.FAMILY
                                        else bridge.in_dashboard_process),
                              description=tool.description, emoji=EMOJI)
            registered += 1
        except Exception as error:
            logger.warning("Hervi phone tools: %s isn't available (%s)", tool.name, tools._where(error))
    try:
        ctx.register_system_prompt_section(prompt.SECTION_ID, prompt.make_renderer(spec, bridge.read_config),
                                           position=prompt.POSITION, max_chars=prompt.MAX_CHARS)
    except Exception as error:  # e.g. already registered by this manager (a reload): keep the first
        logger.debug("Hervi phone tools: prompt section not registered: %s", tools._where(error))
    _register_push(ctx)
    _self_check(ctx, spec, registered)


def _register_push(ctx: Any) -> None:
    """The push hooks. Push stays off (logged once) when its contract or its Hermes internals are missing."""
    try:
        push.bundled()
    except push.PushContractError as error:
        logger.warning("Hervi push is off: %s", error)
        return
    probe = bridge.probe_push()
    if not probe.ok:
        logger.warning("Hervi push is off: this Hermes (%s) lacks %s", probe.version, probe.missing)
        return
    registered = 0
    for name, callback in (("on_session_end", hooks.on_session_end),
                           ("on_human_input_request", hooks.on_human_input_request)):
        try:
            ctx.register_hook(name, callback)
            registered += 1
        except Exception as error:
            logger.warning("Hervi push: the %s hook isn't available (%s)", name, tools._where(error))
    on, _why = push.switch(bridge.read_config())
    logger.info("Hervi push: %d of 2 hooks registered (push is %s in this profile)", registered,
                "on" if on else "off")


def current_timeout(ctx: Any, spec: Contract) -> int:
    """The wait for this call: `plugins.entries.hervi.settings.timeout_s`, clamped (see checks.effective_timeout)."""
    seconds, _notes = checks.effective_timeout(spec, _configured_timeout(ctx, spec), bridge.tool_call_cap())
    return seconds


def _configured_timeout(ctx: Any, spec: Contract) -> Any:
    try:
        return ctx.get_config("timeout_s", spec.timeout_s)
    except Exception:
        return spec.timeout_s


def _register_command(ctx: Any, spec: Contract, probe: Any) -> None:
    def collect() -> dict:
        config = bridge.read_config()
        return cli.facts(spec, probe=probe, config=config,
                         configured_timeout=_configured_timeout(ctx, spec), tool_call_cap=bridge.tool_call_cap(),
                         method_registered=bridge.method_registered(), version=probe.version,
                         push_facts=_push_facts(config, with_phones=True))

    def push_test() -> tuple:
        contract, problem = _push_contract()
        registry = push.Registry(bridge.plugin_state(), contract) if contract else None
        return cli.push_test(contract, bridge.read_config(), registry, relay.send_now, problem=problem)

    try:
        ctx.register_cli_command(name=cli.COMMAND, help=cli.HELP, setup_fn=cli.setup,
                                 handler_fn=cli.make_command(collect, push_test=push_test),
                                 description=cli.DESCRIPTION)
    except Exception as error:
        logger.debug("Hervi phone tools: the status command isn't available: %s", tools._where(error))


def _push_contract() -> tuple:
    try:
        return push.bundled(), ""
    except push.PushContractError as error:
        return None, str(error)


def _push_facts(config: dict, *, with_phones: bool) -> dict:
    """`status`'s push facts; the phones are looked up only for the command (never at register)."""
    contract, problem = _push_contract()
    registry = None
    if contract is not None and with_phones:
        try:
            registry = push.Registry(bridge.plugin_state(), contract)
        except Exception:
            registry = None
    return cli.push_status(contract, config, registry, problem=problem, probe=bridge.probe_push())


def _self_check(ctx: Any, spec: Contract, registered: int) -> None:
    """Logs what in the profile's config would keep phone tools or push from working (a warning in the
    dashboard)."""
    config = bridge.read_config()
    facts = cli.facts(spec, probe=bridge.Probe(True), config=config,
                      configured_timeout=_configured_timeout(ctx, spec), tool_call_cap=bridge.tool_call_cap(),
                      method_registered=True, push_facts=_push_facts(config, with_phones=False))
    level = logging.WARNING if bridge.in_dashboard_process() else logging.DEBUG
    for problem in facts["problems"]:
        logger.log(level, "Hervi phone tools: %s", problem)
    for warning in facts["warnings"]:
        logger.log(level, "Hervi phone tools: %s", warning)
    logger.info("Hervi phone tools: %d of %d tools registered (contract version %d, wait %s s)", registered,
                len(spec.tools), spec.schema_version, facts["wait"]["seconds"])
