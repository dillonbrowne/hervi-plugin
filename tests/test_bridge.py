"""The Hermes internals (bridge.py), against fakes: the probe, the idempotent declaration, the turn guards, ask."""

from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

try:
    from . import _load
    from .support import SID, PluginTest
except ImportError:
    import _load  # type: ignore[no-redef]
    from support import SID, PluginTest  # type: ignore[no-redef]


class ProbeTests(PluginTest):
    def test_every_internal_present(self):
        probe = self.plugin.bridge.probe()
        self.assertEqual((probe.ok, probe.missing, probe.version), (True, "", "0.22.5"))

    def test_a_missing_module(self):
        sys.modules.pop("tui_gateway.server_requests")
        with mock.patch.dict(sys.modules, {"tui_gateway.server_requests": None}):
            probe = self.plugin.bridge.probe()
        self.assertEqual((probe.ok, probe.missing), (False, "tui_gateway.server_requests"))

    def test_a_missing_name(self):
        del self.hermes.modules["gateway.session_context"].get_session_env
        probe = self.plugin.bridge.probe()
        self.assertEqual((probe.ok, probe.missing), (False, "gateway.session_context.get_session_env"))

    def test_the_probe_never_imports_the_dashboard_server(self):
        self.hermes.set_dashboard(False)
        self.assertTrue(self.plugin.bridge.probe().ok)
        self.assertNotIn("tui_gateway.server", sys.modules)


class DeclarationTests(PluginTest):
    def test_the_first_call_declares_hervi_phone_tool_and_later_calls_do_nothing(self):
        bridge = self.plugin.bridge
        self.assertFalse(bridge.method_registered())
        self.assertTrue(bridge.ensure_contract())
        entry = self.hermes.server_requests_table["hervi.phone_tool"]
        self.assertFalse(bridge.ensure_contract())
        self.assertIs(self.hermes.server_requests_table["hervi.phone_tool"], entry)
        self.assertTrue(bridge.method_registered())

    def test_the_params_model_declares_exactly_the_request_keys(self):
        self.plugin.bridge.ensure_contract()
        entry = self.hermes.server_requests_table["hervi.phone_tool"]
        fields = set()
        for klass in entry.params.__mro__:
            fields |= set(getattr(klass, "__annotations__", {}))
        self.assertEqual(fields, set(self.contract.data["request_params"]["properties"]))
        self.assertEqual(entry.result.model_config, {"extra": "allow"})
        self.assertIn("Hervi phone tool", entry.doc)

    def test_losing_the_race_to_another_profile_home_is_fine(self):
        self.hermes.declare_race = True
        self.assertFalse(self.plugin.bridge.ensure_contract())
        self.assertEqual(self.hermes.server_requests_table["hervi.phone_tool"].doc, "other home")

    def test_a_declaration_error_that_did_not_declare_it_is_raised(self):
        self.hermes.declare_error = RuntimeError("frozen")
        with self.assertRaises(RuntimeError):
            self.plugin.bridge.ensure_contract()

    def test_a_second_import_of_the_plugin_finds_the_method_declared(self):
        self.assertTrue(self.plugin.bridge.ensure_contract())
        other = _load.load_plugin("hermes_plugins.hervi__home_0123456789ab")  # another profile home's copy
        self.addCleanup(_load.evict, "hermes_plugins.hervi__home_0123456789ab")
        self.assertFalse(other.bridge.ensure_contract())
        self.assertEqual(list(self.hermes.server_requests_table), ["hervi.phone_tool"])


class TurnTests(PluginTest):
    def turn(self):
        return self.plugin.bridge.current_turn()

    def test_a_hervi_chat_on_the_dashboard(self):
        turn = self.turn()
        self.assertEqual((turn.sid, turn.source, turn.refusal), (SID, "hervi", ""))

    def test_turn_isolation_and_the_plugin_host_are_refused(self):
        bridge = self.plugin.bridge
        with mock.patch.dict(os.environ, {"HERMES_COMPUTE_HOST_CHILD": "1"}):
            self.assertEqual(self.turn().refusal, bridge.REFUSE_COMPUTE_HOST)
        with mock.patch.dict(os.environ, {"HERMES_PLUGIN_HOST_PROCESS": "1"}):
            self.assertEqual(self.turn().refusal, bridge.REFUSE_PLUGIN_HOST)
        with mock.patch.dict(os.environ, {"HERMES_COMPUTE_HOST_CHILD": "0", "HERMES_PLUGIN_HOST_PROCESS": "0"}):
            self.assertEqual(self.turn().refusal, "")

    def test_outside_the_dashboard_process(self):
        self.hermes.set_dashboard(False)
        self.assertEqual(self.turn().refusal, self.plugin.bridge.REFUSE_NO_DASHBOARD)
        self.assertFalse(self.plugin.bridge.in_dashboard_process())
        self.hermes.set_dashboard(True)
        self.assertTrue(self.plugin.bridge.in_dashboard_process())

    def test_no_chat_bound_or_an_unknown_chat(self):
        self.hermes.session_env.pop("HERMES_UI_SESSION_ID")
        self.assertEqual(self.turn().refusal, self.plugin.bridge.REFUSE_NO_SESSION)
        self.hermes.session_env["HERMES_UI_SESSION_ID"] = "ffffffff"
        self.assertEqual(self.turn().refusal, self.plugin.bridge.REFUSE_NO_SESSION)

    def test_a_chat_from_another_app_is_refused(self):
        for source in ("desktop", "tui", "telegram"):
            with self.subTest(source):
                self.hermes.sessions[SID]["source"] = source
                turn = self.turn()
                self.assertEqual((turn.source, turn.refusal), (source, self.plugin.bridge.REFUSE_NOT_HERVI))

    def test_the_bound_source_counts_when_the_chat_record_has_none(self):
        self.hermes.sessions[SID].pop("source")
        self.hermes.session_env["HERMES_SESSION_SOURCE"] = "desktop"
        self.assertEqual(self.turn().refusal, self.plugin.bridge.REFUSE_NOT_HERVI)

    def test_an_unknown_source_proceeds(self):
        self.hermes.sessions[SID].pop("source")
        self.hermes.session_env.pop("HERMES_SESSION_SOURCE")
        self.assertEqual(self.turn().refusal, "")


class AskTests(PluginTest):
    def test_ask_sends_the_request_and_measures_the_wait(self):
        self.hermes.answer_with(lambda request: {"status": "declined"}, waited=12.5)
        answer, waited = self.plugin.bridge.ask(SID, {"schema": 1, "call_id": "c", "tool": "t", "arguments": {},
                                                      "timeout_s": 300, "expires_at": 1.0}, 300)
        self.assertEqual((answer, waited), ({"status": "declined"}, 12.5))
        request = self.hermes.sent[0]
        self.assertEqual((request.method, request.sid, request.timeout), ("hervi.phone_tool", SID, 300))

    def test_ask_declares_the_method_if_this_process_has_not(self):
        self.hermes.settle_early()
        self.plugin.bridge.ask(SID, {}, 10)
        self.assertIn("hervi.phone_tool", self.hermes.server_requests_table)


class HermesFactsTests(PluginTest):
    def test_the_tool_call_limit(self):
        bridge = self.plugin.bridge
        self.assertEqual(bridge.tool_call_cap(), 420.0)
        self.hermes.config["timeouts"] = {"tools": {"sequential_call": 200}}
        self.assertEqual(bridge.tool_call_cap(), 200.0)
        self.hermes.config["timeouts"] = {"tools": {"concurrent_batch": 0}}
        self.assertIsNone(bridge.tool_call_cap())
        self.hermes.modules["agent.tool_executor"]._resolve_sequential_tool_timeout = lambda: 99.0
        self.assertEqual(bridge.tool_call_cap(), 99.0)

    def test_the_tool_call_limit_without_agent_deadline(self):
        with mock.patch.dict(sys.modules, {"agent.deadline": None}):
            sys.modules.pop("agent.tool_executor", None)
            self.assertEqual(self.plugin.bridge.tool_call_cap(), 420.0)

    def test_config_and_version(self):
        self.assertEqual(self.plugin.bridge.read_config(), self.hermes.config)
        self.assertEqual(self.plugin.bridge.hermes_version(), "0.22.5")
        with mock.patch.dict(sys.modules, {"hermes_cli.config": None, "hermes_cli.plugins_manifest": None}):
            self.assertEqual(self.plugin.bridge.read_config(), {})
            self.assertEqual(self.plugin.bridge.hermes_version(), "unknown")


if __name__ == "__main__":
    unittest.main()
