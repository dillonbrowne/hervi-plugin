"""Black-box tests: Hermes 1.0 gateway, loopback model and relay, simulated mobile viewer.

Run via run.sh. No agent objects, gateway registries or session records are touched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue

PLUGIN = Path(__file__).resolve().parents[2]
HOME = Path(os.environ.get("HERMES_HOME", ".")).resolve()
TREE = Path(os.environ.get("HERVI_IT_HERMES_SRC", ".")).resolve()
CLIENT = {"name": "hervi", "kind": "mobile"}
DEVICE = "0f8e3c3a-7d1b-4c55-9a2e-3b4c5d6e7f80"
TOOL = "hervi_location_get"


def setUpModule():
    if not (HOME / ".hervi-integration-home").is_file():
        raise unittest.SkipTest("run through run.sh with a disposable home")
    os.environ["PYTHONPATH"] = str(TREE)
    sys.path.insert(0, str(PLUGIN / "tests"))
    shutil.copytree(PLUGIN, HOME / "plugins" / "hervi", ignore=shutil.ignore_patterns(".out", "__pycache__"))


def hermes(*args):
    return subprocess.run([sys.executable, "-m", "hermes_cli.main", *args], cwd=TREE, timeout=300,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True)


class Model(BaseHTTPRequestHandler):
    """Ask for exactly one tool call. Save the prompt and the answer Hermes actually gives the model."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body.get("messages", [])
        text = next((str(m["content"]) for m in reversed(messages) if m["role"] == "user"), "")
        answer = next((m["content"] for m in reversed(messages) if m["role"] == "tool"), None)
        message = {"role": "assistant", "content": "Done."}
        if "HERVI_PROBE" in text and answer is None:
            self.server.turns.put(body)
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_one", "type": "function", "function": {"name": TOOL, "arguments": "{}"}}]}
        elif answer is not None:
            self.server.answers.put(answer)
        elif "HERVI_DETACH" in text:
            self.server.started.set()
            self.server.release.wait(20)
        streaming = body.get("stream", False)
        if streaming and "tool_calls" in message:
            message["tool_calls"][0]["index"] = 0
        choice = {"index": 0, "delta" if streaming else "message": message,
                  "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}
        data = json.dumps({"id": "local", "choices": [choice],
                           "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}})
        raw = (f"data: {data}\n\ndata: [DONE]\n\n" if streaming else data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if streaming else "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class GatewayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fake_relay import FakeRelay

        cls.relay = FakeRelay()
        cls.addClassCleanup(cls.relay.close)
        model = cls.model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        model.turns, model.answers = Queue(), Queue()
        model.started, model.release = threading.Event(), threading.Event()
        threading.Thread(target=model.serve_forever, daemon=True).start()
        cls.addClassCleanup(model.server_close)
        cls.addClassCleanup(model.shutdown)
        url = f"http://127.0.0.1:{model.server_port}/v1"
        settings = {"push": True, "push_relay": cls.relay.url, "phone_tools": True, "timeout_s": 10}
        (HOME / "config.yaml").write_text(json.dumps({
            "plugins": {"enabled": ["hervi"], "entries": {"hervi": {"settings": settings}}},
            "model": {"provider": "custom", "default": "local-stub", "base_url": url},
            "gateway": {"multiplex_profiles": False}, "terminal": {"cwd": str(HOME)},
            "tools": {"tool_search": {"enabled": False}}, "platform_toolsets": {"cli": ["hervi_phone"]},
            "auxiliary": {"title_generation": {"enabled": False}},
        }))
        (HOME / "models_dev_cache.json").write_text('{"offline":{"id":"offline","env":[],"models":{}}}')
        env = dict(os.environ, OPENAI_API_KEY="loopback-only", OPENAI_BASE_URL=url, PYTHONUNBUFFERED="1")
        with (HOME / "gateway.log").open("w") as log:
            cls.proc = subprocess.Popen([sys.executable, "-m", "gateway.run"], cwd=TREE, env=env,
                                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        cls.addClassCleanup(cls.proc.wait, timeout=15)
        cls.addClassCleanup(cls.proc.terminate)

    def connect(self):
        from websockets.sync.client import connect

        deadline = time.monotonic() + 60
        while True:
            ticket = hermes("gateway", "attach", "--json")
            if ticket.returncode == 0:
                break
            if self.proc.poll() is not None or time.monotonic() > deadline:
                self.fail(ticket.stderr + (HOME / "gateway.log").read_text()[-1800:])
            time.sleep(.2)
        target = json.loads(ticket.stdout)
        ws = connect(target["url"], subprotocols=target["protocols"], proxy=None, close_timeout=2)
        self.addCleanup(ws.close)
        return ws

    def rpc(self, ws, method, **params):
        ws.send(json.dumps({"jsonrpc": "2.0", "id": method, "method": method, "params": params}))
        while True:
            frame = json.loads(ws.recv(timeout=30))
            if frame.get("id") == method:
                return frame
            self.assertNotEqual(frame.get("method"), "plugin.request", "lost an unexpected request")

    def session(self, client=CLIENT):
        ws = self.connect()
        self.assertIn("result", self.rpc(ws, "client.capabilities", client=client))
        created = self.rpc(ws, "session.create", request_id=self._testMethodName, source="gui",
                           client=client, cwd=str(HOME), toolsets=["hervi_phone"])
        self.assertIn("result", created, created)
        sid = created["result"]["session_id"]
        self.subscription = self.rpc(ws, "session.resume", session_id=sid)["result"]["subscription_id"]
        return ws, sid

    def submit(self, ws, sid, text="HERVI_PROBE"):
        reply = self.rpc(ws, "prompt.submit", session_id=sid, submission_id="t-" + self._testMethodName, text=text)
        self.assertEqual(reply.get("result", {}).get("status"), "queued", reply)

    def request(self):
        ws, sid = self.session()
        self.submit(ws, sid)
        body = self.model.turns.get(timeout=30)
        prompt = json.dumps(body["messages"])
        for section in ("Files in Hervi.", "Your person's iPhone"):
            self.assertEqual(prompt.count(section), 1, section)
        self.assertIn(TOOL, str(body.get("tools")))
        self.assertNotIn("hervi_health_", str(body.get("tools")))
        while True:
            frame = json.loads(ws.recv(timeout=15))
            if frame.get("method") == "plugin.request":
                break
            self.assertNotEqual(frame.get("method"), "hervi.phone_tool")
        params = frame["params"]
        payload = params["payload"]
        self.assertEqual(params, {"session_id": sid, "plugin": "hervi", "name": "phone_tool", "payload": payload})
        self.assertEqual((payload["tool"], payload["arguments"], payload["timeout_s"]), (TOOL, {}, 10))
        return ws, frame["id"], payload

    def test_approved_result_reaches_the_model(self):
        ws, rid, request = self.request()
        contract = json.loads((PLUGIN / "contract/phone-tools.json").read_text())
        example = next(t for t in contract["tools"] if t["name"] == TOOL)["examples"][0]
        value = dict(example["answer"], call_id=request["call_id"])
        ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"ok": True, "value": value}}))
        self.assertIn("Brooklyn", self.model.answers.get(timeout=15))

    def test_decline_is_final(self):
        ws, rid, request = self.request()
        value = {"status": "declined", "schema": 1, "call_id": request["call_id"]}
        ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"ok": True, "value": value}}))
        self.assertIn("declined", self.model.answers.get(timeout=15))

    def test_disconnect_is_not_delivery(self):
        ws, _, _ = self.request()
        ws.close()
        self.assertIn("not_delivered", self.model.answers.get(timeout=15))

    def test_other_clients_cannot_dispatch_or_render_the_sections(self):
        ws, sid = self.session({"name": "other", "kind": "mobile"})
        self.submit(ws, sid)
        messages = json.dumps(self.model.turns.get(timeout=30)["messages"])
        self.assertNotIn("Files in Hervi.", messages)
        self.assertNotIn("Your person's iPhone", messages)
        self.assertIn("not_available", self.model.answers.get(timeout=15))

    def test_timeout_is_not_a_retry(self):
        self.request()
        self.assertIn("no_answer", self.model.answers.get(timeout=20))

    def test_session_scoped_registration_and_detached_reply(self):
        from fake_relay import CHALLENGE, PASS
        from fakes import PUSH_KEY, PUSH_TOKEN

        ws, sid = self.session()

        def push(name, body):
            frame = self.rpc(ws, "plugin.hervi.push." + name, session_id=sid, body=body)
            self.assertEqual(frame.get("result", {}).get("code"), 200, frame)
            return frame["result"]["body"]

        registration = {"device_id": DEVICE, "token": PUSH_TOKEN, "environment": "production",
                        "key": PUSH_KEY, "app_version": "1.2 (420)"}
        method = "plugin.hervi.push.register"
        self.assertEqual(self.rpc(ws, method, body=registration)["result"]["code"], 401)
        self.assertIn("error", self.rpc(ws, method, session_id="not-a-session", body=registration))
        self.assertTrue(push("register", registration)["registered"])
        self.assertTrue(push("status", {"device_id": DEVICE})["registered"])
        self.assertEqual(self.relay.requests, [])
        self.assertEqual(push("challenge", {}), {"status": "ok", "challenge": CHALLENGE})
        attest = {"challenge": CHALLENGE, "key_id": "k" * 43, "attestation": "a" * 200, "token": PUSH_TOKEN}
        self.assertEqual(push("attest", attest), {"status": "ok", "pass": PASS})
        renew = {"challenge": CHALLENGE, "pass": PASS, "assertion": "s" * 100}
        self.assertEqual(push("renew", renew), {"status": "ok", "pass": PASS})
        self.assertEqual([r.path for r in self.relay.requests], ["/v1/attest/challenge", "/v1/attest", "/v1/attest/renew"])
        self.submit(ws, sid, "HERVI_DETACH")
        self.assertTrue(self.model.started.wait(30))
        self.assertIn("result", self.rpc(ws, "session.detach", session_id=sid, subscription_id=self.subscription))
        self.model.release.set()
        received = self.relay.wait_for(4)[3:]
        self.assertEqual([r.body["kind"] for r in received], ["reply"])
        self.assertNotIn(sid, str(received[0].body))
        self.assertFalse(push("unregister", {"device_id": DEVICE})["registered"])


@unittest.skipUnless(os.environ.get("HERVI_IT_CLI") == "1", "HERVI_IT_CLI=1 runs the Hermes CLI checks")
class CliTests(unittest.TestCase):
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

    hermes = staticmethod(hermes)

    def assertNoGateway(self):
        leftovers = [path for pattern in ("*.pid", "*.sock", "gateway_state.json")
                     for path in HOME.rglob(pattern) if "installs" not in path.parts]
        self.assertEqual(leftovers, [])
        locks = Path(os.environ["HERMES_GATEWAY_LOCK_DIR"])
        self.assertEqual(sorted(p.name for p in locks.iterdir()) if locks.is_dir() else [], [], "gateway locks")
        self.assertFalse((Path(os.environ["XDG_STATE_HOME"]) / "hermes").exists(), "Hermes's default lock dir")

    def test_01_install_from_the_monorepo_subfolder_then_enable(self):
        installed = self.hermes("-p", self.PROFILE, "plugins", "install", f"file://{self.snapshot}#plugin",
                                "--no-enable")
        self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
        folder = self.profile / "plugins" / "hervi"
        self.assertTrue((folder / "plugin.yaml").is_file())
        self.assertTrue((folder / "contract" / "phone-tools.json").is_file())
        self.assertTrue((folder / "contract" / "push.json").is_file())
        self.assertFalse((folder / "dashboard" / "plugin_api.py").exists())
        self.assertFalse((folder.parent / "plugin").exists(), "the folder takes the manifest's name")
        enabled = self.hermes("-p", self.PROFILE, "plugins", "enable", "hervi")
        self.assertEqual(enabled.returncode, 0, enabled.stdout + enabled.stderr)
        config = (self.profile / "config.yaml").read_text(encoding="utf-8")
        self.assertIn("hervi_phone", config, "plugins enable adds the toolset to the saved cli list")
        self.assertRegex(config, r"enabled:\s*\n\s*-\s*hervi|enabled: \[hervi\]")
        print(f"config comments kept by plugins enable: {'# layer 1' in config}")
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
        self.assertEqual(facts["hermes"]["plugin_api"], "ok")
        self.assertFalse(facts["phone_tools"])
        self.assertFalse(facts["health"]["on"])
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
        validated = self.hermes("plugins", "validate", str(self.snapshot / "plugin"), "--install-deps", "--json")
        report = json.loads(validated.stdout[validated.stdout.index("{"):])
        print(f"plugins validate took {time.monotonic() - started:.0f} s")
        failed = [check for check in report["checks"] if not check["ok"]]
        self.assertEqual(failed, [])
        self.assertTrue(report["ok"])
        checks = {check["name"]: check["detail"] for check in report["checks"]}
        self.assertEqual(checks["declared tools"], "matches registrations")
        self.assertEqual(checks["declared hooks"], "matches registrations")
        self.assertEqual(checks["no core override"], "no runtime rebinds of Hermes core")
        self.assertEqual(report["warnings"], [])
        self.assertNoGateway()


if __name__ == "__main__":
    unittest.main(verbosity=2)
