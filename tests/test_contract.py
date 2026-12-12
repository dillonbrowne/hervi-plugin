"""The bundled contract: identical to the repository's, loaded and checked, and the model-facing schemas clean."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

try:
    from .support import PLUGIN, REPO, PluginTest
except ImportError:
    from support import PLUGIN, REPO, PluginTest  # type: ignore[no-redef]

BUNDLED = PLUGIN / "contract" / "phone-tools.json"
SOURCE = REPO / "contract" / "phone-tools.json"
TOOLS = ["hervi_reminders_add", "hervi_reminders_list", "hervi_reminders_complete", "hervi_calendar_list",
         "hervi_calendar_add", "hervi_weather_get", "hervi_location_get"] + [
    "hervi_health_" + area for area in ("activity", "sleep", "heart", "body", "workouts", "mindfulness", "nutrition", "mobility", "cycle", "mood", "medications", "symptoms", "alcohol")]


def provides_tools(manifest: Path, field: str = "provides_tools") -> list:
    """plugin.yaml's top-level provides_tools (or another) block list (the manifest uses no other form)."""
    names, inside = [], False
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if re.match(rf"^{field}:\s*$", line):
            inside = True
            continue
        if inside:
            item = re.match(r"^\s+-\s+(\S+)", line)
            if item:
                names.append(item.group(1))
            elif line.strip() and not line.lstrip().startswith("#"):
                break
    return names


def provides_hooks(manifest: Path) -> list:
    return provides_tools(manifest, "provides_hooks")


class InstallScanTests(unittest.TestCase):
    def test_no_shipped_file_says_the_word_hermes_s_install_scan_blocks(self):
        """`hermes plugins install` from a non-catalog source refuses a plugin with a HIGH finding, and its scan
        (tools/skills_guard.py `sudo_usage`) rates the bare word as privilege escalation, even in a comment."""
        word = re.compile(r"\bsu" + r"do\b", re.IGNORECASE)
        found = []
        for path in sorted(PLUGIN.rglob("*")):
            parts = path.relative_to(PLUGIN).parts
            if not path.is_file() or parts[0] == "tests" or "__pycache__" in parts:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if word.search(line):
                    found.append(f"{'/'.join(parts)}:{number}")
        self.assertEqual(found, [])


class BundledContractTests(PluginTest):
    @unittest.skipUnless(SOURCE.is_file(), "outside the repository (an installed copy)")
    def test_the_bundled_copy_is_byte_identical_to_the_repository_contract(self):
        self.assertEqual(BUNDLED.read_bytes(), SOURCE.read_bytes())

    def test_it_is_the_phone_tools_contract_version_1(self):
        contract = self.contract
        self.assertEqual((contract.method, contract.schema_version, contract.toolset, contract.timeout_s),
                         ("hervi.phone_tool", 1, "hervi_phone", 300))
        self.assertEqual((contract.min_timeout_s, contract.write_guard_s), (10, 3))
        self.assertEqual(list(contract.tool_names), TOOLS)

    def test_provides_tools_lists_the_contract_tools_in_order(self):
        self.assertEqual(provides_tools(PLUGIN / "plugin.yaml"), list(self.contract.tool_names))

    def test_model_schemas_have_no_annotations_and_keep_everything_else(self):
        for tool in self.contract.tools:
            schema = tool.model_schema()
            self.assertEqual(set(schema), {"name", "description", "parameters"})
            self.assertEqual(schema["name"], tool.name)
            self.assertLessEqual(len(schema["description"]), 300)
            text = json.dumps(schema)
            self.assertNotIn('"x-', text, tool.name)
            parameters = schema["parameters"]
            self.assertEqual(parameters["type"], "object")
            self.assertIs(parameters["additionalProperties"], False)
            self.assertEqual(set(parameters["properties"]), set(tool.arguments["properties"]))
            for name, spec in parameters["properties"].items():
                original = {k: v for k, v in tool.arguments["properties"][name].items() if not k.startswith("x-")}
                self.assertEqual(spec, original, f"{tool.name}.{name}")

    def test_model_schemas_are_copies(self):
        tool = self.contract.tool("hervi_reminders_add")
        schema = tool.model_schema()
        schema["parameters"]["properties"]["title"]["maxLength"] = 1
        self.assertEqual(tool.arguments["properties"]["title"]["maxLength"], 200)

    def test_every_phone_answer_and_plugin_outcome_maps_to_a_model_error(self):
        contract = self.contract
        for reason in contract.failure_reasons:
            self.assertIsNotNone(contract.error_for(f"phone:failed:{reason}"), reason)
        for source in ("phone:declined", "plugin:timeout", "plugin:settled_early", "plugin:not_a_hervi_chat",
                       "plugin:invalid_arguments", "plugin:malformed_answer", "plugin:exception"):
            self.assertIsNotNone(contract.error_for(source), source)
        for error in contract.errors.values():
            self.assertTrue(error.message.isascii() and len(error.message) <= 400, error.code)

    def test_formats_check_real_dates(self):
        contract = self.contract
        self.assertTrue(contract.format_ok("day", "2028-02-29"))
        self.assertFalse(contract.format_ok("day", "2026-02-29"))
        self.assertFalse(contract.format_ok("day", "2026-04-31"))
        self.assertTrue(contract.format_ok("day", "today"))
        self.assertFalse(contract.format_ok("day", "yesterday"))
        self.assertTrue(contract.format_ok("time", "23:59"))
        self.assertFalse(contract.format_ok("time", "24:00"))
        self.assertFalse(contract.format_ok("unknown", "x"))


class BrokenContractTests(PluginTest):
    def write(self, data) -> Path:
        folder = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(folder, ignore_errors=True))
        path = Path(folder) / "phone-tools.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return path

    def assertRefused(self, data, words: str) -> None:
        with self.assertRaises(self.plugin.ContractError) as caught:
            self.plugin.load_contract(self.write(data))
        self.assertIn(words, str(caught.exception))

    def test_a_contract_it_does_not_speak_is_refused(self):
        good = json.loads(BUNDLED.read_text(encoding="utf-8"))
        self.assertRefused("{not json", "can't read")
        self.assertRefused({"contract": "something else"}, "not the hervi.phone-tools contract")
        self.assertRefused({**good, "schema_version": 2}, "version 2")
        self.assertRefused({**good, "method": "other.method"}, "'other.method'")
        self.assertRefused({**good, "tools": []}, "lists no tools")
        self.assertRefused({**good, "tools": good["tools"] + good["tools"][:1]}, "lists a tool twice")

    def test_a_contract_without_a_mapping_for_a_plugin_outcome_is_refused(self):
        good = json.loads(BUNDLED.read_text(encoding="utf-8"))
        errors = dict(good["model_results"]["errors"])
        del errors["no_answer"]
        broken = {**good, "model_results": {**good["model_results"], "errors": errors}}
        self.assertRefused(broken, "plugin:timeout")

    def test_a_missing_file_is_refused(self):
        with self.assertRaises(self.plugin.ContractError):
            self.plugin.load_contract(Path(tempfile.gettempdir()) / "no-such-dir-hervi" / "phone-tools.json")


if __name__ == "__main__":
    unittest.main()
