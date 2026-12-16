"""Push hooks use a turn's own public identity, canonical id and viewers, and only queue work."""

from __future__ import annotations

import contextvars
import os
import sys
import unittest
from unittest import mock

try:
    from . import fakes
    from .support import SID, PluginTest
except ImportError:
    import fakes  # type: ignore[no-redef]
    from support import SID, PluginTest  # type: ignore[no-redef]

KEY, KEY_2, TOKEN, TOKEN_2 = fakes.PUSH_KEY, fakes.PUSH_KEY_2, fakes.PUSH_TOKEN, fakes.PUSH_TOKEN_2
DEVICE = "0f8e3c3a-7d1b-4c55-9a2e-3b4c5d6e7f80"
DEVICE_2 = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
RELAY = "https://relay.example.org"
#: The probe the turn's own context carries (the profile's home override in Hermes).
PROFILE = contextvars.ContextVar("profile", default="launch")

END = {"session_id": fakes.AGENT_SESSION_ID, "task_id": "t", "turn_id": "u", "completed": True, "failed": False,
       "interrupted": False, "turn_exit_reason": "text_response", "model": "m", "platform": "hervi"}


class HookTest(PluginTest):
    def setUp(self) -> None:
        super().setUp()
        self.hermes.push_on(RELAY)
        self.hermes.viewers = []
        self.hermes.session_env["HERMES_SESSION_CHAT_ID"] = fakes.ROOT_ID
        self.register()
        self.add_device()

    def add_device(self, device=DEVICE, token=TOKEN, key=KEY, environment="production"):
        push = self.plugin.push
        push.Registry(self.plugin.bridge.plugin_state(), push.bundled()).register(
            device, token, environment, key, "1.2 (420)")

    def end(self, **changes):
        self.ctx.fire("on_session_end", **{**END, **changes})

    def ask(self, kind="clarify", **changes):
        self.ctx.fire("on_human_input_request", **{"kind": kind, "request_id": "r" * 32,
                                                    "session_id": fakes.AGENT_SESSION_ID, "session_key": "k",
                                                    "platform": "hervi", "prompt": "Which one?", **changes})

    def kinds(self):
        return [job.kind for job in self.worker.jobs]

    def assertNothingQueued(self, reason=None):
        self.assertEqual(self.worker.jobs, [])
        if reason:
            self.assertIn(f"not sent ({reason})", self.logs.text)


class RegisteredTests(HookTest):
    def test_both_hooks_are_registered(self):
        self.assertEqual(sorted(self.ctx.hooks), ["on_human_input_request", "on_session_end"])
        self.assertIs(self.ctx.hooks["on_session_end"][0], self.plugin.hooks.on_session_end)
        self.assertIn("Hervi push: 2 of 2 hooks registered (push is on in this profile)", self.logs.text)


class ReplyTests(HookTest):
    def test_a_finished_reply_with_no_app_attached_queues_one_job_per_phone(self):
        self.add_device(DEVICE_2, TOKEN_2, KEY_2, "sandbox")
        self.end()
        self.assertEqual(self.kinds(), ["reply", "reply"])
        first, second = self.worker.jobs
        self.assertEqual(first.body(), {"token": TOKEN, "environment": "production", "kind": "reply",
                                        "tag": "Opu5vzecUHN-FdsYTlfoB7", "rid": "OCP-6sKkUFdHeoBp", "ttl_s": 86400})
        self.assertEqual((second.tag, second.rid, second.environment),
                         ("v4InlomLzN3r7a4SRcQX_P", "qGfNpFonfItJb1m7", "sandbox"))
        self.assertEqual(first.url, "https://relay.example.org/v1/notify")
        self.assertIn("Hervi push reply: queued for 2 of 2 phones", self.logs.text)

    def test_the_job_runs_under_the_hook_s_context(self):
        token = PROFILE.set("family-anna")
        try:
            self.end()
        finally:
            PROFILE.reset(token)
        context = self.worker.contexts[0]
        self.assertIsInstance(context, contextvars.Context)
        self.assertEqual(context.run(PROFILE.get), "family-anna")

    def test_an_interrupted_or_failed_or_incomplete_turn_is_not_a_reply(self):
        for changes in ({"interrupted": True}, {"failed": True}, {"completed": False}, {"completed": None}):
            with self.subTest(**changes):
                self.end(**changes)
                self.assertNothingQueued("the turn didn't finish")

    def test_no_canonical_chat_id_never_falls_back_to_an_agent_id(self):
        self.hermes.session_env.pop("HERMES_SESSION_CHAT_ID")
        self.end()
        self.assertNothingQueued("not a Hervi chat")

    def test_a_compressed_agent_id_does_not_change_the_chat_tag(self):
        self.hermes.session_env["HERMES_SESSION_ID"] = "another-agent"
        self.end(session_id="another-agent")
        self.assertEqual(self.worker.jobs[0].tag, self.plugin.push.chat_tag(KEY, fakes.ROOT_ID))


class GateTests(HookTest):
    """Every row of the matrix, through the real bridge over the fakes."""

    def test_push_off(self):
        self.hermes.config["plugins"]["entries"]["hervi"]["settings"]["push"] = False
        self.end()
        self.assertNothingQueued("push is off")

    def test_push_never_set(self):
        self.hermes.config["plugins"].pop("entries")
        self.end()
        self.assertNothingQueued("push is off")

    def test_no_phone_registered(self):
        self.plugin.push.Registry(self.plugin.bridge.plugin_state(), self.plugin.push.bundled()).unregister(DEVICE)
        self.end()
        self.assertNothingQueued("no phone registered")

    def test_a_chat_from_another_app(self):
        for source in ("desktop", "tui", "", None):
            with self.subTest(source=source):
                self.hermes.source = source
                self.end()
                self.assertNothingQueued("not a Hervi chat")

    def test_the_platform_alone_is_never_trusted(self):
        self.hermes.source = "desktop"
        self.hermes.session_env["HERMES_SESSION_SOURCE"] = "hervi"
        with mock.patch.dict(os.environ, {"HERMES_PLATFORM": "hervi"}):
            self.end(platform="hervi")
        self.assertNothingQueued("not a Hervi chat")

    def test_a_sub_agent(self):
        self.end(session_id="20261112_091500_child1")
        self.assertNothingQueued("a sub-agent's event")
        self.ask(session_id="20261112_091500_child1")
        self.end(session_id=None)
        self.assertNothingQueued()

    def test_an_attached_app(self):
        self.hermes.viewers = [fakes.CLIENT]
        self.end()
        self.ask()
        self.assertNothingQueued("the app is attached")

    def test_no_viewer_data_means_no_push_and_one_warning(self):
        self.hermes.viewers = None
        self.end()
        self.end()
        self.assertNothingQueued("can't tell whether the app is attached")
        warnings = [r for r in self.logs.records if r.levelname == "WARNING" and "attached" in r.getMessage()]
        self.assertEqual(len(warnings), 1)

    def test_no_agent_yet(self):
        self.hermes.session_env.pop("HERMES_SESSION_ID")
        self.end()
        self.assertNothingQueued("a sub-agent's event")

    def test_automated_forked_delegated_and_unbound_events_never_notify(self):
        for field, value in (("delegated", True), ("creator", None), ("submitter", None),
                             ("origin", "process_notification"), ("fork", "side_question")):
            with self.subTest(field=field), mock.patch.object(self.hermes, field, value):
                self.end()
                self.ask()
                self.assertNothingQueued("not a Hervi chat")

    def test_a_viewer_that_did_not_announce_itself_suppresses_push(self):
        self.hermes.viewers = [{"name": None, "kind": None}]
        self.end()
        self.assertNothingQueued("the app is attached")

    def test_a_relay_that_isn_t_https_means_no_push_and_one_warning(self):
        self.hermes.config["plugins"]["entries"]["hervi"]["settings"]["push_relay"] = "http://relay.example.org"
        self.end()
        self.ask()
        self.assertNothingQueued("the relay address can't be used")
        warnings = [r.getMessage() for r in self.logs.records if r.levelname == "WARNING"]
        self.assertEqual(warnings, ["Hervi push is off: plugins.entries.hervi.settings.push_relay must be https "
                                    "(http only to this computer, for tests)"])

    def test_a_broken_internal_never_raises(self):
        self.hermes.modules["gateway.session_context"].get_session_env = None
        self.end()  # returned
        self.assertNothingQueued()
        self.assertIn("Hervi push reply: internal error TypeError at bridge.py:", self.logs.text)

    def test_a_corrupt_registry_never_raises(self):
        state = self.plugin.bridge.plugin_state()
        state.path.write_text("{nope", encoding="utf-8")
        self.end()
        self.assertNothingQueued()
        self.assertIn("Hervi push reply: internal error RuntimeError", self.logs.text)


class InputTests(HookTest):
    def test_approval_and_clarify(self):
        self.ask("approval")
        self.ask("clarify")
        self.assertEqual(self.kinds(), ["approval", "question"])
        self.assertEqual([job.ttl_s for job in self.worker.jobs], [300, 3600])

    def test_sudo_and_others_never_notify(self):
        for kind in ("sudo", "secret", "", None):
            with self.subTest(kind=kind):
                self.ask(kind)
        self.assertNothingQueued("nothing to notify")


class DebounceTests(HookTest):
    def test_one_job_per_phone_tag_and_kind_every_15_s(self):
        now = [0.0]
        self.plugin.hooks._debouncer = self.plugin.push.Debouncer(15, clock=lambda: now[0])
        self.end()
        self.end()
        self.ask("clarify")
        self.assertEqual(self.kinds(), ["reply", "question"])
        self.hermes.session_env["HERMES_SESSION_CHAT_ID"] = "20261112_083954_88dfaf"  # another chat: another tag
        self.end()
        self.assertEqual(self.kinds(), ["reply", "question", "reply"])
        now[0] = 15.0
        self.hermes.session_env["HERMES_SESSION_CHAT_ID"] = "20261112_083416_19ab39"
        self.end()
        self.assertEqual(self.kinds(), ["reply", "question", "reply", "reply"])


class QueueTests(HookTest):
    def test_a_hook_never_waits_for_a_full_queue(self):
        self.plugin.relay.WORKER = self.plugin.relay.Worker(step=lambda job: None, maxsize=1)
        blocker = self.plugin.relay.WORKER
        blocker._ensure_started = lambda: None  # no thread: the queue stays full
        self.end()
        self.ask("clarify")
        self.ask("approval")
        self.assertEqual(blocker.dropped, 2)
        self.assertEqual(blocker.pending, 1)
        self.assertIn("Hervi push question: dropped, the queue is full (1 dropped so far)", self.logs.text)
        self.assertIn("Hervi push approval: queued for 0 of 1 phone", self.logs.text)


class PhoneToolTests(HookTest):
    def test_no_offline_card_or_approval_notification_for_a_non_replayable_request(self):
        self.assertEqual(self.call("hervi_location_get")["error"], "not_available")
        self.assertNothingQueued()
        self.assertEqual(self.hermes.sent, [])

    def test_an_attached_app_shows_the_card_itself(self):
        self.hermes.viewers = [fakes.CLIENT]
        self.hermes.settle_early()
        self.call("hervi_location_get")
        self.assertEqual(len(self.hermes.sent), 1)
        self.assertNothingQueued()

    def test_a_child_cannot_wake_or_ask_the_phone(self):
        self.hermes.delegated = True
        self.call("hervi_location_get")
        self.assertNothingQueued()
        self.assertEqual(self.hermes.sent, [])

    def test_a_refused_call_sends_no_push(self):
        self.hermes.source = "desktop"
        self.call("hervi_location_get")
        self.assertNothingQueued()


class EndToEndTests(HookTest):
    """The hooks, the real worker and a loopback relay: what arrives, and what the log never says."""

    def setUp(self) -> None:
        super().setUp()
        from .fake_relay import FakeRelay

        self.relay = FakeRelay()
        self.addCleanup(self.relay.close)
        self.hermes.push_on(self.relay.url)
        self.add_device(DEVICE_2, TOKEN_2, KEY_2, "sandbox")
        self.plugin.relay.WORKER = self.plugin.relay.Worker()

    def test_every_kind_reaches_the_relay_and_no_secret_reaches_the_log(self):
        self.relay.answer(200, {"status": "sent"})
        self.relay.answer(200, {"status": "sent", "environment": "production"})
        self.end()
        self.ask("clarify")
        self.ask("approval")
        self.hermes.settle_early()
        self.hermes.session_env["HERMES_SESSION_CHAT_ID"] = "20261112_083954_88dfaf"
        self.ask("approval")
        self.assertTrue(self.plugin.relay.WORKER.flush(10))
        bodies = [request.body for request in self.relay.requests]
        self.assertEqual(sorted(body["kind"] for body in bodies),
                         sorted(["reply", "reply", "question", "question", "approval", "approval", "approval",
                                 "approval"]))
        self.assertEqual({body["rid"] for body in bodies}, {"OCP-6sKkUFdHeoBp", "qGfNpFonfItJb1m7"})
        registry = self.plugin.push.Registry(self.plugin.bridge.plugin_state(), self.plugin.push.bundled())
        self.assertEqual(registry.devices()[DEVICE_2]["environment"], "production")
        text = self.logs.text
        self.assertIn("Hervi push reply: queued for 2 of 2 phones", text)
        self.assertIn("Hervi push question: sent after", text)
        secrets = {TOKEN, TOKEN_2, KEY, KEY_2, DEVICE, DEVICE_2, SID, fakes.AGENT_SESSION_ID, fakes.ROOT_ID,
                   "20261112_083954_88dfaf", self.relay.url, "Which one?"}
        for body in bodies:
            secrets |= {body["tag"], body["rid"]}
        self.assertEqual(sorted(secret for secret in secrets if secret in text), [])


class OutsideTests(HookTest):
    def test_without_the_push_state_api_no_hooks_but_tools_stay(self):
        sys.modules["hermes_cli.plugins_state"] = None
        ctx = fakes.RecordingContext()
        self.plugin.register(ctx)
        self.assertEqual(ctx.hooks, {})
        self.assertEqual(len(ctx.tools), 20)
        self.assertIn("Hervi push is off: this Hermes lacks hermes_cli.plugins_state", self.logs.text)

    def test_a_refused_hook_leaves_the_other(self):
        ctx = fakes.RecordingContext()
        ctx.fail_hook = "on_session_end"
        self.plugin.register(ctx)
        self.assertEqual(list(ctx.hooks), ["on_human_input_request"])
        self.assertIn("Hervi push: the on_session_end hook isn't available (ValueError", self.logs.text)


if __name__ == "__main__":
    unittest.main()
