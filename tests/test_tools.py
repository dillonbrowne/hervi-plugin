"""The tool handlers end to end over fake internals: every guard, every outcome, the request, the logs."""

from __future__ import annotations

import json
import os
import time
import unittest
from unittest import mock

try:
    from .support import SID, PluginTest
except ImportError:
    from support import SID, PluginTest  # type: ignore[no-redef]


def answering(example_answer):
    """A responder that answers like the contract example, for this request's call id."""
    def build(request):
        answer = dict(example_answer)
        if "call_id" in answer:
            answer["call_id"] = request.params["call_id"]
        return answer
    return build


class RequestTests(PluginTest):
    def test_the_request_the_phone_gets(self):
        self.hermes.answer_with(lambda request: None, waited=1)
        before = time.time()
        self.call("hervi_reminders_add", {"title": " Call Grandma ", "day": "today", "time": "16:15", "list": None})
        request = self.hermes.sent[0]
        params = request.params
        self.assertEqual(request.method, "hervi.phone_tool")
        self.assertEqual(request.sid, SID)
        self.assertEqual(set(params), {"schema", "call_id", "tool", "arguments", "timeout_s", "expires_at"})
        self.assertEqual(params["schema"], 1)
        self.assertRegex(params["call_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(params["tool"], "hervi_reminders_add")
        self.assertEqual(params["arguments"], {"title": "Call Grandma", "day": "today", "time": "16:15"})
        self.assertEqual((params["timeout_s"], request.timeout), (300, 300))
        self.assertGreaterEqual(params["expires_at"], before + 300 - 0.01)
        self.assertLessEqual(params["expires_at"], time.time() + 300 + 0.01)

    def test_every_call_gets_its_own_call_id(self):
        self.hermes.settle_early()
        self.call("hervi_location_get")
        self.call("hervi_location_get")
        self.assertNotEqual(self.hermes.sent[0].params["call_id"], self.hermes.sent[1].params["call_id"])

    def test_the_wait_comes_from_the_plugin_setting_clamped(self):
        self.hermes.settle_early()
        for setting, expected in ((60, 60), (2, 10), (1000, 300), ("soon", 300)):
            with self.subTest(setting=setting):
                ctx = type(self.ctx)(settings={"timeout_s": setting})
                self.call("hervi_location_get", ctx=ctx)
                self.assertEqual(self.hermes.sent[-1].params["timeout_s"], expected)
                self.assertEqual(self.hermes.sent[-1].timeout, expected)

    def test_the_wait_stays_under_hermes_s_tool_call_limit(self):
        self.hermes.settle_early()
        self.hermes.config["timeouts"] = {"tools": {"sequential_call": 240}}
        self.call("hervi_location_get")
        self.assertEqual(self.hermes.sent[0].params["timeout_s"], 210)

    def test_hermes_keyword_arguments_are_accepted(self):
        self.hermes.settle_early()
        result = self.call("hervi_location_get", {}, task_id="t", session_id="s", user_task=None)
        self.assertEqual(result["error"], "not_delivered")


class OutcomeTests(PluginTest):
    def test_every_contract_example_reaches_the_model_as_written(self):
        self.hermes.config = {"plugins": {"entries": {"hervi": {"settings": {"health": True}}}}}
        for tool, example in self.examples():
            with self.subTest(tool=tool, example=example["name"]):
                self.hermes.answer_with(answering(example["answer"]))
                self.assertEqual(self.call(tool, example["arguments"]), example["model_result"])
                self.assertEqual(self.hermes.sent[-1].params["arguments"], example["arguments"])

    def test_nothing_by_the_deadline_is_no_answer(self):
        self.hermes.responder = lambda request: (None, request.timeout)
        result = self.call("hervi_reminders_add", {"title": "Call Grandma"})
        self.assertEqual(result, {"ok": False, "error": "no_answer",
                                  "message": self.contract.errors["no_answer"].message})
        self.hermes.responder = lambda request: (None, request.timeout - 0.5)
        self.assertEqual(self.call("hervi_location_get")["error"], "no_answer")

    def test_nothing_early_is_not_delivered(self):
        for waited in (0.0, 3.0, 298.9):
            with self.subTest(waited=waited):
                self.hermes.responder = lambda request, waited=waited: (None, waited)
                self.assertEqual(self.call("hervi_location_get")["error"], "not_delivered")

    def test_an_answer_for_another_call_is_unavailable(self):
        answer = self.example("hervi_location_get", "found")["answer"]
        self.hermes.answer_with(lambda request: dict(answer))  # the example's own call id, not this call's
        self.assertEqual(self.call("hervi_location_get")["error"], "unavailable")

    def test_an_empty_answer_is_unavailable(self):
        self.hermes.answer_with(lambda request: {})
        self.assertEqual(self.call("hervi_location_get")["error"], "unavailable")

    def test_a_failure_inside_hermes_is_internal_and_never_raises(self):
        self.hermes.send_error = ValueError("invalid params for hervi.phone_tool: title=Secret stuff")
        result = self.call("hervi_reminders_add", {"title": "Secret stuff"})
        self.assertEqual(result["error"], "internal")
        self.assertNotIn("Secret", self.logs.text)
        self.assertIn("internal error ValueError at fakes.py:", self.logs.text)

    def test_a_failing_guard_is_internal_too(self):
        self.register()
        del self.hermes.modules["gateway.session_context"].get_session_env  # gone after the probe passed
        self.assertEqual(self.call("hervi_location_get")["error"], "internal")


class GuardTests(PluginTest):
    def assertNotAvailable(self, tool="hervi_location_get", arguments=None):
        result = self.call(tool, arguments)
        self.assertEqual(result, {"ok": False, "error": "not_available",
                                  "message": self.contract.errors["not_available"].message})
        self.assertEqual(self.hermes.sent, [], "nothing may reach a phone")

    def test_turn_isolation(self):
        with mock.patch.dict(os.environ, {"HERMES_COMPUTE_HOST_CHILD": "1"}):
            self.assertNotAvailable()

    def test_the_plugin_host(self):
        with mock.patch.dict(os.environ, {"HERMES_PLUGIN_HOST_PROCESS": "1"}):
            self.assertNotAvailable()

    def test_not_the_dashboard(self):
        self.register()
        self.hermes.set_dashboard(False)
        self.assertNotAvailable()

    def test_no_chat_or_an_unknown_chat(self):
        self.hermes.session_env.pop("HERMES_UI_SESSION_ID")
        self.assertNotAvailable()
        self.hermes.session_env["HERMES_UI_SESSION_ID"] = "00000000"
        self.assertNotAvailable()

    def test_a_chat_from_another_app(self):
        self.hermes.sessions[SID]["source"] = "desktop"
        self.assertNotAvailable("hervi_reminders_add", {"title": "Call Grandma"})

    def test_the_guard_comes_before_the_argument_check(self):
        self.hermes.sessions[SID]["source"] = "telegram"
        self.assertNotAvailable("hervi_reminders_add", {"nonsense": 1})


class ArgumentTests(PluginTest):
    def test_bad_arguments_never_reach_the_phone(self):
        result = self.call("hervi_calendar_add", {"title": "Dentist", "day": "2026-02-30"})
        self.assertEqual(result["error"], "invalid_arguments")
        self.assertEqual(result["detail"], "'day' must be today, tomorrow or a date YYYY-MM-DD that exists.")
        self.assertEqual(result["message"], self.contract.errors["invalid_arguments"].message)
        self.assertEqual(self.hermes.sent, [])

    def test_non_object_arguments(self):
        self.register()
        result = json.loads(self.ctx.handler("hervi_location_get")("not an object"))
        self.assertEqual(result["error"], "invalid_arguments")


class HealthTests(PluginTest):
    def test_a_health_call_with_the_setting_off_never_reaches_the_phone(self):
        self.hermes.settle_early()
        result = self.call("hervi_health_cycle", {"days": 10})
        self.assertEqual(result["error"], "health_not_offered")
        self.assertEqual(self.hermes.sent, [])
        self.assertIn("health is off for this profile", self.logs.text)
        self.assertNotIn("hervi_health_cycle", self.logs.text)

    def test_a_health_call_with_the_setting_on_goes_to_the_phone(self):
        self.hermes.config = {"plugins": {"entries": {"hervi": {"settings": {"health": "on"}}}}}
        self.hermes.settle_early()
        self.call("hervi_health_sleep", {"count": 3})
        self.assertEqual(self.hermes.sent[0].params["tool"], "hervi_health_sleep")

    def test_other_tools_ignore_the_health_setting(self):
        self.hermes.settle_early()
        self.assertEqual(self.call("hervi_location_get")["error"], "not_delivered")
        self.assertEqual(len(self.hermes.sent), 1)


class LogTests(PluginTest):
    VALUES = ("Grandma-7731", "Zanzibar Street", "2026-11-13", "17:45", "Atlantis-9", "Book club 0042",
              "6A1E5B0C", "Brooklyn", "America/New_York", "Passcode")

    def test_logs_hold_names_and_outcomes_never_values(self):
        examples = {name: example for name, example in self.examples() if example["name"] in
                    ("added", "found", "ambiguous", "listed")}
        self.assertTrue(examples)
        calls = [
            ("hervi_reminders_add", {"title": "Grandma-7731", "day": "2026-11-13", "time": "17:45",
                                     "notes": "Passcode 1234"}, "added"),
            ("hervi_calendar_add", {"title": "Book club 0042", "day": "today", "location": "Zanzibar Street"},
             None),
            ("hervi_weather_get", {"place": "Atlantis-9"}, None),
            ("hervi_location_get", {}, "found"),
        ]
        found = self.example("hervi_location_get", "found")["answer"]
        added = self.example("hervi_reminders_add", "added")["answer"]
        for tool, arguments, answer in calls:
            source = {"added": added, "found": found}.get(answer)
            if source:
                self.hermes.answer_with(answering(source))
            else:
                self.hermes.settle_early()
            self.call(tool, arguments)
        self.call("hervi_calendar_add", {"title": "Book club 0042", "day": "Zanzibar Street"})  # invalid
        self.hermes.sessions[SID]["source"] = "desktop"
        self.call("hervi_weather_get", {"place": "Atlantis-9"})  # refused
        text = self.logs.text
        for value in self.VALUES:
            self.assertNotIn(value, text)
        self.assertIn("hervi_reminders_add call ", text)
        self.assertIn("arguments: day, notes, time, title", text)
        self.assertIn(": ok after 4.0 s", text)
        self.assertIn("settled early with nothing", text)
        self.assertIn("invalid arguments", text)
        self.assertIn("not available: the chat isn't from the Hervi app", text)
        self.assertRegex(text, r"call [0-9a-f]{8} \(chat a1b2\)")
        self.assertNotRegex(text, r"[0-9a-f]{32}")

    def test_a_health_call_logs_its_family_not_its_area(self):
        self.hermes.config = {"plugins": {"entries": {"hervi": {"settings": {"health": True}}}}}
        self.hermes.settle_early()
        self.call("hervi_health_sleep", {"end_day": "2026-11-13", "count": 5})
        text = self.logs.text
        self.assertIn("phone tool health call ", text)
        self.assertNotIn("hervi_health_sleep", text)
        self.assertNotIn("2026-11-13", text)
        self.assertIn("arguments: count, end_day", text)

    def test_one_line_per_call(self):
        self.register()
        before = len(self.logs.records)
        self.hermes.settle_early()
        self.call("hervi_location_get")
        lines = [record for record in self.logs.records[before:] if "Hervi phone tool" in record.getMessage()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].name, "hermes_plugins.hervi")


if __name__ == "__main__":
    unittest.main()
