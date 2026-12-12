"""`hermes hervi status` (cli.py): the facts, the plain-text report, the exit status, no secrets."""

from __future__ import annotations

import argparse
import io
import json
import unittest
from contextlib import redirect_stdout

try:
    from . import fakes
    from .support import PluginTest
except ImportError:
    import fakes  # type: ignore[no-redef]
    from support import PluginTest  # type: ignore[no-redef]

FAMILY = {
    "plugins": {"enabled": ["hervi"]},
    "agent": {"disabled_toolsets": ["terminal", "web", "skills"]},
    "platform_toolsets": {"cli": ["clarify", "memory", "session_search", "todo", "hervi_phone"]},
    "model": {"default": "z-ai/glm-5.3-flash", "provider": "openrouter", "api_key": "sk-or-v1-SECRET-VALUE"},
}


class CliTest(PluginTest):
    def status(self, *argv: str):
        """Runs `hermes hervi <argv>` through the registered command: `(exit status, output)`."""
        ctx = self.register()
        command = ctx.commands["hervi"]
        parser = argparse.ArgumentParser(prog="hermes hervi")
        command["setup_fn"](parser)
        args = parser.parse_args(list(argv))
        out = io.StringIO()
        with redirect_stdout(out):
            code = command["handler_fn"](args)
        return code, out.getvalue()


class StatusTests(CliTest):
    def test_a_ready_family_profile(self):
        self.hermes.config = FAMILY
        code, text = self.status("status")
        self.assertEqual(code, 0)
        lines = text.splitlines()
        self.assertEqual(lines[0], "Hervi plugin 0.4.2 (phone tools contract 1, 20 tools; push contract 1)")
        self.assertIn("  Hermes          0.22.5 (this plugin supports >=0.22.5,<0.24)", lines)
        self.assertIn("  Internals       ok", lines)
        self.assertIn("  Server request  hervi.phone_tool is declared in this process", lines)
        self.assertIn("  Plugin          enabled (plugins.enabled lists hervi)", lines)
        self.assertIn("  Toolset         on (platform_toolsets.cli lists hervi_phone)", lines)
        self.assertIn("  Isolation       none (in-process plugins and turns)", lines)
        self.assertIn("  Wait            300 s for an answer on the phone (Hermes's tool-call limit: 420 s)", lines)
        self.assertEqual(lines[-1], "Ready: restart the dashboard (hermes serve), then start a new chat in the "
                                    "Hervi app.")
        self.assertNotIn("Problems:", text)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("glm", text)

    def test_status_shows_the_apple_health_row(self):
        self.hermes.config = FAMILY
        _code, text = self.status("status")
        self.assertIn("  Apple Health    off (plugins.entries.hervi.settings.health isn't set (off by default))",
                      text.splitlines())
        self.hermes.config = {**FAMILY, "plugins": {"enabled": ["hervi"], "entries": {"hervi": {"settings": {
            "health": True}}}}}
        _code, text = self.status("status")
        self.assertIn("  Apple Health    on (plugins.entries.hervi.settings.health is on)", text.splitlines())
        _code, text = self.status("status", "--json")
        self.assertEqual(json.loads(text)["health"],
                         {"on": True, "why": "plugins.entries.hervi.settings.health is on"})

    def test_no_subcommand_means_status(self):
        self.hermes.config = FAMILY
        self.assertEqual(self.status()[0], 0)

    def test_problems_make_it_not_ready(self):
        self.hermes.config = {"plugins": {"enabled": ["hervi"], "isolation": "host"},
                              "agent": {"disabled_toolsets": ["hervi_phone"]},
                              "timeouts": {"tools": {"sequential_call": 25}},
                              "plugins_secret": "sk-SECRET"}
        code, text = self.status("status")
        self.assertEqual(code, 1)
        self.assertIn("Problems:", text)
        self.assertIn("  - The hervi_phone toolset is off (agent.disabled_toolsets lists hervi_phone)", text)
        self.assertIn("  - plugins.isolation is host", text)
        self.assertIn("too short", text)
        self.assertIn("  Wait            10 s for an answer on the phone (Hermes's tool-call limit: 25 s)", text)
        self.assertTrue(text.rstrip().endswith("Not ready: fix the problems above, then restart the dashboard "
                                               "(hermes serve)."))
        self.assertNotIn("SECRET", text)

    def test_the_toolset_on_only_by_default_is_a_note(self):
        self.hermes.config = {"plugins": {"enabled": ["hervi"]}, "platform_toolsets": {"cli": ["clarify"]}}
        code, text = self.status("status")
        self.assertEqual(code, 0)
        self.assertIn("Notes:", text)
        self.assertIn("add hervi_phone to platform_toolsets.cli so a later save keeps it", text)

    def test_json(self):
        self.hermes.config = FAMILY
        code, text = self.status("status", "--json")
        facts = json.loads(text)
        self.assertEqual(code, 0)
        self.assertTrue(facts["ready"])
        self.assertEqual(facts["contract"]["tools"], list(self.contract.tool_names))
        self.assertEqual(facts["wait"], {"seconds": 300, "configured": 300, "tool_call_limit": 420.0})
        self.assertEqual(facts["toolset"]["state"], "on")
        self.assertNotIn("SECRET", text)

    def test_a_hermes_without_the_internals(self):
        self.hermes.modules["tui_gateway.server_requests"].__dict__.pop("send")
        code, text = self.status("status")
        self.assertEqual(code, 1)
        self.assertIn("  Internals       missing tui_gateway.server_requests.send", text)
        self.assertIn("This Hermes (0.22.5) lacks tui_gateway.server_requests.send", text)

    def test_the_manifest_fields(self):
        cli = self.plugin.cli
        self.assertEqual(cli.manifest_field("name"), "hervi")
        self.assertEqual(cli.manifest_field("version"), "0.4.2")
        self.assertEqual(cli.manifest_field("requires_hermes"), ">=0.22.5,<0.24")
        self.assertEqual(cli.manifest_field("nothing"), "")


KEY, KEY_2, TOKEN, TOKEN_2 = fakes.PUSH_KEY, fakes.PUSH_KEY_2, fakes.PUSH_TOKEN, fakes.PUSH_TOKEN_2
DEVICE = "0f8e3c3a-7d1b-4c55-9a2e-3b4c5d6e7f80"
DEVICE_2 = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


class PushCliTest(CliTest):
    def setUp(self) -> None:
        super().setUp()
        self.hermes.config = json.loads(json.dumps(FAMILY))
        self.push = self.plugin.push

    def registry(self):
        return self.push.Registry(self.plugin.bridge.plugin_state(), self.push.bundled())

    def add_phones(self):
        self.registry().register(DEVICE, TOKEN, "production", KEY, "1.2 (420)")
        self.registry().register(DEVICE_2, TOKEN_2, "sandbox", KEY_2, "1.2 (420)")


class PushStatusTests(PushCliTest):
    def test_push_off_by_default(self):
        code, text = self.status("status")
        self.assertEqual(code, 0)
        lines = text.splitlines()
        self.assertIn("  Push            off (plugins.entries.hervi.settings.push isn't set (off by default))", lines)
        self.assertIn("  Relay           relay.hervi.app (the default)", lines)
        self.assertIn("  Phones          0 registered for notifications (at most 5)", lines)
        self.assertIn("  Last push       none yet", lines)
        self.assertNotIn("Push is on", text)
        self.assertNotIn("relay", text.split("Notes:")[-1])

    def test_push_on_with_phones_and_a_last_outcome(self):
        self.hermes.push_on("https://relay.example.org:8443/base")
        self.add_phones()
        self.registry().record(DEVICE, TOKEN, "sent")
        code, text = self.status("status")
        self.assertEqual(code, 0)
        lines = text.splitlines()
        self.assertIn("  Push            on (plugins.entries.hervi.settings.push is on)", lines)
        self.assertIn("  Relay           relay.example.org:8443", lines)
        self.assertIn("  Phones          2 registered for notifications (at most 5)", lines)
        self.assertTrue(any(line.startswith("  Last push       sent, ") for line in lines), lines)
        for secret in (TOKEN, TOKEN_2, KEY, KEY_2, DEVICE, DEVICE_2, "/base", "https://"):
            self.assertNotIn(secret, text)

    def test_warnings(self):
        self.hermes.push_on("http://relay.example.org")
        code, text = self.status("status")
        self.assertEqual(code, 0, "push never makes phone tools not ready")
        self.assertIn("  Relay           relay.example.org (not usable)", text)
        self.assertIn("  - plugins.entries.hervi.settings.push_relay must be https (http only to this computer, "
                      "for tests): no notifications go out", text)
        self.assertIn("  - Push is on, but no phone has registered yet", text)
        self.hermes.push_on("https://relay.example.org")
        self.add_phones()
        self.registry().record(DEVICE, TOKEN, "unreachable")
        code, text = self.status("status")
        self.assertIn("The last notification wasn't sent (unreachable)", text)

    def test_json(self):
        self.hermes.push_on()
        self.add_phones()
        facts = json.loads(self.status("status", "--json")[1])
        push = facts["push"]
        self.assertEqual((push["setting"], push["phones"], push["max_phones"], push["last"]), ("on", 2, 5, None))
        self.assertEqual(push["relay"], {"host": "relay.hervi.app", "default": True, "problem": ""})
        self.assertNotIn(TOKEN, json.dumps(facts))

    def pass_for(self, token, exp=None):
        import time
        return fakes.make_pass(token, exp=exp if exp is not None else int(time.time()) + 86400)

    def test_status_counts_passes(self):
        self.hermes.push_on()
        code, text = self.status("status")
        self.assertIn("  Passes          \u2014", text.splitlines())
        self.registry().register(DEVICE, TOKEN, "production", KEY, "1.4 (500)", self.pass_for(TOKEN))
        self.registry().register(DEVICE_2, TOKEN_2, "production", KEY_2, "1.2 (420)")
        code, text = self.status("status")
        self.assertIn("  Passes          1 ok, 1 missing", text.splitlines())
        self.assertNotIn("notification pass", text)
        for secret in (self.pass_for(TOKEN), TOKEN, DEVICE):
            self.assertNotIn(secret, text)

    def test_status_json_passes(self):
        self.hermes.push_on()
        self.registry().register(DEVICE, TOKEN, "production", KEY, "1.4 (500)", self.pass_for(TOKEN))
        self.registry().register(DEVICE_2, TOKEN_2, "production", KEY_2, "1.4 (500)",
                                 self.pass_for(TOKEN_2, exp=1))
        facts = json.loads(self.status("status", "--json")[1])
        self.assertEqual(facts["push"]["phones_passes"], {"ok": 1, "missing": 0, "expired": 1, "refused": 0})
        self.assertNotIn(self.pass_for(TOKEN), json.dumps(facts))

    def test_note_for_refused(self):
        self.hermes.push_on()
        self.registry().register(DEVICE, TOKEN, "production", KEY, "1.4 (500)", self.pass_for(TOKEN))
        self.assertNotIn("notification pass", self.status("status")[1])
        self.registry().record(DEVICE, TOKEN, "pass_needed", carried_pass=True)
        code, text = self.status("status")
        self.assertEqual(code, 0)
        self.assertIn("  Passes          1 refused", text.splitlines())
        self.assertIn("  - Some phones need to open Hervi to renew their notification pass.", text)
        facts = json.loads(self.status("status", "--json")[1])
        self.assertEqual(facts["push"]["phones_passes"]["refused"], 1)
        self.assertIn("Some phones need to open Hervi to renew their notification pass.", facts["warnings"])

    def test_an_unreadable_registry_is_a_note(self):
        state = self.plugin.bridge.plugin_state()
        state.data_dir.mkdir(parents=True, exist_ok=True)
        state.path.write_text("{nope", encoding="utf-8")
        code, text = self.status("status")
        self.assertEqual(code, 0)
        self.assertIn("The phones registered for notifications can't be read (RuntimeError)", text)


class PushTestCommandTests(PushCliTest):
    def setUp(self) -> None:
        super().setUp()
        from .fake_relay import FakeRelay

        self.relay = FakeRelay()
        self.addCleanup(self.relay.close)

    def test_it_sends_the_test_kind_to_every_phone(self):
        self.hermes.push_on(self.relay.url)
        self.add_phones()
        self.relay.answer(200, {"status": "sent"})
        self.relay.answer(410, {"status": "gone"})
        code, text = self.status("push", "test")
        self.assertEqual(code, 1)
        lines = text.splitlines()
        self.assertEqual(lines[0], f"2 phones: sent, gone (relay 127.0.0.1:{self.relay.server.server_address[1]})")
        self.assertIn("A phone that's gone was removed", text)
        bodies = [request.body for request in self.relay.requests]
        self.assertEqual([body["kind"] for body in bodies], ["test", "test"])
        self.assertEqual(bodies[0], {"token": TOKEN, "environment": "production", "kind": "test",
                                     "tag": "JKF7ZnopSLx4EAaCW3a2Hx", "rid": "OCP-6sKkUFdHeoBp", "ttl_s": 600})
        self.assertEqual(bodies[1]["tag"], "aQqme-vKrQ2yleh4LxBkXm")
        self.assertEqual(list(self.registry().devices()), [DEVICE])
        for secret in (TOKEN, TOKEN_2, KEY, KEY_2, DEVICE, DEVICE_2, "JKF7Zn"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, self.logs.text)

    def test_all_sent_is_success(self):
        self.hermes.push_on(self.relay.url)
        self.add_phones()
        code, text = self.status("push", "test")
        self.assertEqual((code, text.splitlines()[0][:16]), (0, "2 phones: sent, "))

    def test_push_off(self):
        self.add_phones()
        code, text = self.status("push", "test")
        self.assertEqual(code, 1)
        self.assertIn("Push is off for this profile", text)
        self.assertIn("plugins.entries.hervi.settings.push: true", text)
        self.assertEqual(self.relay.requests, [])

    def test_no_phones(self):
        self.hermes.push_on(self.relay.url)
        code, text = self.status("push", "test")
        self.assertEqual(code, 1)
        self.assertIn("No phone has registered for notifications in this profile yet.", text)

    def test_a_relay_that_is_not_https(self):
        self.hermes.push_on("http://relay.example.org")
        self.add_phones()
        code, text = self.status("push", "test")
        self.assertEqual(code, 1)
        self.assertIn("No notification can go out: plugins.entries.hervi.settings.push_relay must be https", text)

    def test_push_without_an_action(self):
        self.assertEqual(self.status("push")[0], 2)


if __name__ == "__main__":
    unittest.main()
