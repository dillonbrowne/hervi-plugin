"""The public plugin API boundary. Labels are routing hints, never permission to run an action."""

from __future__ import annotations

import json
import sys
import unittest
from unittest import mock

try:
    from . import fakes
    from .support import SID, PluginTest
except ImportError:
    import fakes
    from support import SID, PluginTest


class ProbeTests(PluginTest):
    def test_every_public_api_present(self):
        self.assertTrue(self.plugin.bridge.probe(self.ctx).ok)
        self.assertTrue(self.plugin.bridge.probe_push(self.ctx).ok)

    def test_a_missing_session_api_disables_registration(self):
        for name in ("session_client", "session_source", "turn_client", "turn_origin",
                     "in_delegated_child", "fork_origin", "session_viewers"):
            with self.subTest(name=name), mock.patch.object(self.hermes.session, name, None):
                self.assertFalse(self.plugin.bridge.probe(self.ctx).ok)
                ctx = self.register(fakes.RecordingContext())
                self.assertEqual((ctx.tools, ctx.hooks, ctx.rpcs), ({}, {}, {}))

    def test_missing_rpc_does_not_disable_phone_tools(self):
        self.ctx.register_rpc = None
        ctx = self.register()
        self.assertEqual((ctx.hooks, ctx.rpcs), ({}, {}))
        self.assertEqual(len(ctx.tools), 20)

    def test_a_missing_module(self):
        with mock.patch.dict(sys.modules, {"hermes_cli.plugin_rpc": None}):
            self.assertFalse(self.plugin.bridge.probe(self.ctx).ok)


class TurnTests(PluginTest):
    def test_one_viewer_on_the_calling_hervi_session(self):
        self.assertEqual(self.plugin.bridge.current_turn(), self.plugin.bridge.Turn(SID))

    def test_a_missing_or_ambiguous_viewer_never_gets_a_request(self):
        mobile = fakes.CLIENT
        for viewers in (None, [], [mobile, mobile], [mobile, {}], [{}], [{"name": "hervi"}],
                        [{"name": "hervi", "kind": "desktop"}], [{"name": "other", "kind": "mobile"}]):
            with self.subTest(viewers=viewers):
                self.hermes.viewers = viewers
                self.assertEqual(self.call("hervi_location_get")["error"], "not_available")
        self.assertEqual(self.hermes.sent, [])

    def test_a_missing_or_different_creator_or_submitter_is_refused(self):
        for field in ("creator", "submitter"):
            for client in (None, {}, {"name": "other", "kind": "mobile"}, {"name": "hervi", "kind": "desktop"}):
                with self.subTest(field=field, client=client), mock.patch.object(self.hermes, field, client):
                    self.assertTrue(self.plugin.bridge.current_turn().refusal)

    def test_automated_and_delegated_turns_cannot_use_a_parent_phone(self):
        for field, value in (("delegated", True), ("fork", "side_question"), ("origin", "kanban_wake")):
            with self.subTest(field=field), mock.patch.object(self.hermes, field, value):
                self.assertTrue(self.plugin.bridge.current_turn().refusal)
                self.assertFalse(self.plugin.bridge.push_chat().chat_id)

    def test_the_session_and_payload_cannot_be_overridden_by_callers(self):
        self.hermes.settle_early()
        self.call("hervi_location_get", session_id="other-chat", plugin="other", payload={"secret": "x"})
        request, = self.hermes.sent
        self.assertEqual(request.sid, SID)
        self.assertEqual(request.params["arguments"], {})
        self.assertEqual(set(request.params) | {"session_id"},
                         set(self.contract.data["request_params"]["properties"]))

    def test_the_default_and_disabling_after_registration_both_fail_closed(self):
        self.hermes.config = {}
        ctx = self.register()
        entry = ctx.tools["hervi_location_get"]
        self.assertFalse(entry["check_fn"]())
        self.assertEqual(self.call("hervi_location_get")["error"], "not_available")
        self.hermes.config = fakes.profile()
        self.assertTrue(entry["check_fn"]())
        self.hermes.config = fakes.profile(phone_tools=False, health=True)
        self.assertFalse(ctx.tools["hervi_health_sleep"]["check_fn"]())
        self.assertEqual(self.call("hervi_location_get")["error"], "not_available")
        self.assertEqual(self.hermes.sent, [])


class AskTests(PluginTest):
    def test_ask_sends_the_request_and_measures_the_wait(self):
        self.hermes.answer_with(lambda request: {"status": "declined"}, waited=12.5)
        answer, waited = self.plugin.bridge.ask(self.ctx.request_client, SID, {"schema": 1}, 300)
        self.assertEqual((answer, waited), ({"status": "declined"}, 12.5))
        request, = self.hermes.sent
        self.assertEqual((request.method, request.sid, request.timeout), ("phone_tool", SID, 300))

    def test_viewer_failure_is_never_retried_or_quoted(self):
        for reason in ("failed", "unanswered"):
            self.ctx.request_client = mock.Mock(side_effect=fakes.PluginClientRequestError("private", reason))
            self.register()
            result = self.call("hervi_location_get")
            self.assertEqual(result["error"], "not_delivered")
            self.ctx.request_client.assert_called_once()
            self.assertNotIn("private", self.logs.text + json.dumps(result))


class HermesFactsTests(PluginTest):
    def test_the_tool_call_limit(self):
        bridge = self.plugin.bridge
        self.assertEqual(bridge.tool_call_cap(), 420.0)
        for settings, expected in (({"sequential_call": 200}, 200.0), ({"concurrent_batch": 0}, None),
                                   ({"concurrent_batch": 321, "sequential_call": 99}, 99.0),
                                   ({"sequential_call": True}, 420.0), ({"sequential_call": float("nan")}, 420.0)):
            self.hermes.config["timeouts"] = {"tools": settings}
            self.assertEqual(bridge.tool_call_cap(), expected)

    def test_config_and_version(self):
        self.assertEqual(self.plugin.bridge.read_config(), self.hermes.config)
        self.assertEqual(self.plugin.bridge.hermes_version(), "1.0.4")
        with mock.patch.dict(sys.modules, {"hermes_cli.config": None, "hermes_cli.version_info": None}):
            self.assertEqual(self.plugin.bridge.read_config(), {})
            self.assertEqual(self.plugin.bridge.hermes_version(), "unknown")


if __name__ == "__main__":
    unittest.main()
