"""register(ctx): what the plugin registers, idempotently, and how it turns itself off without raising."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from . import _load, fakes
    from .support import PLUGIN, PluginTest
    from .test_contract import provides_hooks, provides_tools
except ImportError:
    import _load  # type: ignore[no-redef]
    import fakes  # type: ignore[no-redef]
    from support import PLUGIN, PluginTest  # type: ignore[no-redef]
    from test_contract import provides_hooks, provides_tools  # type: ignore[no-redef]


class RegisterTests(PluginTest):
    def test_loading_profiles_never_changes_core_requests(self):
        table = self.hermes.server_requests_table
        table["plugin.request"] = object()
        before = table.copy()
        self.register()
        self.register(fakes.RecordingContext())
        self.assertEqual(table, before)

    def test_tools_work_without_the_tui_gateway_or_its_session_records(self):
        blocked = {key: None for key in sys.modules if key.startswith("tui_gateway")}
        with mock.patch.dict(sys.modules, blocked):
            self.ctx.request_client = mock.Mock(return_value=None)
            self.register()
            self.assertIn("hervi_location_get", self.ctx.tools)
            self.call("hervi_location_get")
            self.ctx.request_client.assert_called_once()
            args = self.ctx.request_client.call_args
            self.assertEqual(args.args[:2], (fakes.SID, "phone_tool"))
            self.assertEqual(args.args[2]["tool"], "hervi_location_get")
            self.assertEqual(args.kwargs, {"timeout": 300})

    def test_no_client_request_api_means_no_bridge_even_with_a_legacy_gateway(self):
        self.ctx.request_client = None
        ctx = self.register()
        self.assertEqual(list(ctx.tools), [])
        self.assertEqual(list(ctx.hooks), [])
        self.assertEqual(set(ctx.sections), {"hervi.files"})
        self.assertIn("hervi", ctx.commands)
        self.assertEqual(self.hermes.server_requests_table, {})

    def test_a_chat_wide_bridge_does_not_offer_access_to_personal_memories(self):
        # A shared login or the sole remaining socket can't identify the phone that submitted a queued turn.
        self.assertTrue({"hervi_memory_search", "hervi_memory_save"}.isdisjoint(self.register().tools))

    def test_every_tool_in_the_hervi_phone_toolset(self):
        ctx = self.register()
        self.assertEqual(list(ctx.tools), list(self.contract.tool_names))
        self.assertEqual(list(ctx.tools), provides_tools(PLUGIN / "plugin.yaml"))
        for name, entry in ctx.tools.items():
            tool = self.contract.tool(name)
            self.assertEqual(entry["toolset"], "hervi_phone")
            self.assertEqual(entry["schema"], tool.model_schema())
            self.assertNotIn('"x-', json.dumps(entry["schema"]))
            self.assertEqual(entry["description"], tool.description)
            expected = (self.plugin.health.tools_available if tool.family == "health"
                        else self.plugin.tools.available)
            self.assertIs(entry["check_fn"], expected)
            self.assertEqual(entry["default_platforms"], ("cli",))
            self.assertFalse(entry["is_async"] or entry["override"])
            self.assertTrue(callable(entry["handler"]))
            self.assertEqual(entry["handler"].__name__, f"hervi_phone_tool_{name}")

    def test_the_prompt_section_and_the_status_command(self):
        ctx = self.register()
        section = ctx.sections["hervi.phone"]
        self.assertEqual((section["position"], section["max_chars"]), ("after_memory", 4000))
        self.assertTrue(callable(section["content"]))
        self.assertEqual(section["content"]({"platform": "cli"}), "")
        self.assertIn("Your person's iPhone", section["content"]({"platform": "desktop", "client": "hervi"}))
        files = ctx.sections["hervi.files"]
        self.assertEqual((files["position"], files["max_chars"]), ("after_memory", 4000))
        self.assertIs(files["content"], self.plugin.prompt.render_files)
        command = ctx.commands["hervi"]
        self.assertTrue(callable(command["setup_fn"]) and callable(command["handler_fn"]))

    def test_registering_twice_in_one_manager_keeps_the_first_prompt_section(self):
        ctx = self.register()
        first = ctx.sections["hervi.phone"]
        self.register(ctx)
        self.assertIs(ctx.sections["hervi.phone"], first)
        self.assertEqual(set(ctx.sections), {"hervi.files", "hervi.phone"})

    def test_each_profile_keeps_its_own_request_client(self):
        first = self.register()
        other_name = "hermes_plugins.hervi__home_abcdef012345"
        other = _load.load_plugin(other_name)
        self.addCleanup(_load.evict, other_name)
        second = fakes.RecordingContext()
        second.request_client = mock.Mock(return_value=None)
        other.register(second)
        self.assertEqual(list(second.tools), list(first.tools))
        self.hermes.settle_early()
        self.call("hervi_location_get", ctx=first)
        self.assertEqual(len(self.hermes.sent), 1)
        second.request_client.assert_not_called()
        self.call("hervi_location_get", ctx=second)
        second.request_client.assert_called_once()
        self.assertEqual(len(self.hermes.sent), 1)
        self.assertEqual(self.hermes.server_requests_table, {})

    def test_a_failing_tool_registration_leaves_the_others(self):
        self.ctx.fail_tool = "hervi_weather_get"
        with self.assertLogs("hermes_plugins.hervi", "WARNING") as logs:
            ctx = self.register()
        self.assertEqual(len(ctx.tools), 19)
        self.assertIn("hervi_weather_get isn't available", "\n".join(logs.output))

    def test_the_config_self_check_explains_blockers(self):
        self.hermes.config = {"plugins": {"enabled": ["hervi"]}, "agent": {"disabled_toolsets": ["hervi_phone"]},
                              "dashboard": {"turn_isolation": True}}
        with self.assertLogs("hermes_plugins.hervi", "DEBUG") as logs:
            self.register()
        text = "\n".join(logs.output)
        self.assertIn("The hervi_phone toolset is off (agent.disabled_toolsets lists hervi_phone)", text)
        self.assertIn("dashboard.turn_isolation is on", text)

    def test_a_good_config_logs_no_warning(self):
        self.register()
        warnings = [record for record in self.logs.records if record.levelname == "WARNING"]
        self.assertEqual(warnings, [])
        self.assertIn("20 of 20 tools registered (contract version 1, wait 300 s)", self.logs.text)

    def test_the_push_hooks(self):
        ctx = self.register()
        self.assertEqual(ctx.hooks, {"on_session_end": [self.plugin.hooks.on_session_end],
                                     "on_human_input_request": [self.plugin.hooks.on_human_input_request]})
        self.assertEqual(sorted(ctx.hooks), sorted(provides_hooks(PLUGIN / "plugin.yaml")))
        self.assertIn("Hervi push: 2 of 2 hooks registered (push is off in this profile)", self.logs.text)

    def test_the_self_check_reports_a_relay_that_is_not_https(self):
        self.hermes.push_on("http://relay.example.org")
        with self.assertLogs("hermes_plugins.hervi", "DEBUG") as logs:
            self.register()
        self.assertIn("push_relay must be https", "\n".join(logs.output))


class UnconfiguredTests(PluginTest):

    def test_the_cli_process_registers_too_and_logs_config_findings_quietly(self):
        self.hermes.config = {"agent": {"disabled_toolsets": ["hervi_phone"]}}
        ctx = self.register()
        self.assertEqual(len(ctx.tools), 20)
        self.assertEqual([r for r in self.logs.records if r.levelname == "WARNING"], [])
        self.assertFalse(ctx.tools["hervi_location_get"]["check_fn"]())


class TurnedOffTests(PluginTest):
    without = ("hermes_cli.plugin_rpc",)

    def test_a_hermes_without_the_public_api_gets_no_tools_but_keeps_status(self):
        with self.assertLogs("hermes_plugins.hervi", "WARNING") as logs:
            ctx = self.register()
        self.assertEqual(ctx.tools, {})
        # The note on showing files doesn't need the phone tools' transport; every Hervi chat gets it.
        self.assertEqual(set(ctx.sections), {"hervi.files"})
        self.assertIn("hervi", ctx.commands)
        self.assertIn("Hervi phone tools are off: this Hermes lacks hermes_cli.plugin_rpc",
                      "\n".join(logs.output))
        self.assertEqual(self.hermes.server_requests_table, {})


class BrokenTests(PluginTest):
    def test_a_broken_contract_registers_nothing(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        broken = folder / "phone-tools.json"
        broken.write_text(json.dumps({"contract": "something else"}), encoding="utf-8")
        self.plugin.contract.CONTRACT_PATH = broken
        with self.assertLogs("hermes_plugins.hervi", "WARNING") as logs:
            ctx = self.register()
        self.assertEqual(ctx.calls, [])
        self.assertIn("Hervi phone tools are off: phone-tools.json: not the hervi.phone-tools contract",
                      "\n".join(logs.output))

    def test_a_broken_push_contract_leaves_the_tools_and_registers_no_hooks(self):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, True)
        broken = folder / "push.json"
        broken.write_text(json.dumps({"contract": "hervi.push", "schema_version": 2}), encoding="utf-8")
        self.plugin.push.CONTRACT_PATH = broken
        self.plugin.push.bundled.cache_clear()
        with self.assertLogs("hermes_plugins.hervi", "WARNING") as logs:
            ctx = self.register()
        self.assertEqual(len(ctx.tools), 20)
        self.assertEqual(ctx.hooks, {})
        self.assertIn("Hervi push is off: push.json: version 2, not 1", "\n".join(logs.output))

    def test_register_never_raises(self):
        class Hostile:
            def __getattr__(self, name):
                raise RuntimeError("no")
        self.plugin.register(Hostile())  # nothing to assert: it returned
        self.plugin.register(None)

    def test_the_validate_probe_context_shape(self):
        """`hermes plugins validate` calls register with a stub whose unknown registrars are no-ops."""
        recorded = []

        class ProbeContext:
            plugin_id = "hermes_validate_probe_plugin"
            profile_name = "default"

            def request_client(self, *args, **kwargs):
                raise AssertionError("registration must not send a request")

            def register_tool(self, name, *args, **kwargs):
                recorded.append(name)

            def get_config(self, key, default=None):
                return default

            def __getattr__(self, name):
                if name.startswith("register_"):
                    return lambda *args, **kwargs: None
                raise AttributeError(name)

        self.plugin.register(ProbeContext())
        self.assertEqual(recorded, list(self.contract.tool_names))


if __name__ == "__main__":
    unittest.main()
