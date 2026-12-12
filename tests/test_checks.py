"""Argument checks, config findings and the timeout clamp (checks.py)."""

from __future__ import annotations

import unittest

try:
    from .support import PluginTest
except ImportError:
    from support import PluginTest  # type: ignore[no-redef]


class ArgumentTests(PluginTest):
    def clean(self, tool: str, arguments):
        return self.plugin.checks.clean_arguments(self.contract, self.contract.tool(tool), arguments)

    def problem(self, tool: str, arguments) -> str:
        with self.assertRaises(self.plugin.checks.ArgumentProblem) as caught:
            self.clean(tool, arguments)
        detail = str(caught.exception)
        self.assertLessEqual(len(detail), 200)
        self.assertTrue(detail.isascii())
        return detail

    def test_every_contract_example_passes_unchanged(self):
        for tool, example in self.examples():
            with self.subTest(tool=tool, example=example["name"]):
                self.assertEqual(self.clean(tool, example["arguments"]), example["arguments"])

    def test_no_arguments_is_an_empty_object(self):
        self.assertEqual(self.clean("hervi_location_get", None), {})
        self.assertEqual(self.clean("hervi_reminders_list", {}), {})

    def test_light_normalizing(self):
        cleaned = self.clean("hervi_reminders_add", {
            "title": "  Call Grandma ", "day": "Today", "time": "9:05", "priority": "HIGH", "list": None,
            "notes": "   "})
        self.assertEqual(cleaned, {"title": "Call Grandma", "day": "today", "time": "09:05", "priority": "high"})
        self.assertEqual(self.clean("hervi_calendar_list", {"days": "3", "limit": 10.0}), {"days": 3, "limit": 10})
        self.assertEqual(self.clean("hervi_reminders_list", {"include_completed": "true"}),
                         {"include_completed": True})

    def test_required_arguments(self):
        self.assertEqual(self.problem("hervi_reminders_add", {}), "'title' is required.")
        self.assertEqual(self.problem("hervi_calendar_add", {"title": "Dentist"}), "'day' is required.")
        self.assertEqual(self.problem("hervi_reminders_add", {"title": "   "}), "'title' can't be empty.")

    def test_unknown_arguments_are_named(self):
        detail = self.problem("hervi_location_get", {"precise": True})
        self.assertEqual(detail, "'precise' is not an argument of hervi_location_get.")
        detail = self.problem("hervi_weather_get", {"lat": 1, "lon": 2})
        self.assertEqual(detail, "'lat', 'lon' are not arguments of hervi_weather_get.")

    def test_days_and_times_must_exist(self):
        self.assertIn("'day' must be today, tomorrow or a date YYYY-MM-DD that exists",
                      self.problem("hervi_calendar_add", {"title": "Party", "day": "2026-02-30"}))
        self.assertIn("'day' must be", self.problem("hervi_calendar_add", {"title": "Party", "day": "next Friday"}))
        self.assertIn("'time' must be a time HH:MM on a 24-hour clock",
                      self.problem("hervi_reminders_add", {"title": "Nap", "time": "24:00"}))
        self.assertIn("'start_time' must be", self.problem("hervi_calendar_add",
                                                         {"title": "Nap", "day": "today", "start_time": "2pm"}))
        self.assertIn("'due_by' must be", self.problem("hervi_reminders_list", {"due_by": "2026-13-01"}))

    def test_types_ranges_lengths_and_enums(self):
        self.assertEqual(self.problem("hervi_calendar_list", {"days": 0}), "'days' must be from 1 to 31.")
        self.assertEqual(self.problem("hervi_calendar_list", {"days": 32}), "'days' must be from 1 to 31.")
        self.assertEqual(self.problem("hervi_calendar_list", {"days": True}), "'days' must be a whole number.")
        self.assertEqual(self.problem("hervi_calendar_list", {"days": 2.5}), "'days' must be a whole number.")
        self.assertEqual(self.problem("hervi_reminders_list", {"limit": 51}), "'limit' must be from 1 to 50.")
        self.assertEqual(self.problem("hervi_reminders_add", {"title": "x" * 201}),
                         "'title' is longer than 200 characters.")
        self.assertEqual(self.problem("hervi_reminders_add", {"title": 7}), "'title' must be text.")
        self.assertEqual(self.problem("hervi_reminders_add", {"title": "Buy milk", "priority": "urgent"}),
                         "'priority' must be one of none, low, medium, high.")
        self.assertEqual(self.problem("hervi_reminders_list", {"include_completed": "yes"}),
                         "'include_completed' must be true or false.")

    def test_several_problems_are_listed_together(self):
        detail = self.problem("hervi_calendar_add", {"title": "", "day": "someday", "color": "red"})
        self.assertEqual(detail, "'color' is not an argument of hervi_calendar_add; 'title' can't be empty; "
                                 "'day' must be today, tomorrow or a date YYYY-MM-DD that exists.")

    def test_details_never_quote_values(self):
        secret = "Pick up the 7731 package"
        detail = self.problem("hervi_reminders_add", {"title": secret + "x" * 200, "day": "Purple-Monday",
                                                       "time": "99:99"})
        for value in (secret, "Purple", "99:99"):
            self.assertNotIn(value, detail)

    def test_a_long_detail_is_cut(self):
        arguments = {"title": 1, "day": "someday", "start_time": "noon", "duration_minutes": 0, "location": 2,
                     "notes": 3, "calendar": 4, "colour": "red"}
        detail = self.problem("hervi_calendar_add", arguments)
        self.assertEqual(len(detail), 200)
        self.assertTrue(detail.endswith("..."))

    def test_arguments_must_be_an_object(self):
        self.assertEqual(self.problem("hervi_location_get", ["x"]), "The arguments must be an object.")


class ConfigTests(PluginTest):
    def findings(self, config):
        return self.plugin.checks.config_findings(config)

    def test_the_family_profile_shape_with_the_toolset(self):
        config = {"plugins": {"enabled": ["hervi"]},
                  "agent": {"disabled_toolsets": ["terminal", "web"]},
                  "platform_toolsets": {"cli": ["clarify", "memory", "session_search", "todo", "hervi_phone"]}}
        findings = self.findings(config)
        self.assertEqual(findings["enabled"], (True, "plugins.enabled lists hervi"))
        self.assertEqual(findings["toolset"], ("on", "platform_toolsets.cli lists hervi_phone"))
        self.assertEqual(findings["isolation"], [])

    def test_the_toolset_off_or_by_default(self):
        state = self.plugin.checks.toolset_state
        self.assertEqual(state({"agent": {"disabled_toolsets": ["hervi_phone"]},
                                "platform_toolsets": {"cli": ["hervi_phone"]}})[0], "off")
        self.assertEqual(state({"agent": {"disabled_toolsets": "[terminal, hervi_phone]"}})[0], "off")
        self.assertEqual(state({"platform_toolsets": {"cli": ["clarify"]},
                                "known_plugin_toolsets": {"cli": ["hervi_phone"]}})[0], "off")
        self.assertEqual(state({"platform_toolsets": {"cli": ["clarify"]}})[0], "default")
        self.assertEqual(state({})[0], "default")
        self.assertEqual(state({"platform_toolsets": {"cli": "[clarify, hervi_phone]"}})[0], "on")
        self.assertEqual(state({"platform_toolsets": {"cli": "clarify"},
                                "known_plugin_toolsets": {"cli": ["hervi_phone"]}})[0], "off")

    def test_plugin_enabled(self):
        enabled = self.plugin.checks.plugin_enabled
        self.assertFalse(enabled({})[0])
        self.assertFalse(enabled({"plugins": {"enabled": ["hervi"], "disabled": ["hervi"]}})[0])
        self.assertTrue(enabled({"plugins": {"enabled": "hervi, other"}})[0])

    def test_isolation_modes_that_break_phone_tools(self):
        problems = self.plugin.checks.isolation_problems({"plugins": {"isolation": "host"},
                                                          "dashboard": {"turn_isolation": True}})
        self.assertEqual(len(problems), 2)
        self.assertIn("plugins.isolation is host", problems[0])
        self.assertIn("dashboard.turn_isolation is on", problems[1])
        self.assertEqual(self.plugin.checks.isolation_problems({"plugins": {"isolation": "in-process"},
                                                                "dashboard": {"turn_isolation": False}}), [])

    def test_tool_search_note(self):
        notes = self.plugin.checks.tool_search_notes
        self.assertEqual(len(notes({})), 1)
        self.assertEqual(notes({"tools": {"tool_search": {"enabled": "off"}}}), [])
        self.assertEqual(notes({"tools": {"tool_search": {"enabled": False}}}), [])

    def test_garbage_config_is_survivable(self):
        findings = self.findings({"plugins": "nope", "agent": 3, "platform_toolsets": ["cli"]})
        self.assertFalse(findings["enabled"][0])
        self.assertEqual(findings["toolset"][0], "default")
        self.assertEqual(self.findings(None)["toolset"][0], "default")


class TimeoutTests(PluginTest):
    def clamp(self, configured, cap):
        return self.plugin.checks.effective_timeout(self.contract, configured, cap)

    def test_the_default_wait_is_300_seconds_under_the_default_420_second_limit(self):
        self.assertEqual(self.clamp(None, 420.0), (300, []))
        self.assertEqual(self.clamp(300, None), (300, []))

    def test_the_wait_stays_within_10_and_300_seconds(self):
        self.assertEqual(self.clamp(5, 420.0)[0], 10)
        self.assertEqual(self.clamp(900, 420.0)[0], 300)
        self.assertEqual(self.clamp(120, 420.0), (120, []))
        self.assertEqual(self.clamp(45.9, 420.0)[0], 45)

    def test_the_wait_stays_30_seconds_under_the_tool_call_limit(self):
        seconds, notes = self.clamp(300, 200.0)
        self.assertEqual(seconds, 170)
        self.assertIn("outside 10..170", notes[0])
        seconds, notes = self.clamp(300, 25.0)
        self.assertEqual(seconds, 10)
        self.assertTrue(any("too short" in note for note in notes))

    def test_a_bad_setting_falls_back_to_the_default(self):
        seconds, notes = self.clamp("five minutes", 420.0)
        self.assertEqual(seconds, 300)
        self.assertIn("not a number", notes[0])
        self.assertEqual(self.clamp(True, 420.0)[0], 300)


if __name__ == "__main__":
    unittest.main()
