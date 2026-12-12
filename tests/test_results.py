"""What the model gets back for each phone answer and plugin outcome (results.py), against the contract."""

from __future__ import annotations

import copy
import json
import unittest

try:
    from .support import PluginTest
except ImportError:
    from support import PluginTest  # type: ignore[no-redef]


class AnswerMappingTests(PluginTest):
    def map(self, tool: str, answer, call_id: str = None):
        call_id = call_id if call_id is not None else (answer.get("call_id") if isinstance(answer, dict) else "x")
        return self.plugin.results.from_answer(self.contract, self.contract.tool(tool), answer, call_id)

    def test_every_contract_example_maps_to_its_model_result(self):
        for tool, example in self.examples():
            with self.subTest(tool=tool, example=example["name"]):
                result, outcome = self.map(tool, example["answer"])
                self.assertEqual(result, example["model_result"])
                self.assertEqual(json.loads(self.plugin.results.render(result)), example["model_result"])

    def test_outcome_labels_name_the_status_and_reason_only(self):
        self.assertEqual(self.map("hervi_reminders_add", self.example("hervi_reminders_add", "added")["answer"])[1],
                         "ok")
        self.assertEqual(self.map("hervi_reminders_add", self.example("hervi_reminders_add", "declined")["answer"])[1],
                         "declined")
        self.assertEqual(self.map("hervi_reminders_complete",
                                  self.example("hervi_reminders_complete", "ambiguous")["answer"])[1],
                         "failed: ambiguous")

    def test_location_and_permission_restricted_and_too_late(self):
        answer = {"status": "failed", "schema": 1, "call_id": "c", "reason": "permission_denied",
                  "permission": "location"}
        result, _ = self.map("hervi_weather_get", answer)
        self.assertEqual((result["error"], result["permission"]), ("permission_off", "location"))
        answer = {"status": "failed", "schema": 1, "call_id": "c", "reason": "too_late"}
        self.assertEqual(self.map("hervi_reminders_add", answer)[0]["error"], "too_late")
        answer = {"status": "failed", "schema": 1, "call_id": "c", "reason": "unsupported_tool",
                  "detail": "hervi_reminders_add"}
        result, _ = self.map("hervi_reminders_add", answer)
        self.assertEqual(result["error"], "app_update_needed")
        self.assertNotIn("detail", result)

    def test_a_refusal_without_a_call_id_is_still_the_phone_s_answer(self):
        answer = {"status": "failed", "schema": 1, "reason": "app_update_needed"}
        self.assertEqual(self.map("hervi_reminders_add", answer, call_id="mine")[0]["error"], "app_update_needed")

    def test_a_newer_schema_number_is_accepted(self):
        answer = {"status": "declined", "schema": 2, "call_id": "c"}
        self.assertEqual(self.map("hervi_reminders_add", answer)[0]["error"], "declined")

    def test_malformed_answers_are_unavailable(self):
        good = self.example("hervi_location_get", "found")["answer"]
        cases = {
            "not an object": "nope",
            "unknown status": {**good, "status": "maybe"},
            "no schema": {k: v for k, v in good.items() if k != "schema"},
            "another call's answer": {**good, "call_id": "someone-else"},
            "ok without result or phone": {k: v for k, v in good.items() if k != "phone"},
            "unknown reason": {"status": "failed", "schema": 1, "call_id": good["call_id"], "reason": "cosmic_rays"},
        }
        unavailable = self.contract.errors["unavailable"].message
        for label, answer in cases.items():
            with self.subTest(label):
                result, outcome = self.map("hervi_location_get", answer, call_id=good["call_id"])
                self.assertEqual(result, {"ok": False, "error": "unavailable", "message": unavailable})
                self.assertTrue(outcome.startswith("malformed"), outcome)
        result, _ = self.map("hervi_location_get", {**good, "call_id": None}, call_id=good["call_id"])
        self.assertEqual(result["error"], "unavailable")

    def test_ok_results_keep_only_what_the_result_schema_names(self):
        answer = copy.deepcopy(self.example("hervi_calendar_list", "listed")["answer"])
        event = answer["result"]["events"][0]
        event.update({"notes": "Passcode 4417", "url": "https://meet.example/abc", "attendees": ["Sam"]})
        answer["result"]["latitude"] = 40.7
        answer["result"]["ok"] = False
        answer["phone"]["latitude"] = 40.7
        result, outcome = self.map("hervi_calendar_list", answer)
        self.assertEqual(outcome, "ok")
        text = json.dumps(result)
        for leaked in ("Passcode", "meet.example", "Sam\"", "latitude", "attendees"):
            self.assertNotIn(leaked, text)
        self.assertIs(result["ok"], True)
        self.assertEqual(result, self.example("hervi_calendar_list", "listed")["model_result"])

    def test_ok_results_cut_lists_and_text_at_the_schema_limits(self):
        answer = copy.deepcopy(self.example("hervi_reminders_list", "listed")["answer"])
        reminder = answer["result"]["reminders"][0]
        answer["result"]["reminders"] = [dict(reminder, title="t" * 300) for _ in range(60)]
        result, _ = self.map("hervi_reminders_list", answer)
        self.assertEqual(len(result["reminders"]), 50)
        self.assertEqual(len(result["reminders"][0]["title"]), 200)

    def test_extra_keys_that_do_not_fit_the_error_schema_are_dropped(self):
        answer = {"status": "failed", "schema": 1, "call_id": "c", "reason": "ambiguous",
                  "candidates": [{"label": "A", "secret": "x"}]}
        self.assertNotIn("candidates", self.map("hervi_reminders_complete", answer)[0])
        answer = {"status": "failed", "schema": 1, "call_id": "c", "reason": "not_found", "detail": "x" * 201}
        self.assertNotIn("detail", self.map("hervi_reminders_complete", answer)[0])
        answer = {"status": "failed", "schema": 1, "call_id": "c", "reason": "permission_denied",
                  "permission": "camera"}
        result = self.map("hervi_reminders_add", answer)[0]
        self.assertEqual(result["error"], "permission_off")
        self.assertNotIn("permission", result)


class PluginOutcomeTests(PluginTest):
    def test_the_plugin_s_own_outcomes(self):
        results = self.plugin.results
        expected = {results.TIMEOUT: "no_answer", results.SETTLED_EARLY: "not_delivered",
                    results.NOT_A_HERVI_CHAT: "not_available", results.INVALID_ARGUMENTS: "invalid_arguments",
                    results.MALFORMED_ANSWER: "unavailable", results.EXCEPTION: "internal"}
        for source, code in expected.items():
            with self.subTest(source):
                result = results.error(self.contract, source)
                self.assertEqual(result, {"ok": False, "error": code,
                                          "message": self.contract.errors[code].message})

    def test_fixed_messages(self):
        messages = {code: error.message for code, error in self.contract.errors.items()}
        self.assertEqual(messages["no_answer"],
                         "Nobody answered on the phone in time. Nothing was done. You can offer to try again.")
        self.assertEqual(messages["not_delivered"],
                         "The Hervi app didn't take the request. It may be closed or need an update, or another app "
                         "has this chat open. Nothing was done.")
        self.assertEqual(messages["not_available"],
                         "Phone tools work only in chats from the Hervi iPhone app. Nothing was done.")

    def test_invalid_arguments_carries_the_detail(self):
        result = self.plugin.results.error(self.contract, self.plugin.results.INVALID_ARGUMENTS,
                                           detail="'day' is required.")
        self.assertEqual(result["detail"], "'day' is required.")
        self.assertEqual(result["error"], "invalid_arguments")

    def test_an_unknown_source_is_an_internal_error(self):
        self.assertEqual(self.plugin.results.error(self.contract, "plugin:nonsense")["error"], "internal")


if __name__ == "__main__":
    unittest.main()
