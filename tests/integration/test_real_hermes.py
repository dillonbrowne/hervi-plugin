"""The plugin inside a real Hermes: loaded by Hermes's own discovery, then driven through the real server-request
machinery. Run by `run.sh`, which picks a Hermes Python and source tree and gives this a throwaway HERMES_HOME:

    plugin/tests/integration/run.sh --python <Hermes venv python> --hermes-src <Hermes source tree>

In-process (the Hermes tree first on sys.path):
  - discovery loads the plugin as `hermes_plugins.hervi` from $HERMES_HOME/plugins/hervi (the requires_hermes gate,
    the import, register(ctx) with a real PluginContext); the 20 tools land in the profile's registry, the
    server request is declared, the prompt section renders only for Hervi chats, `hervi status` runs;
  - with the real `tui_gateway.server` imported and a Hervi chat in `_sessions`: `client.capabilities` lists
    hervi.phone_tool; each tool call (through `registry.dispatch`, as the agent loop calls it) writes the request
    to the chat's transport and waits in `open_requests`; answers through `request.answer` (ok), a raw result
    frame (declined), an error frame (-32601 → not_delivered), nothing (timeout → request.cancel → no_answer), and
    a reconnecting phone (the frame dropped while away, answered from `open_requests` on a new socket);
  - a chat from another app is refused before anything is sent; a forced rediscovery registers again cleanly.

Push, in-process with a loopback fake relay (`tests/fake_relay.py`) as the profile's `push_relay`:
  - Hermes's dashboard discovers `dashboard/manifest.json` (a hidden tab, `api: plugin_api.py`) and mounts the
    routes with its own code; the routes answer through the dashboard's sensitive-route admission (401 without the
    session token), check bodies, and register, report and forget a phone in the profile's PluginState;
  - a profile's real plugin host child (`PluginHost.asgi_request`, as the dashboard forwards a secondary profile's
    request) serves the same routes with no ctx, admitted only by its parent's decision, storing in that profile;
  - the hooks are registered, and Hermes's own `invoke_hook("on_session_end")` and `human_input_request` deliver
    the right kind, tag and rid to the relay for a Hervi chat with no app attached, as does a phone-tool card
    (an approval); an attached app (a real WSTransport advertising server requests), a sub-agent and another
    app's chat get nothing; `gone` removes the phone; `hervi push test` reaches the relay.

As subprocesses of the Hermes CLI (`--cli`, the default in run.sh): a real `hermes -p <profile> plugins install
file://<snapshot>#plugin` (a sparse checkout of the subfolder), `plugins enable hervi`, `plugins list`,
`hervi status` (with its push facts), `hervi push test` (push off there) and `plugins validate --json`, checking
that none of them leaves a gateway behind.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import contextvars
import importlib.util
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
PLUGIN = Path(os.environ.get("HERVI_IT_PLUGIN") or HERE.parents[1]).resolve()
TREE = Path(os.environ["HERVI_IT_HERMES_SRC"]).resolve() if os.environ.get("HERVI_IT_HERMES_SRC") else None
HOME = Path(os.environ.get("HERMES_HOME", "")).resolve() if os.environ.get("HERMES_HOME") else None
MARKER = ".hervi-integration-home"
RUN_CLI = os.environ.get("HERVI_IT_CLI") == "1"
SID = "c0ffee42"
KEY = "hervi-it-session-key"
TIMEOUT_S = 10
TOOLS = ["hervi_reminders_add", "hervi_reminders_list", "hervi_reminders_complete", "hervi_calendar_list",
         "hervi_calendar_add", "hervi_weather_get", "hervi_location_get"]
HEALTH_TOOLS = ["hervi_health_" + area for area in (
    "activity", "sleep", "heart", "body", "workouts", "mindfulness", "nutrition", "mobility", "cycle", "mood",
    "medications", "symptoms", "alcohol")]
ALL_TOOLS = TOOLS + HEALTH_TOOLS
CONFIG = """\
# Written by plugin/tests/integration (a throwaway home).
plugins:
  enabled: [hervi]
  entries:
    hervi:
      settings:
        timeout_s: {timeout}
        push: true
        push_relay: "{relay}"
platform_toolsets:
  cli: [clarify, hervi_phone]
"""
#: The push contract's vectors: a phone's key and the tag and rid it gives the chat (and the empty chat id).
_PUSH = json.loads((PLUGIN / "contract" / "push.json").read_text(encoding="utf-8"))
PUSH_KEY, PUSH_TOKEN = _PUSH["vectors"][0]["key"], _PUSH["examples"][0]["notify"]["token"]
PUSH_DEVICE = "0f8e3c3a-7d1b-4c55-9a2e-3b4c5d6e7f80"
ROOT = "20261112_083416_19ab39"
ROOT_TAG, RID, TEST_TAG = "Opu5vzecUHN-FdsYTlfoB7", "OCP-6sKkUFdHeoBp", "JKF7ZnopSLx4EAaCW3a2Hx"
OTHER_ROOT, OTHER_TAG = "20261112_083954_88dfaf", "glbyk5GvZUhd79dRq2rW61"
AGENT_SID = "20261112_090000_aaaaaa"
REGISTRATION = {"device_id": PUSH_DEVICE, "token": PUSH_TOKEN, "environment": "production", "key": PUSH_KEY,
                "app_version": "1.2 (420)"}


def _plain(response) -> tuple:
    return response.status_code, response.json()


def note(text: str) -> None:
    """A line run.sh shows in its summary (on a line of its own, after unittest's progress text)."""
    print(f"\n[hervi-it] {text}", file=sys.stderr, flush=True)

state: dict = {}


class Collect(logging.Handler):
    """Every record the plugin's logger writes during the run."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def setUpModule():
    if TREE is None or HOME is None or not (HOME / MARKER).is_file():
        raise unittest.SkipTest("run through plugin/tests/integration/run.sh (a throwaway HERMES_HOME)")
    plugin_log = logging.getLogger("hermes_plugins.hervi")
    plugin_log.setLevel(logging.DEBUG)
    state["log"] = Collect()
    plugin_log.addHandler(state["log"])
    sys.path.insert(0, str(TREE))
    spec = importlib.util.spec_from_file_location("hervi_it_fake_relay", PLUGIN / "tests" / "fake_relay.py")
    fake_relay = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = fake_relay
    spec.loader.exec_module(fake_relay)
    state["relay"] = fake_relay.FakeRelay()
    target = HOME / "plugins" / "hervi"
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(PLUGIN, target, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))
    (HOME / "config.yaml").write_text(CONFIG.format(timeout=TIMEOUT_S, relay=state["relay"].url), encoding="utf-8")
    import tui_gateway

    if not Path(tui_gateway.__file__).resolve().is_relative_to(TREE):
        raise RuntimeError(f"tui_gateway came from {tui_gateway.__file__}, not {TREE}")
    from hermes_cli.plugins import discover_plugins, get_plugin_manager

    discover_plugins()
    state["manager"] = get_plugin_manager()
    note(f"Hermes tree {TREE}, Python {sys.version.split()[0]}, home {HOME}")


def tearDownModule():
    if "relay" in state:
        state["relay"].close()


def manager():
    return state["manager"]


def contract():
    with open(PLUGIN / "contract" / "phone-tools.json", encoding="utf-8") as handle:
        return json.load(handle)


def example(tool: str, name: str) -> dict:
    entry = next(entry for entry in contract()["tools"] if entry["name"] == tool)
    return next(item for item in entry["examples"] if item["name"] == name)


def plugin_module():
    return manager()._plugins["hervi"].module


class Capture:
    """A client transport that keeps every frame written to it (what the phone's socket would receive)."""

    def __init__(self):
        self.frames: list = []
        self.changed = threading.Condition()

    def write(self, obj) -> bool:
        with self.changed:
            self.frames.append(json.loads(json.dumps(obj)))
            self.changed.notify_all()
        return True

    def close(self) -> None:
        pass

    def wait_for(self, match, timeout: float = 10.0):
        deadline = time.monotonic() + timeout
        with self.changed:
            while True:
                for frame in self.frames:
                    if match(frame):
                        return frame
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"no matching frame in {len(self.frames)} frames")
                self.changed.wait(left)

    def requests(self):
        return [frame for frame in self.frames if frame.get("method") == "hervi.phone_tool"]


class T01Discovery(unittest.TestCase):
    def test_01_hermes_loads_the_plugin(self):
        loaded = manager()._plugins.get("hervi")
        self.assertIsNotNone(loaded, "discovery didn't find plugins/hervi")
        self.assertTrue(loaded.enabled, loaded.error)
        self.assertIsNone(loaded.error)
        self.assertEqual(sorted(loaded.tools_registered), sorted(ALL_TOOLS))
        self.assertTrue(loaded.module.__name__.startswith("hermes_plugins.hervi"))
        from hermes_cli.plugins_manifest import requires_hermes_error, running_hermes_version

        self.assertIsNone(requires_hermes_error(loaded.manifest))
        note(f"running Hermes version: {running_hermes_version()}")

    def test_02_the_tools_are_in_the_profile_registry(self):
        from tools.registry import registry

        for name in ALL_TOOLS:
            entry = registry.get_entry(name, scope=manager().scope_key)
            self.assertIsNotNone(entry, name)
            self.assertEqual(entry.toolset, "hervi_phone")
            self.assertEqual(entry.schema["name"], name)
            self.assertNotIn('"x-', json.dumps(entry.schema))
            if name in HEALTH_TOOLS:
                self.assertIs(entry.check_fn, plugin_module().health.tools_available)
            else:
                self.assertIs(entry.check_fn, plugin_module().bridge.in_dashboard_process)
        if "tui_gateway.server" not in sys.modules:
            self.assertFalse(registry.get_entry(TOOLS[0], scope=manager().scope_key).check_fn())
        # The throwaway home leaves `health` unset, so the 13 Health tools are hidden even in the dashboard.
        for name in HEALTH_TOOLS:
            self.assertFalse(registry.get_entry(name, scope=manager().scope_key).check_fn(), name)

    def test_03_the_server_request_is_declared_with_the_contract_s_params(self):
        from tui_gateway.contracts import registry as contracts

        declared = contracts.SERVER_REQUESTS["hervi.phone_tool"]
        params = {"session_id": SID, "schema": 1, "call_id": "a" * 32, "tool": "hervi_location_get",
                  "arguments": {}, "timeout_s": 300, "expires_at": time.time() + 300}
        self.assertEqual(contracts.validate_params(declared, params), (params, None))
        _, problem = contracts.validate_params(declared, {**params, "latitude": 1.0})
        self.assertIn("latitude", problem)
        declared.params.model_validate(params)
        with self.assertRaises(Exception):
            declared.params.model_validate({k: v for k, v in params.items() if k != "call_id"})
        self.assertEqual(sorted(declared.params.model_fields),
                         sorted(contract()["request_params"]["properties"]))
        self.assertTrue(plugin_module().bridge.method_registered())
        self.assertFalse(plugin_module().bridge.ensure_contract())

    def test_04_the_prompt_section_renders_only_for_hervi_chats(self):
        info = {"session_id": "s", "model": "m", "provider": "p", "profile_name": "default", "cwd": ""}
        rendered = manager().render_system_prompt_sections({**info, "platform": "hervi"})
        self.assertEqual([section.id for section in rendered], ["hervi.phone"])
        self.assertEqual(rendered[0].content, plugin_module().prompt.text(plugin_module().load_contract()))
        for platform in ("cli", "tui", "desktop", "telegram"):
            self.assertEqual(manager().render_system_prompt_sections({**info, "platform": platform}), [])

    def test_05_hervi_status(self):
        command = manager()._cli_commands["hervi"]
        parser = argparse.ArgumentParser(prog="hermes hervi")
        command["setup_fn"](parser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = command["handler_fn"](parser.parse_args(["status", "--json"]))
        facts = json.loads(out.getvalue())
        self.assertEqual(code, 0, facts["problems"])
        self.assertEqual(facts["hermes"]["internals"], "ok")
        self.assertEqual(facts["wait"]["seconds"], TIMEOUT_S)
        self.assertEqual(facts["toolset"]["state"], "on")


class T02RoundTrips(unittest.TestCase):
    """The real tui_gateway.server and server_requests, with one Hervi chat whose phone is `self.phone`."""

    @classmethod
    def setUpClass(cls):
        import tui_gateway.server as server
        from tui_gateway import server_requests

        cls.server, cls.server_requests = server, server_requests

    def setUp(self):
        self.phone = Capture()
        self.server._sessions[SID] = {"source": "hervi", "session_key": KEY, "transport": self.phone}
        self.addCleanup(self.server._sessions.pop, SID, None)
        self.addCleanup(self.server_requests.cancel, SID, "shutdown")
        response = self.server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "client.capabilities",
                                         "params": {"server_requests": True}}, self.phone)
        self.capabilities = response["result"]

    def call(self, tool: str, arguments: dict, source: str = "hervi"):
        """Runs one tool call as the agent loop does (a worker thread with the turn's session context)."""
        from gateway.session_context import clear_session_vars, set_session_vars
        from tools.registry import registry

        out: dict = {}

        def run():
            tokens = set_session_vars(ui_session_id=SID, source=source, session_key=KEY)
            started = time.monotonic()
            try:
                out["text"] = registry.dispatch(tool, arguments, scope=manager().scope_key, task_id=KEY,
                                                session_id="durable-id", user_task=None)
            finally:
                out["seconds"] = time.monotonic() - started
                clear_session_vars(tokens)

        thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
        thread.start()
        return thread, out

    def finish(self, thread, out, timeout: float = TIMEOUT_S + 10) -> dict:
        thread.join(timeout)
        self.assertFalse(thread.is_alive(), "the tool call never returned")
        self.assertIsInstance(out["text"], str)
        return json.loads(out["text"])

    def request(self) -> dict:
        return self.phone.wait_for(lambda frame: frame.get("method") == "hervi.phone_tool")

    def answer(self, request: dict, result: dict) -> dict:
        response = self.server.dispatch({"jsonrpc": "2.0", "id": 9, "method": "request.answer",
                                         "params": {"id": request["id"], "result": result}}, self.phone)
        return response["result"]

    @staticmethod
    def phone_answer(example_answer: dict, request: dict) -> dict:
        return {**example_answer, "call_id": request["params"]["call_id"]}

    def test_01_client_capabilities_lists_hervi_phone_tool(self):
        self.assertIn("hervi.phone_tool", self.capabilities["server_requests"])

    def test_02_allow_through_request_answer(self):
        added = example("hervi_reminders_add", "added")
        thread, out = self.call("hervi_reminders_add", added["arguments"])
        request = self.request()
        params = request["params"]
        self.assertEqual(request["jsonrpc"], "2.0")
        self.assertTrue(request["id"].startswith("srq-"))
        self.assertEqual(set(params), {"session_id", "schema", "call_id", "tool", "arguments", "timeout_s",
                                       "expires_at"})
        self.assertEqual((params["session_id"], params["schema"], params["tool"], params["timeout_s"]),
                         (SID, 1, "hervi_reminders_add", TIMEOUT_S))
        self.assertEqual(params["arguments"], added["arguments"])
        self.assertAlmostEqual(params["expires_at"], time.time() + TIMEOUT_S, delta=3)
        listed = self.server_requests.open_requests(SID)
        self.assertEqual([(entry["id"], entry["method"]) for entry in listed], [(request["id"], "hervi.phone_tool")])
        self.assertEqual(listed[0]["params"], params)
        self.assertEqual(self.answer(request, self.phone_answer(added["answer"], request)), {"status": "ok"})
        self.assertEqual(self.finish(thread, out), added["model_result"])
        self.assertEqual(self.server_requests.open_requests(SID), [])
        self.assertEqual(self.answer(request, {"status": "declined"}), {"status": "expired"})

    def test_03_not_now_through_a_result_frame(self):
        declined = example("hervi_reminders_add", "declined")
        thread, out = self.call("hervi_reminders_add", declined["arguments"])
        request = self.request()
        self.server.dispatch({"jsonrpc": "2.0", "id": request["id"],
                              "result": self.phone_answer(declined["answer"], request)}, self.phone)
        self.assertEqual(self.finish(thread, out), declined["model_result"])

    def test_04_every_tool_reaches_the_phone_and_back(self):
        bridge = plugin_module().bridge
        real = bridge.read_config
        # The throwaway home leaves `health` unset (the Health tools are hidden); this test turns it on.
        health_on = {"plugins": {"entries": {"hervi": {"settings": {"health": True}}}}}
        with mock.patch.object(bridge, "read_config", lambda: {**real(), **health_on}):
            for entry in contract()["tools"]:
                for item in entry["examples"]:
                    with self.subTest(tool=entry["name"], example=item["name"]):
                        self.phone.frames.clear()
                        thread, out = self.call(entry["name"], item["arguments"])
                        request = self.request()
                        self.assertEqual(self.answer(request, self.phone_answer(item["answer"], request)),
                                         {"status": "ok"})
                        self.assertEqual(self.finish(thread, out), item["model_result"])

    def test_05_an_error_frame_settles_early_as_not_delivered(self):
        thread, out = self.call("hervi_location_get", {})
        request = self.request()
        self.server.dispatch({"jsonrpc": "2.0", "id": request["id"],
                              "error": {"code": -32601, "message": "unknown method: hervi.phone_tool"}}, self.phone)
        result = self.finish(thread, out)
        self.assertEqual(result["error"], "not_delivered")
        self.assertLess(out["seconds"], TIMEOUT_S - 2)
        self.assertEqual(self.server_requests.open_requests(SID), [])

    def test_06_no_answer_times_out_with_request_cancel(self):
        thread, out = self.call("hervi_weather_get", {"place": "Paris"})
        request = self.request()
        cancel = self.phone.wait_for(lambda frame: frame.get("method") == "event"
                                     and frame["params"].get("type") == "request.cancel", timeout=TIMEOUT_S + 5)
        self.assertEqual(cancel["params"]["payload"], {"id": request["id"], "method": "hervi.phone_tool",
                                                       "reason": "timeout"})
        result = self.finish(thread, out)
        self.assertEqual(result["error"], "no_answer")
        self.assertGreaterEqual(out["seconds"], TIMEOUT_S - 0.5)
        self.assertEqual(self.answer(request, {"status": "declined"}), {"status": "expired"})

    def test_07_a_phone_that_was_away_answers_from_open_requests(self):
        self.server._sessions[SID]["transport"] = self.server._detached_ws_transport  # the socket closed
        thread, out = self.call("hervi_location_get", {})
        deadline = time.monotonic() + 5
        while not self.server_requests.open_requests(SID) and time.monotonic() < deadline:
            time.sleep(0.05)
        listed = self.server_requests.open_requests(SID)
        self.assertEqual(len(listed), 1, "the request waits for the phone")
        self.assertEqual(self.phone.requests(), [], "nothing reached the old socket")
        returning = Capture()  # the phone's new socket after it comes back
        self.server._sessions[SID]["transport"] = returning
        found = example("hervi_location_get", "found")
        response = self.server.dispatch({"jsonrpc": "2.0", "id": 3, "method": "request.answer",
                                         "params": {"id": listed[0]["id"],
                                                    "result": {**found["answer"],
                                                               "call_id": listed[0]["params"]["call_id"]}}},
                                        returning)
        self.assertEqual(response["result"], {"status": "ok"})
        self.assertEqual(self.finish(thread, out), found["model_result"])

    def test_08_a_chat_from_another_app_is_refused_before_anything_is_sent(self):
        self.server._sessions[SID]["source"] = "desktop"
        thread, out = self.call("hervi_location_get", {}, source="desktop")
        self.assertEqual(self.finish(thread, out)["error"], "not_available")
        self.assertEqual(self.phone.requests(), [])
        self.assertEqual(self.server_requests.open_requests(SID), [])

    def test_09_bad_arguments_never_reach_the_phone(self):
        thread, out = self.call("hervi_calendar_add", {"title": "Dentist", "day": "2026-02-30"})
        result = self.finish(thread, out)
        self.assertEqual(result["error"], "invalid_arguments")
        self.assertEqual(self.phone.requests(), [])


class T03Rediscovery(unittest.TestCase):
    def test_a_forced_rediscovery_registers_again_and_declares_once(self):
        from tools.registry import registry
        from tui_gateway.contracts import registry as contracts

        before = contracts.SERVER_REQUESTS["hervi.phone_tool"]
        manager().discover_and_load(force=True)
        loaded = manager()._plugins.get("hervi")
        self.assertTrue(loaded.enabled, loaded.error)
        self.assertEqual(sorted(loaded.tools_registered), sorted(ALL_TOOLS))
        self.assertIs(contracts.SERVER_REQUESTS["hervi.phone_tool"], before)
        self.assertIsNotNone(registry.get_entry(TOOLS[0], scope=manager().scope_key))
        self.assertEqual([s.id for s in manager().render_system_prompt_sections({"platform": "hervi"})],
                         ["hervi.phone"])


class T03Logs(unittest.TestCase):
    def test_the_plugin_log_names_calls_and_never_values(self):
        lines = state["log"].lines
        calls = [line for line in lines if line.startswith("Hervi phone tool ")]
        self.assertGreaterEqual(len(calls), 10)
        self.assertTrue(any(": ok after " in line for line in calls))
        self.assertTrue(any("no answer by the deadline" in line for line in calls))
        self.assertTrue(any("settled early with nothing" in line for line in calls))
        self.assertTrue(any("not available: the chat isn't from the Hervi app" in line for line in calls))
        text = "\n".join(lines)
        values = set()
        for entry in contract()["tools"]:
            for item in entry["examples"]:
                values |= {value for value in item["arguments"].values() if isinstance(value, str) and len(value) > 4}
                values |= {item["answer"]["call_id"]}
        values |= {"Paris", "Cupertino", "Brooklyn", "America/New_York", SID}
        leaked = sorted(value for value in values if value in text)
        self.assertEqual(leaked, [])


def registry():
    """The launch profile's push registry, through the plugin Hermes loaded."""
    module = plugin_module()
    return module.push.Registry(module.bridge.plugin_state(), module.push.bundled())


def flush_pushes(timeout: float = 15.0) -> None:
    worker = plugin_module().relay.WORKER
    if worker is not None:
        assert worker.flush(timeout), "the push worker never drained"


class Agent:
    """The parts of the chat's AIAgent the plugin reads (no model needed)."""

    def __init__(self, session_id: str = AGENT_SID, root: str = ROOT):
        self.session_id, self.root = session_id, root

    def _conversation_root_id(self):
        return self.root


class T05PushRoutes(unittest.TestCase):
    """The routes as the dashboard mounts them (in-process) and as a profile's plugin host child serves them."""

    @classmethod
    def setUpClass(cls):
        from hermes_cli.web_server_dashboard import _discover_dashboard_plugins

        cls.entry = next((p for p in _discover_dashboard_plugins() if p.get("name") == "hervi"), None)

    def test_01_the_dashboard_discovers_a_hidden_tab_with_routes(self):
        self.assertIsNotNone(self.entry, "no dashboard/manifest.json found for hervi")
        self.assertEqual((self.entry["has_api"], self.entry["_api_file"], self.entry["source"]),
                         (True, "plugin_api.py", "user"))
        self.assertTrue(self.entry["tab"].get("hidden"))
        self.assertEqual(Path(self.entry["_dir"]), HOME / "plugins" / "hervi" / "dashboard")

    def client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from hermes_cli.web_server_dashboard import _mount_one_plugin_api

        app = FastAPI()
        self.assertTrue(_mount_one_plugin_api(app, self.entry, {"hervi"}, set()))
        return TestClient(app)

    def assert_pass_routes(self, post):
        """The three routes that forward to the relay, answered through the fake relay's canned challenge and pass."""
        relay, canned = state["relay"], sys.modules["hervi_it_fake_relay"]
        before = len(relay.requests)
        attest = {"challenge": canned.CHALLENGE, "key_id": "k" * 43, "attestation": "a" * 200, "token": PUSH_TOKEN}
        renew = {"challenge": canned.CHALLENGE, "pass": canned.PASS, "assertion": "s" * 100}
        self.assertEqual(post("challenge", {}), (200, {"status": "ok", "challenge": canned.CHALLENGE}))
        self.assertEqual(post("attest", attest), (200, {"status": "ok", "pass": canned.PASS}))
        self.assertEqual(post("renew", renew), (200, {"status": "ok", "pass": canned.PASS}))
        relay.wait_for(before + 3, timeout=15)
        forwarded = [(r.method, r.path, r.body) for r in relay.requests[before:]]
        self.assertEqual(forwarded, [("POST", "/v1/attest/challenge", {}), ("POST", "/v1/attest", attest),
                                     ("POST", "/v1/attest/renew", renew)])
        self.assertEqual(post("attest", {**attest, "key_id": "short"}), (400, {"detail": "invalid"}))
        self.assertEqual(post("attest", {**attest, "pad": "x" * 16384})[0], 400, "over 16 KiB is refused")

    def test_02_in_process_behind_the_dashboard_s_own_guard(self):
        from hermes_cli import web_server

        client = self.client()
        token = {web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN}
        base = "/api/plugins/hervi/push"
        refused = client.post(f"{base}/status", json={"device_id": PUSH_DEVICE})
        self.assertEqual((refused.status_code, refused.json()), (401, {"detail": "Unauthorized"}))
        status = client.post(f"{base}/status", json={"device_id": PUSH_DEVICE}, headers=token)
        self.assertEqual((status.status_code, status.json()),
                         (200, {"schema_version": 1, "push": "on", "registered": False, "pass": "missing"}))
        registered = client.post(f"{base}/register", json=REGISTRATION, headers=token)
        self.assertEqual(registered.json(),
                         {"schema_version": 1, "push": "on", "registered": True, "pass": "missing"})
        self.assertEqual(list(registry().devices()), [PUSH_DEVICE])
        from hermes_cli.plugins_state import PluginState

        stored = json.loads(PluginState("hervi").path.read_text(encoding="utf-8"))
        self.assertEqual(stored["push_devices"][PUSH_DEVICE]["token"], PUSH_TOKEN)
        invalid = client.post(f"{base}/register", json={**REGISTRATION, "name": "Anna"}, headers=token)
        self.assertEqual((invalid.status_code, invalid.json()), (400, {"detail": "invalid"}))
        big = client.post(f"{base}/status", content=b"{" + b" " * 4096 + b"}",
                          headers={**token, "content-type": "application/json"})
        self.assertEqual((big.status_code, big.json()), (400, {"detail": "invalid"}))
        self.assert_pass_routes(lambda route, value: _plain(client.post(f"{base}/{route}", json=value, headers=token)))
        gone = client.post(f"{base}/unregister", json={"device_id": PUSH_DEVICE}, headers=token)
        self.assertEqual(gone.json(), {"schema_version": 1, "push": "on", "registered": False, "pass": "missing"})
        self.assertEqual(client.get(f"{base}/status", headers=token).status_code, 405, "POST only")
        package = [name for name in sys.modules if name.startswith("_hervi_push_routes_")]
        self.assertTrue(package, "the routes load the plugin folder as a private package")
        note(f"routes in process: private package {package[0].split('.')[0]}")

    def test_03_in_a_profile_s_plugin_host_child(self):
        from hermes_cli.plugin_host import PluginHost
        from hermes_cli.plugins_state import PluginState

        profile = HOME / "profiles" / "push-it"
        shutil.rmtree(profile, ignore_errors=True)
        (profile / "plugins").mkdir(parents=True)
        profile.chmod(0o700)
        shutil.copytree(PLUGIN, profile / "plugins" / "hervi",
                        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc"))
        (profile / "config.yaml").write_text(
            "plugins:\n  enabled: [hervi]\n  entries:\n    hervi:\n      settings:\n        push: true\n"
            f"        push_relay: \"{state['relay'].url}\"\n", encoding="utf-8")
        relative = PluginState("hervi").path.relative_to(HOME)
        host = PluginHost(SimpleNamespace(home_path=profile, _plugins={}))
        dashboard = str(profile / "plugins" / "hervi" / "dashboard")
        headers = [("content-type", "application/json")]

        def post(route, value, authenticated=True):
            answer = host.asgi_request("hervi", dashboard, "plugin_api.py", "POST", f"/push/{route}", "", headers,
                                       json.dumps(value).encode("utf-8"), timeout=60, authenticated=authenticated)
            return answer["status"], json.loads(answer["body"])

        try:
            started = time.monotonic()
            self.assertEqual(post("register", REGISTRATION, authenticated=False),
                             (401, {"detail": "Unauthorized"}))
            note(f"plugin host child: first request {time.monotonic() - started:.1f} s")
            self.assertEqual(post("register", REGISTRATION),
                             (200, {"schema_version": 1, "push": "on", "registered": True, "pass": "missing"}))
            self.assertEqual(post("status", {"device_id": PUSH_DEVICE})[1]["registered"], True)
            self.assertEqual(post("status", {"device_id": "nope"}), (400, {"detail": "invalid"}))
            stored = json.loads((profile / relative).read_text(encoding="utf-8"))
            self.assertEqual(list(stored["push_devices"]), [PUSH_DEVICE], "stored in the profile's own home")
            self.assertEqual(registry().devices(), {}, "nothing in the launch profile")
            self.assert_pass_routes(post)
            self.assertEqual(post("unregister", {"device_id": PUSH_DEVICE})[1]["registered"], False)
        finally:
            host.shutdown()


class T06PushHooks(unittest.TestCase):
    """Hermes's own hook dispatch, with the real dashboard server and a loopback relay."""

    @classmethod
    def setUpClass(cls):
        import tui_gateway.server as server
        from tui_gateway import server_requests

        cls.server, cls.server_requests = server, server_requests
        cls.relay = state["relay"]

    def setUp(self):
        self.agent = Agent()
        self.server._sessions[SID] = {"source": "hervi", "session_key": KEY, "agent": self.agent,
                                      "transport": self.server._detached_ws_transport}
        self.addCleanup(self.server._sessions.pop, SID, None)
        self.addCleanup(self.server_requests.cancel, SID, "shutdown")
        registry().register(PUSH_DEVICE, PUSH_TOKEN, "production", PUSH_KEY, "1.2 (420)")
        plugin_module().hooks._debouncer = None
        self.before = len(self.relay.requests)

    def in_turn(self, function, session_id: str = AGENT_SID, source: str = "hervi"):
        """Runs `function` as a dashboard turn's thread does (the chat's session context bound)."""
        from gateway.session_context import clear_session_vars, set_session_vars

        out: dict = {}

        def run():
            tokens = set_session_vars(ui_session_id=SID, source=source, session_key=KEY, session_id=session_id)
            try:
                out["result"] = function()
            finally:
                clear_session_vars(tokens)

        thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
        thread.start()
        thread.join(30)
        self.assertFalse(thread.is_alive())
        return out.get("result")

    def end_turn(self, session_id: str = AGENT_SID, **changes):
        from hermes_cli.lifecycle import invoke_hook

        kwargs = {"session_id": session_id, "task_id": KEY, "turn_id": "turn-1", "completed": True,
                  "failed": False, "interrupted": False, "turn_exit_reason": "text_response", "model": "m",
                  "platform": "hervi", **changes}
        self.in_turn(lambda: invoke_hook("on_session_end", **kwargs), session_id=session_id)

    def new(self, count: int = 1) -> list:
        self.relay.wait_for(self.before + count, timeout=15)
        flush_pushes()
        return [request.body for request in self.relay.requests[self.before:]]

    def nothing_new(self):
        time.sleep(0.3)
        flush_pushes()
        self.assertEqual(self.relay.requests[self.before:], [])

    def test_01_the_hooks_are_registered(self):
        name = plugin_module().__name__
        for hook in ("on_session_end", "on_human_input_request"):
            callbacks = manager()._hooks.get(hook) or []
            self.assertTrue(any(getattr(cb, "__module__", "") == f"{name}.hooks" for cb in callbacks), hook)

    def test_02_a_reply_with_no_app_attached(self):
        self.assertEqual(plugin_module().bridge.answering_clients(SID), 0)
        self.end_turn()
        body = self.new()[0]
        self.assertEqual(body, {"token": PUSH_TOKEN, "environment": "production", "kind": "reply",
                                "tag": ROOT_TAG, "rid": RID, "ttl_s": 86400})
        request = self.relay.requests[self.before]
        self.assertEqual((request.method, request.path), ("POST", "/v1/notify"))
        self.assertEqual(registry().devices()[PUSH_DEVICE]["last_outcome"], "sent")

    def test_03_an_attached_app_gets_nothing(self):
        from tui_gateway.ws import WSTransport

        loop = asyncio.new_event_loop()
        phone = WSTransport(object(), loop, peer="hervi-it")
        self.server_requests.advertise(phone, True)
        self.addCleanup(self.server_requests.advertise, phone, False)
        self.addCleanup(loop.close)
        self.server._sessions[SID]["transport"] = phone
        self.assertEqual(plugin_module().bridge.answering_clients(SID), 1)
        self.end_turn()
        self.nothing_new()

    def test_04_a_quick_question_and_never_sudo(self):
        from tools.human_input_hooks import human_input_request

        def ask(kind):
            with human_input_request(kind, prompt="Which one?") as human:
                human.outcome = "answered"

        self.in_turn(lambda: ask("sudo"))
        self.in_turn(lambda: ask("clarify"))
        body = self.new()[0]
        self.assertEqual((body["kind"], body["tag"], body["rid"], body["ttl_s"]), ("question", ROOT_TAG, RID, 3600))
        self.assertEqual(len(self.relay.requests), self.before + 1, "a password prompt never notifies")

    def test_05_an_approval_waits(self):
        from tools.human_input_hooks import human_input_request

        def ask():
            with human_input_request("approval", prompt="rm -rf build") as human:
                human.outcome = "once"

        self.in_turn(ask)
        body = self.new()[0]
        self.assertEqual((body["kind"], body["ttl_s"]), ("approval", 300))

    def test_06_a_phone_tool_card_with_no_app_attached(self):
        from tools.registry import registry as tools

        self.agent.root = OTHER_ROOT
        out: dict = {}

        def call():
            out["text"] = tools.dispatch("hervi_location_get", {}, scope=manager().scope_key, task_id=KEY,
                                         session_id="durable-id", user_task=None)

        thread = threading.Thread(target=lambda: self.in_turn(call), daemon=True)
        thread.start()
        body = self.new()[0]
        self.assertEqual((body["kind"], body["tag"], body["ttl_s"]), ("approval", OTHER_TAG, TIMEOUT_S))
        deadline = time.monotonic() + 5
        while not self.server_requests.open_requests(SID) and time.monotonic() < deadline:
            time.sleep(0.05)
        listed = self.server_requests.open_requests(SID)
        self.assertEqual(len(listed), 1, "the card still waits for the phone")
        found = example("hervi_location_get", "found")
        returning = Capture()
        self.server.dispatch({"jsonrpc": "2.0", "id": 3, "method": "request.answer",
                              "params": {"id": listed[0]["id"], "result": {
                                  **found["answer"], "call_id": listed[0]["params"]["call_id"]}}}, returning)
        thread.join(TIMEOUT_S + 10)
        self.assertEqual(json.loads(out["text"]), found["model_result"])

    def test_07_a_sub_agent_or_another_app_s_chat_gets_nothing(self):
        self.end_turn(session_id="20261112_091500_child1")
        self.server._sessions[SID]["source"] = "desktop"
        self.end_turn()
        self.server._sessions[SID]["source"] = "hervi"
        self.end_turn(interrupted=True)
        self.nothing_new()

    def test_08_gone_removes_the_phone(self):
        self.agent.root = OTHER_ROOT
        self.relay.answer(410, {"status": "gone"})
        self.end_turn()
        self.assertEqual(self.new()[0]["tag"], OTHER_TAG)
        self.assertEqual(registry().devices(), {})

    def test_09_hervi_push_test(self):
        command = manager()._cli_commands["hervi"]
        parser = argparse.ArgumentParser(prog="hermes hervi")
        command["setup_fn"](parser)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = command["handler_fn"](parser.parse_args(["push", "test"]))
        self.assertEqual(code, 0, out.getvalue())
        self.assertTrue(out.getvalue().startswith("1 phone: sent (relay 127.0.0.1:"), out.getvalue())
        body = self.relay.requests[-1].body
        self.assertEqual((body["kind"], body["tag"], body["ttl_s"]), ("test", TEST_TAG, 600))

    def test_10_the_log_holds_no_token_key_tag_or_id(self):
        text = "\n".join(state["log"].lines)
        self.assertIn("Hervi push reply: sent after", text)
        self.assertIn("Hervi push route register: 200 after", text)
        secrets = {PUSH_TOKEN, PUSH_KEY, PUSH_DEVICE, ROOT, OTHER_ROOT, ROOT_TAG, OTHER_TAG, RID, TEST_TAG, SID,
                   AGENT_SID, self.relay.url, "Which one?", "rm -rf build"}
        self.assertEqual(sorted(secret for secret in secrets if secret in text), [])


@unittest.skipUnless(RUN_CLI, "HERVI_IT_CLI=1 runs the Hermes CLI checks")
class T04HermesCli(unittest.TestCase):
    """The Hermes CLI in subprocesses, on a profile of the throwaway home, as an admin would run it."""

    PROFILE = "family-it"

    @classmethod
    def setUpClass(cls):
        cls.snapshot = HOME.parent / "snapshot"
        shutil.rmtree(cls.snapshot, ignore_errors=True)
        # .out: run.sh's default --out lives in plugin/, and this run's own folder is in it.
        shutil.copytree(PLUGIN, cls.snapshot / "plugin", ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".out"))
        git = ["git", "-C", str(cls.snapshot), "-c", "user.name=hervi-it", "-c", "user.email=it@example.invalid"]
        for step in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "snapshot"]):
            subprocess.run(git + step, check=True, capture_output=True)
        profile = HOME / "profiles" / cls.PROFILE
        profile.mkdir(parents=True, exist_ok=True)
        profile.chmod(0o700)
        (profile / "config.yaml").write_text(
            "# family profile (integration test)\n"
            "agent:\n  disabled_toolsets: [terminal, web, skills]\n"
            "platform_toolsets:\n  cli: [clarify, memory]   # layer 1\n", encoding="utf-8")
        cls.profile = profile

    def hermes(self, *argv: str, timeout: float = 600) -> subprocess.CompletedProcess:
        env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        env["PYTHONPATH"] = str(TREE)
        return subprocess.run([sys.executable, "-m", "hermes_cli.main", *argv], env=env, cwd=str(HOME.parent),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)

    def assertNoGateway(self):
        leftovers = [path for pattern in ("*.pid", "*.sock", "gateway_state.json")
                     for path in HOME.rglob(pattern) if "installs" not in path.parts]
        self.assertEqual(leftovers, [])
        locks = Path(os.environ["HERMES_GATEWAY_LOCK_DIR"])
        self.assertEqual(sorted(p.name for p in locks.iterdir()) if locks.is_dir() else [], [], "gateway locks")
        self.assertFalse((Path(os.environ["XDG_STATE_HOME"]) / "hermes").exists(), "Hermes's default lock dir")
        listing = subprocess.run(["ps", "-axE", "-o", "pid=,command="], capture_output=True, text=True).stdout
        mine = str(os.getpid())
        stray = [line for line in listing.splitlines()
                 if str(HOME) in line and not line.strip().startswith(mine + " ") and "ps -axE" not in line]
        self.assertEqual(stray, [], "a process still runs with this home")

    def test_01_install_from_the_monorepo_subfolder_then_enable(self):
        installed = self.hermes("-p", self.PROFILE, "plugins", "install", f"file://{self.snapshot}#plugin",
                                "--no-enable")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        folder = self.profile / "plugins" / "hervi"
        self.assertTrue((folder / "plugin.yaml").is_file())
        self.assertTrue((folder / "contract" / "phone-tools.json").is_file())
        self.assertTrue((folder / "contract" / "push.json").is_file())
        self.assertTrue((folder / "dashboard" / "manifest.json").is_file())
        self.assertTrue((folder / "dashboard" / "plugin_api.py").is_file())
        self.assertFalse((folder.parent / "plugin").exists(), "the folder takes the manifest's name")
        enabled = self.hermes("-p", self.PROFILE, "plugins", "enable", "hervi")
        self.assertEqual(enabled.returncode, 0, enabled.stdout + enabled.stderr)
        config = (self.profile / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("hervi_phone", config, "plugins enable adds the toolset to the saved cli list")
        self.assertRegex(config, r"enabled:\s*\n\s*-\s*hervi|enabled: \[hervi\]")
        note(f"config comments kept by plugins enable: {'# layer 1' in config}")
        self.assertNoGateway()

    def test_02_list_and_status(self):
        listed = self.hermes("-p", self.PROFILE, "plugins", "list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("hervi", listed.stdout)
        status = self.hermes("-p", self.PROFILE, "hervi", "status", "--json")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        facts = json.loads(status.stdout[status.stdout.index("{"):])
        self.assertTrue(facts["ready"], facts["problems"])
        self.assertEqual(facts["toolset"]["state"], "on")
        self.assertEqual(facts["hermes"]["internals"], "ok")
        push = facts["push"]
        self.assertEqual((push["setting"], push["phones"], push["relay"]["host"], push["relay"]["default"]),
                         ("off", 0, "relay.hervi.app", True))
        tested = self.hermes("-p", self.PROFILE, "hervi", "push", "test")
        self.assertEqual(tested.returncode, 1, tested.stdout + tested.stderr)
        self.assertIn("Push is off for this profile", tested.stdout)
        self.assertNoGateway()

    def test_03_plugins_validate(self):
        started = time.monotonic()
        # The snapshot is what gets installed: plugin/ without .out, where run.sh's default --out puts this run's
        # home (with its dependency environment's binaries, which the security scan rightly refuses).
        validated = self.hermes("plugins", "validate", str(self.snapshot / "plugin"), "--json")
        report = json.loads(validated.stdout[validated.stdout.index("{"):])
        note(f"plugins validate took {time.monotonic() - started:.0f} s")
        failed = [check for check in report["checks"] if not check["ok"]]
        self.assertEqual(failed, [])
        self.assertTrue(report["ok"])
        checks = {check["name"]: check["detail"] for check in report["checks"]}
        self.assertEqual(checks["declared tools"], "matches registrations")
        self.assertEqual(checks["declared hooks"], "matches registrations")
        self.assertEqual(checks["no core override"], "no runtime rebinds of Hermes core")
        for warning in report["warnings"]:
            note(f"validate warning: {warning}")
            # 0.23's validator also names private attributes (agent._conversation_root_id): bridge.py's too.
            self.assertTrue(warning.startswith(("private core imports", "private core attribute access")), warning)
            for site in warning.split(":", 1)[1].split(";"):
                if ".py:" in site:
                    self.assertIn("bridge.py:", site, "only bridge.py touches Hermes internals")
        self.assertNoGateway()


if __name__ == "__main__":
    unittest.main(verbosity=2)
