"""Phone tools and optional notifications for Hervi clients of the Hermes gateway.

The contracts define payloads and responses. Hermes owns the transport, request
registry, authorization and lifecycle. Each profile captures its own PluginContext.
"""

from __future__ import annotations

import logging
from typing import Any, Optional

from . import bridge, checks, cli, health, hooks, prompt, push, relay, routes, tools
from . import contract as contract_module
from .contract import CONTRACT_NAME, CONTRACT_PATH, METHOD, SCHEMA_VERSION, Contract, ContractError

__all__ = ["CONTRACT_NAME", "CONTRACT_PATH", "METHOD", "SCHEMA_VERSION", "ContractError", "load_contract", "register"]

logger = logging.getLogger("hermes_plugins.hervi")


def load_contract(path: Optional[Any] = None) -> Contract:
    return contract_module.load(path)


def register(ctx: Any) -> None:
    """Register only supported features. A broken plugin must never take a profile down."""
    try:
        _register(ctx, load_contract())
    except ContractError as error:
        logger.warning("Hervi phone tools are off: %s", error)
    except Exception as error:
        logger.warning("Hervi phone tools are off: %s", tools._where(error))


def _register(ctx: Any, spec: Contract) -> None:
    probe = bridge.probe(ctx)
    push_probe = bridge.probe_push(ctx)

    def configured_timeout() -> Any:
        return ctx.get_config("timeout_s", spec.timeout_s)

    def timeout() -> int:
        return checks.effective_timeout(spec, configured_timeout(), bridge.tool_call_cap())[0]

    def collect(*, with_phones: bool = True) -> dict:
        config = bridge.read_config()
        contract, problem = _push_contract()
        registry = None
        if with_phones and contract and push_probe.ok:
            registry = push.Registry(bridge.plugin_state(), contract)
        pushing = cli.push_status(contract, config, registry, problem=problem, probe=push_probe)
        return cli.facts(spec, probe=probe, config=config, configured_timeout=configured_timeout(),
                         tool_call_cap=bridge.tool_call_cap(), push_facts=pushing,
                         version=bridge.hermes_version() if with_phones else "unknown")

    def push_test() -> tuple:
        if not probe.ok or not push_probe.ok:
            return 1, ["Push needs the Hermes gateway plugin APIs."]
        contract, problem = _push_contract()
        registry = push.Registry(bridge.plugin_state(), contract) if contract else None
        return cli.push_test(contract, bridge.read_config(), registry, relay.send_now, problem=problem)

    try:
        ctx.register_cli_command(name=cli.COMMAND, help=cli.HELP, setup_fn=cli.setup,
                                 handler_fn=cli.make_command(collect, push_test=push_test),
                                 description=cli.DESCRIPTION)
    except Exception as error:
        logger.debug("Hervi status not registered: %s", tools._where(error))
    _section(ctx, prompt.FILES_SECTION_ID, prompt.render_files)
    if not probe.ok:
        logger.warning("Hervi phone tools are off: this Hermes lacks %s", probe.missing)
        return

    registered = 0
    for tool in spec.tools:
        try:
            ctx.register_tool(name=tool.name, toolset=spec.toolset, schema=tool.model_schema(),
                              handler=tools.make_handler(spec, tool, timeout, ctx.request_client),
                              check_fn=health.tools_available if tool.family == health.FAMILY else tools.available,
                              description=tool.description, emoji="📱", default_platforms=("cli",))
            registered += 1
        except Exception as error:
            logger.warning("Hervi phone tools: %s isn't available (%s)", tool.name, tools._where(error))
    _section(ctx, prompt.SECTION_ID, prompt.make_renderer(spec, bridge.read_config))
    _register_push(ctx, push_probe)
    facts = collect(with_phones=False)
    for message in facts["problems"] + facts["warnings"]:
        logger.debug("Hervi phone tools: %s", message)
    logger.info("Hervi phone tools: %d of %d tools registered (contract version %d, wait %s s)", registered,
                len(spec.tools), spec.schema_version, facts["wait"]["seconds"])


def _section(ctx: Any, name: str, render: Any) -> None:
    try:
        ctx.register_system_prompt_section(name, render, position=prompt.POSITION, max_chars=prompt.MAX_CHARS)
    except Exception as error:  # already registered by this manager on reload
        logger.debug("Hervi: %s not registered: %s", name, tools._where(error))


def _push_contract() -> tuple:
    try:
        return push.bundled(), ""
    except push.PushContractError as error:
        return None, str(error)


def _register_push(ctx: Any, probe: bridge.Probe) -> None:
    contract, problem = _push_contract()
    if not contract or not probe.ok:
        logger.warning("Hervi push is off: %s", problem or f"this Hermes lacks {probe.missing}")
        return
    for route in push.ROUTES:
        ctx.register_rpc("push." + route, routes.handler(route))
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
