"""relay.py against a real loopback HTTP relay (tests/fake_relay.py): the request, the answers, the retry and the
timeout, no redirects, https only, the registry updates, the bounded queue and the worker's context."""

from __future__ import annotations

import contextvars
import json
import threading
import time
import unittest

try:
    from . import fakes
    from .fake_relay import FakeRelay
    from .support import PluginTest
    from .test_hooks import DEVICE, DEVICE_2, KEY, KEY_2, TOKEN, TOKEN_2
except ImportError:
    import fakes  # type: ignore[no-redef]
    from fake_relay import FakeRelay  # type: ignore[no-redef]
    from support import PluginTest  # type: ignore[no-redef]
    from test_hooks import DEVICE, DEVICE_2, KEY, KEY_2, TOKEN, TOKEN_2  # type: ignore[no-redef]

CHAT = "20261112_083416_19ab39"
VALUE = contextvars.ContextVar("value", default="none")


class RelayTest(PluginTest):
    def setUp(self) -> None:
        super().setUp()
        self.relay = FakeRelay()
        self.addCleanup(self.relay.close)
        self.push = self.plugin.push
        self.spec = self.push.bundled()
        self.sleeps: list = []
        self.registry = self.push.Registry(self.plugin.bridge.plugin_state(), self.spec)
        self.registry.register(DEVICE, TOKEN, "production", KEY, "1.2 (420)")
        self.registry.register(DEVICE_2, TOKEN_2, "sandbox", KEY_2, "1.2 (420)")

    def jobs(self, kind="reply", url=None):
        url = url or self.relay.url + "/v1/notify"
        chat = "" if kind == "test" else CHAT
        return self.push.build_jobs(self.spec, self.registry.devices(), kind, chat, self.spec.ttl(kind), url)

    def job(self, **kwargs):
        return self.jobs(**kwargs)[0]

    def process(self, job, contract=None):
        return self.plugin.relay.process(job, contract=contract, sleep=self.sleeps.append)

    def contract_with(self, **limits):
        data = json.loads(json.dumps(self.spec.data))
        data["limits"].update(limits)
        return self.push.PushContract(data)


class DeliverTests(RelayTest):
    def test_the_request_is_exactly_the_job(self):
        outcome = self.process(self.job())
        self.assertEqual((outcome.status, outcome.attempts, outcome.http), ("sent", 1, 200))
        request = self.relay.requests[0]
        self.assertEqual((request.method, request.path), ("POST", "/v1/notify"))
        self.assertEqual(request.headers["Content-Type"], "application/json")
        self.assertEqual(request.body, {"token": TOKEN, "environment": "production", "kind": "reply",
                                        "tag": "Opu5vzecUHN-FdsYTlfoB7", "rid": "OCP-6sKkUFdHeoBp",
                                        "ttl_s": 86400})
        self.assertLessEqual(len(request.raw), self.spec.limits.max_relay_body_bytes)
        self.assertNotIn("Cookie", request.headers)
        self.assertNotIn("Authorization", request.headers)
        entry = self.registry.devices()[DEVICE]
        self.assertEqual(entry["last_outcome"], "sent")
        self.assertEqual(self.registry.last()["outcome"], "sent")

    def test_gone_removes_the_phone(self):
        self.relay.answer(410, {"status": "gone"})
        outcome = self.process(self.job())
        self.assertEqual(outcome.status, "gone")
        self.assertEqual(list(self.registry.devices()), [DEVICE_2])
        self.assertIn("Hervi push: a phone's registration is gone at Apple; removed it (1 left)", self.logs.text)
        self.assertEqual(self.registry.last()["outcome"], "gone")

    def test_gone_without_a_body_still_removes_the_phone(self):
        self.relay.answer(410, b"")
        self.assertEqual(self.process(self.job()).status, "gone")
        self.assertFalse(self.registry.has(DEVICE))

    def test_the_environment_the_relay_returns_is_stored(self):
        self.relay.answer(200, {"status": "sent", "environment": "sandbox"})
        outcome = self.process(self.job())
        self.assertEqual((outcome.status, outcome.environment), ("sent", "sandbox"))
        self.assertEqual(self.registry.devices()[DEVICE]["environment"], "sandbox")
        self.assertIn("environment was corrected", self.logs.text)

    def test_a_5xx_is_retried_once_after_the_contract_s_pause(self):
        self.relay.answer(502, {"status": "failed"})
        outcome = self.process(self.job())
        self.assertEqual((outcome.status, outcome.attempts), ("sent", 2))
        self.assertEqual(self.sleeps, [2])
        self.assertEqual(len(self.relay.requests), 2)
        self.relay.answer(500, b"oops")
        self.relay.answer(503, b"")
        outcome = self.process(self.job())
        self.assertEqual((outcome.status, outcome.attempts, outcome.http), ("failed", 2, 503))
        self.assertEqual(len(self.relay.requests), 4, "never a third try")

    def test_throttled_and_rejected_are_final(self):
        for status, body in ((429, {"status": "throttled"}), (400, {"status": "rejected"}), (403, b"")):
            with self.subTest(status=status):
                before = len(self.relay.requests)
                self.relay.answer(status, body)
                outcome = self.process(self.job())
                self.assertEqual(outcome.attempts, 1)
                self.assertEqual(outcome.status, "throttled" if status == 429 else "rejected")
                self.assertEqual(len(self.relay.requests), before + 1)
        self.assertTrue(self.registry.has(DEVICE), "only gone removes a phone")

    def test_a_network_error_is_retried_once_then_unreachable(self):
        url = self.relay.url + "/v1/notify"
        self.relay.close()
        outcome = self.process(self.job(url=url))
        self.assertEqual((outcome.status, outcome.attempts), ("unreachable", 2))
        self.assertEqual(self.sleeps, [2])
        self.assertEqual(self.registry.devices()[DEVICE]["last_outcome"], "unreachable")

    def test_a_slow_relay_times_out(self):
        contract = self.contract_with(relay_timeout_s=1, relay_retry_after_s=0)
        self.relay.answer(200, {"status": "sent"}, delay_s=1.5)
        self.relay.answer(200, {"status": "sent"}, delay_s=1.5)
        started = time.monotonic()
        outcome = self.plugin.relay.deliver(self.job(), contract, sleep=self.sleeps.append)
        self.assertEqual((outcome.status, outcome.attempts), ("unreachable", 2))
        self.assertIn(outcome.detail, ("TimeoutError", "timeout"))
        # Two 1 s timeouts, not the relay's 1.5 s answers twice over plus a hang: generous for a busy CI runner.
        self.assertLess(time.monotonic() - started, 10.0)

    def test_a_redirect_is_never_followed(self):
        self.relay.answer(307, b"", headers={"Location": self.relay.url + "/elsewhere"})
        outcome = self.process(self.job())
        self.assertEqual((outcome.status, outcome.detail, outcome.attempts), ("failed", "redirect", 1))
        self.assertEqual([r.path for r in self.relay.requests], ["/v1/notify"])

    def test_https_only(self):
        outcome = self.process(self.job(url="http://relay.example.org/v1/notify"))
        self.assertEqual((outcome.status, outcome.detail, outcome.attempts), ("rejected", "relay address", 0))
        self.assertEqual(self.relay.requests, [])

    def test_a_nonsense_answer(self):
        self.relay.answer(200, b"<html>")
        self.assertEqual(self.process(self.job()).detail, "invalid response")
        self.relay.answer(200, {"status": "delivered"})
        self.assertEqual(self.process(self.job()).status, "failed")
        self.relay.answer(200, b"{" + b" " * 5000 + b"}")
        self.assertEqual(self.process(self.job()).status, "failed")

    def test_a_job_the_contract_refuses_is_never_sent(self):
        job = self.job()
        bad = type(job)(kind="alert", device_id=job.device_id, url=job.url, token=job.token,
                        environment=job.environment, tag=job.tag, rid=job.rid, ttl_s=job.ttl_s)
        self.assertEqual(self.process(bad).status, "rejected")
        self.assertEqual(self.relay.requests, [])


class WorkerTests(RelayTest):
    def test_the_worker_sends_in_order_under_each_job_s_context(self):
        seen = []
        worker = self.plugin.relay.Worker(step=lambda job: seen.append((job.device_id, VALUE.get())))
        for job, value in zip(self.jobs(), ("first", "second")):
            token = VALUE.set(value)
            try:
                self.assertTrue(worker.enqueue(job))  # the caller's context, copied
            finally:
                VALUE.reset(token)
        self.assertTrue(worker.flush(5))
        self.assertEqual(seen, [(DEVICE, "first"), (DEVICE_2, "second")])
        self.assertTrue(worker._thread.daemon)
        self.assertEqual(worker._thread.name, "hervi-push")

    def test_the_default_worker_reaches_the_relay(self):
        self.plugin.relay.WORKER = None
        worker = self.plugin.relay.worker()
        self.assertIs(self.plugin.relay.worker(), worker)
        for job in self.jobs("question"):
            worker.enqueue(job)
        self.assertTrue(worker.flush(10))
        self.assertEqual(sorted(r.body["environment"] for r in self.relay.requests), ["production", "sandbox"])
        self.assertEqual({r.body["kind"] for r in self.relay.requests}, {"question"})

    def test_the_queue_holds_64_and_drops_the_rest(self):
        self.assertEqual(self.plugin.relay.QUEUE_MAX, 64)
        release = threading.Event()
        worker = self.plugin.relay.Worker(step=lambda job: release.wait(5))
        job = self.job()
        accepted = sum(worker.enqueue(job) for _ in range(70))
        release.set()
        self.assertIn(accepted, (64, 65))  # 64 queued, plus perhaps one the thread already took
        self.assertEqual(worker.dropped, 70 - accepted)
        self.assertIn("Hervi push reply: dropped, the queue is full", self.logs.text)
        self.assertTrue(worker.flush(10))

    def test_a_crashing_step_keeps_the_worker_alive(self):
        calls = []

        def step(job):
            calls.append(job.kind)
            if len(calls) == 1:
                raise RuntimeError("boom")

        worker = self.plugin.relay.Worker(step=step)
        worker.enqueue(self.job())
        worker.enqueue(self.job())
        self.assertTrue(worker.flush(5))
        self.assertEqual(calls, ["reply", "reply"])
        self.assertIn("Hervi push reply: internal error RuntimeError", self.logs.text)

    def test_send_now_runs_inline(self):
        self.relay.answer(200, {"status": "sent"})
        self.relay.answer(410, {"status": "gone"})
        outcomes = self.plugin.relay.send_now(self.jobs("test"))
        self.assertEqual([o.status for o in outcomes], ["sent", "gone"])
        self.assertEqual(list(self.registry.devices()), [DEVICE])
        self.assertEqual({r.body["tag"] for r in self.relay.requests}, {"JKF7ZnopSLx4EAaCW3a2Hx",
                                                                        self.push.chat_tag(KEY_2, "")})


class ForwardTests(RelayTest):
    def forward(self, path="/v1/attest/challenge", body=None, url=None, **kwargs):
        return self.plugin.relay.forward((url or self.relay.url) + path, {} if body is None else body, self.spec,
                                         sleep=self.sleeps.append, **kwargs)

    def test_a_5xx_is_retried_once_then_the_relay_s_answer_stands(self):
        self.relay.answer(502, {"status": "failed"})
        self.relay.answer(200, {"status": "ok", "challenge": fakes._PUSH["pass"]["vectors"]["challenge"]})
        self.assertEqual(self.forward()[0], "ok")
        self.assertEqual(self.sleeps, [self.spec.limits.relay_retry_after_s])
        self.sleeps.clear()
        self.relay.answer(503, {"status": "failed"})
        self.relay.answer(503, b"")
        self.assertEqual(self.forward(), ("failed", {}))
        self.assertEqual(len(self.relay.requests), 4)

    def test_a_4xx_is_final(self):
        self.relay.answer(429, {"status": "throttled"})
        self.assertEqual(self.forward(), ("throttled", {}))
        self.relay.answer(400, b"nope")
        self.assertEqual(self.forward(), ("rejected", {}))
        self.assertEqual((len(self.relay.requests), self.sleeps), (2, []))

    def test_a_redirect_is_not_followed_and_never_raises(self):
        self.relay.answer(302, {}, headers={"Location": self.relay.url + "/elsewhere"})
        self.assertEqual(self.forward(), ("failed", {}))
        self.assertEqual(len(self.relay.requests), 1)
        self.assertEqual(self.forward(url="https://relay.example.org:1/x", body=object()), ("failed", {}))
        self.assertEqual(self.forward(url="http://relay.example.org"), ("failed", {}))

    def test_no_answer_is_unreachable_after_one_retry(self):
        self.relay.close()
        self.assertEqual(self.forward(), ("unreachable", {}))
        self.assertEqual(self.sleeps, [self.spec.limits.relay_retry_after_s])


class PassTests(RelayTest):
    def add_pass(self, device=DEVICE, token=TOKEN, key=KEY):
        self.registry.register(device, token, "production", key, "1.2 (420)", fakes.make_pass(token, exp=2**31))

    def test_notify_carries_the_pass(self):
        self.add_pass()
        job = self.job()
        self.process(job)
        self.assertIsNotNone(job.pass_)
        self.assertEqual(self.relay.requests[0].body["pass"], job.pass_)

    def test_pass_needed_marks_refused_and_keeps_the_phone(self):
        self.add_pass()
        self.relay.answer(403, {"status": "pass_needed"})
        outcome = self.process(self.job())
        self.assertEqual((outcome.status, outcome.http), ("pass_needed", 403))
        self.assertEqual(self.registry.pass_state(DEVICE), "refused")
        self.assertTrue(self.registry.has(DEVICE))
        self.assertEqual(self.registry.devices()[DEVICE]["last_outcome"], "pass_needed")

    def test_pass_needed_without_a_pass_is_remembered_and_the_phone_stays(self):
        self.relay.answer(403, {"status": "pass_needed"})
        self.process(self.job())
        self.assertEqual(self.registry.pass_state(DEVICE), "missing")
        self.assertIs(self.registry.devices()[DEVICE]["pass_refused"], True)
        self.assertTrue(self.registry.has(DEVICE))

    def test_rejected_with_a_pass_marks_refused(self):
        self.add_pass()
        self.relay.answer(400, {"status": "rejected"})
        self.process(self.job())
        self.assertEqual(self.registry.pass_state(DEVICE), "refused")

    def test_rejected_without_a_pass_does_not(self):
        self.relay.answer(400, {"status": "rejected"})
        self.process(self.job())
        self.assertEqual(self.registry.pass_state(DEVICE), "missing")
        self.assertNotIn("pass_refused", self.registry.devices()[DEVICE])

    def test_a_bare_403_is_rejected(self):
        self.assertEqual(self.plugin.relay.interpret(403, None).status, "rejected")

    def test_a_sent_notice_that_carried_the_pass_clears_an_earlier_refusal(self):
        self.add_pass()
        self.relay.answer(403, {"status": "pass_needed"})
        self.process(self.job())
        self.assertEqual(self.registry.pass_state(DEVICE), "refused")
        self.relay.answer(200, {"status": "sent"})
        self.process(self.job())
        self.assertEqual(self.registry.pass_state(DEVICE), "ok")
        self.assertNotIn("pass_refused", self.registry.devices()[DEVICE])

    def test_a_sent_notice_without_a_pass_keeps_the_refusal(self):
        self.relay.answer(403, {"status": "pass_needed"})
        self.process(self.job())
        self.relay.answer(200, {"status": "sent"})
        self.process(self.job())
        self.assertIs(self.registry.devices()[DEVICE]["pass_refused"], True)

    def test_a_sent_answer_keeps_the_pass_ok(self):
        self.add_pass()
        self.process(self.job())
        self.assertEqual(self.registry.pass_state(DEVICE), "ok")

    def test_pass_never_in_repr_or_logs(self):
        self.add_pass()
        job = self.job()
        self.relay.answer(403, {"status": "pass_needed"})
        self.process(job)
        self.assertNotIn(job.pass_, repr(job) + str(job) + self.logs.text)


class LogTests(RelayTest):
    def test_no_token_key_tag_rid_device_id_or_address_in_any_log(self):
        self.relay.answer(502, {"status": "failed"})
        self.relay.answer(200, {"status": "sent", "environment": "sandbox"})
        self.relay.answer(410, {"status": "gone"})
        jobs = self.jobs()
        for job in jobs:
            self.process(job)
        text = self.logs.text
        self.assertIn("Hervi push reply: sent after", text)
        self.assertIn("Hervi push reply: gone after", text)
        secrets = {TOKEN, TOKEN_2, KEY, KEY_2, DEVICE, DEVICE_2, CHAT, self.relay.url,
                   str(self.relay.server.server_address[1]), "127.0.0.1"}
        for job in jobs:
            secrets |= {job.tag, job.rid}
        self.assertEqual(sorted(secret for secret in secrets if secret in text), [])


if __name__ == "__main__":
    unittest.main()
