"""push.py, the pure parts: the bundled push contract, the tag and rid vectors, the settings, the gating matrix,
debouncing, the jobs and the device registry."""

from __future__ import annotations

import json
import unittest

try:
    from . import fakes
    from .support import PLUGIN, REPO, PluginTest
except ImportError:
    import fakes  # type: ignore[no-redef]
    from support import PLUGIN, REPO, PluginTest  # type: ignore[no-redef]

BUNDLED = PLUGIN / "contract" / "push.json"
SOURCE = REPO / "contract" / "push.json"
KEY, TOKEN, TOKEN_2 = fakes.PUSH_KEY, fakes.PUSH_TOKEN, fakes.PUSH_TOKEN_2
DEVICE = "0f8e3c3a-7d1b-4c55-9a2e-3b4c5d6e7f80"
DEVICE_2 = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


def device_id(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012x}"


class PushTest(PluginTest):
    def setUp(self) -> None:
        super().setUp()
        self.push = self.plugin.push
        self.spec = self.push.bundled()
        self.now = [1_800_000_000.0]

    def registry(self, state=None):
        state = state or self.plugin.bridge.plugin_state()
        return self.push.Registry(state, self.spec, clock=lambda: self.now[0])


class ContractTests(PushTest):
    @unittest.skipUnless(SOURCE.is_file(), "outside the repository (an installed copy)")
    def test_the_bundled_copy_is_byte_identical_to_the_repository_contract(self):
        self.assertEqual(BUNDLED.read_bytes(), SOURCE.read_bytes())

    def test_it_is_the_push_contract_version_1(self):
        spec = self.spec
        self.assertEqual((spec.schema_version, spec.default_relay, spec.notify_path, spec.routes_base),
                         (1, "https://relay.hervi.app", "/v1/notify", "/api/plugins/hervi"))
        self.assertEqual(spec.limits.max_devices_per_profile, 5)
        self.assertEqual((spec.limits.debounce_s, spec.limits.relay_timeout_s, spec.limits.relay_retry_after_s),
                         (15, 5, 2))
        self.assertEqual(sorted(spec.kinds), sorted(["reply", "approval", "question", "test"]))

    def test_ttls_default_and_clamp(self):
        spec = self.spec
        self.assertEqual(spec.ttl("reply"), 86400)
        self.assertEqual(spec.ttl("approval", 120), 120)
        self.assertEqual(spec.ttl("approval", 99999), 3600)
        self.assertEqual(spec.ttl("question", -5), 0)
        self.assertEqual(spec.ttl("test", "soon"), 600)
        self.assertEqual(spec.ttl("approval", True), 300)

    def test_every_example_notify_request_fits_and_every_rejected_one_does_not(self):
        for example in self.spec.data["examples"]:
            with self.subTest(example["name"]):
                self.assertTrue(self.spec.valid(self.spec.notify_request, example["notify"]))
        for example in self.spec.data["rejected_examples"]:
            with self.subTest(example["name"]):
                self.assertFalse(self.spec.valid(self.spec.notify_request, example["notify"]))

    def test_a_changed_algorithm_is_refused(self):
        data = json.loads(BUNDLED.read_text(encoding="utf-8"))
        data["tag"]["message_prefix"] = "hervi.chat.v2:"
        with self.assertRaises(self.push.PushContractError):
            self.push.PushContract(data)
        data = json.loads(BUNDLED.read_text(encoding="utf-8"))
        data["schema_version"] = 2
        with self.assertRaises(self.push.PushContractError):
            self.push.PushContract(data)
        with self.assertRaises(self.push.PushContractError):
            self.push.PushContract({"contract": "hervi.phone-tools"})


class TagTests(PushTest):
    def test_the_contract_vectors(self):
        for vector in self.spec.data["vectors"]:
            with self.subTest(chat=vector["chat_id"], key=vector["key"][:4]):
                self.assertEqual(self.push.chat_tag(vector["key"], vector["chat_id"]), vector["tag"])
                self.assertEqual(self.push.registration_tag(vector["key"]), vector["rid"])

    def test_tags_have_the_contract_formats(self):
        tag, rid = self.push.chat_tag(KEY, "any chat"), self.push.registration_tag(KEY)
        self.assertTrue(self.spec.format_ok("tag", tag))
        self.assertTrue(self.spec.format_ok("rid", rid))

    def test_a_bad_key_is_refused(self):
        for key in ("", "short", KEY + "A", KEY[:-1] + "=", "A" * 42 + "!", None):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    self.push.chat_tag(key, "chat")


class SettingTests(PushTest):
    def config(self, **values):
        return {"plugins": {"entries": {"hervi": {"settings": values}}}}

    def test_the_switch(self):
        switch = self.push.switch
        for value in (True, "true", "on", "ON ", 1, "yes", "1"):
            with self.subTest(value=value):
                self.assertTrue(switch(self.config(push=value))[0])
        for value in (False, "false", "off", 0, None, "", "no"):
            with self.subTest(value=value):
                self.assertEqual(switch(self.config(push=value)), (False, f"{self.push.SETTING} is off"))
        self.assertEqual(switch({}), (False, f"{self.push.SETTING} isn't set (off by default)"))
        self.assertEqual(switch({"plugins": "nonsense"})[0], False)
        on, why = switch(self.config(push="maybe"))
        self.assertFalse(on)
        self.assertIn("isn't true or false", why)
        self.assertFalse(switch(self.config(push=2))[0])

    def test_the_default_relay(self):
        relay = self.push.relay({}, self.spec)
        self.assertEqual((relay.base, relay.notify_url, relay.host, relay.problem, relay.configured),
                         ("https://relay.hervi.app", "https://relay.hervi.app/v1/notify",
                          "relay.hervi.app", "", False))

    def test_a_configured_relay(self):
        relay = self.push.relay(self.config(push_relay=" https://relay.example.org:8443/hervi/ "), self.spec)
        self.assertEqual((relay.notify_url, relay.host, relay.problem, relay.configured),
                         ("https://relay.example.org:8443/hervi/v1/notify", "relay.example.org:8443", "", True))

    def test_http_only_to_this_computer(self):
        for url in ("http://127.0.0.1", "http://localhost:9", "http://[::1]:9000"):
            with self.subTest(url=url):
                self.assertEqual(self.push.relay(self.config(push_relay=url), self.spec).problem, "")
        for url in ("http://relay.example.org", "http://10.0.0.5", "ftp://relay.example.org",
                    "https://user:pw@relay.example.org", "https://relay.example.org/?token=1",
                    "https://relay.example.org/#x", "relay.example.org", "https://", 42):
            with self.subTest(url=url):
                relay = self.push.relay(self.config(push_relay=url), self.spec)
                self.assertNotEqual(relay.problem, "")
                self.assertEqual(relay.notify_url, "")

    def test_an_empty_relay_setting_means_the_default(self):
        self.assertEqual(self.push.relay(self.config(push_relay="  "), self.spec).host, "relay.hervi.app")


class DecideTests(PushTest):
    def chat(self, **changes):
        values = {"dashboard": True, "sid": "a1b2", "found": True, "source": "hervi",
                  "agent_session_id": "agent-1", "chat_id": "root-1", "answering": 0}
        values.update(changes)
        return self.push.Chat(**values)

    def decide(self, kind="reply", chat=None, **changes):
        arguments = {"push_on": True, "relay_ok": True, "devices": 1, "session_id": "agent-1", "finished": True}
        arguments.update(changes)
        return self.push.decide(kind, chat or self.chat(), **arguments)

    def test_everything_in_place_sends(self):
        for kind in ("reply", "approval", "question", "test"):
            self.assertEqual(self.decide(kind), self.push.Decision(True, ""))

    def test_the_matrix(self):
        push = self.push
        cases = [
            ("no kind (a password prompt)", self.decide(None), push.NO_KIND),
            ("an unknown kind", self.decide("alert"), push.NO_KIND),
            ("interrupted or failed", self.decide(finished=False), push.NOT_FINISHED),
            ("not the dashboard", self.decide(chat=self.chat(dashboard=False)), push.NOT_DASHBOARD),
            ("no sid", self.decide(chat=self.chat(sid="")), push.NO_CHAT),
            ("an unknown chat", self.decide(chat=self.chat(found=False)), push.NO_CHAT),
            ("another app's chat", self.decide(chat=self.chat(source="desktop")), push.NOT_HERVI),
            ("a chat with no source", self.decide(chat=self.chat(source="")), push.NOT_HERVI),
            ("a sub-agent", self.decide(session_id="child-1"), push.SUB_AGENT),
            ("no session id", self.decide(session_id=""), push.SUB_AGENT),
            ("no chat id", self.decide(chat=self.chat(chat_id="")), push.NO_CHAT_ID),
            ("can't tell", self.decide(chat=self.chat(answering=None)), push.CANT_TELL),
            ("attached", self.decide(chat=self.chat(answering=1)), push.ATTACHED),
            ("two attached", self.decide(chat=self.chat(answering=2)), push.ATTACHED),
            ("push off", self.decide(push_on=False), push.PUSH_OFF),
            ("no relay", self.decide(relay_ok=False), push.NO_RELAY),
            ("no devices", self.decide(devices=0), push.NO_DEVICES),
        ]
        for name, decision, reason in cases:
            with self.subTest(name):
                self.assertEqual(decision, push.Decision(False, reason))

    def test_no_session_check_for_a_phone_tool_card(self):
        self.assertTrue(self.decide("approval", session_id=None).send)

    def test_devices_are_counted_last_and_lazily(self):
        counted = []

        def devices():
            counted.append(1)
            return 2

        self.assertFalse(self.decide(chat=self.chat(answering=1), devices=devices).send)
        self.assertEqual(counted, [])
        self.assertTrue(self.decide(devices=devices).send)
        self.assertEqual(counted, [1])


class JobTests(PushTest):
    def test_one_job_per_phone_with_its_own_tag(self):
        other_key = fakes.PUSH_KEY_2
        devices = {DEVICE_2: {"token": TOKEN_2, "environment": "sandbox", "key": other_key, "added_at": 20},
                   DEVICE: {"token": TOKEN, "environment": "production", "key": KEY, "added_at": 10}}
        jobs = self.push.build_jobs(self.spec, devices, "reply", "20261112_083416_19ab39", 86400,
                                    "https://relay.example.org/v1/notify")
        self.assertEqual([job.device_id for job in jobs], [DEVICE, DEVICE_2])
        self.assertEqual(jobs[0].body(), {"token": TOKEN, "environment": "production", "kind": "reply",
                                          "tag": "Opu5vzecUHN-FdsYTlfoB7", "rid": "OCP-6sKkUFdHeoBp",
                                          "ttl_s": 86400})
        self.assertEqual((jobs[1].tag, jobs[1].rid), ("v4InlomLzN3r7a4SRcQX_P", "qGfNpFonfItJb1m7"))
        self.assertEqual(jobs[0].body(), self.spec.data["examples"][0]["notify"])

    def test_the_test_kind_tags_the_empty_chat_id(self):
        devices = {DEVICE: {"token": TOKEN, "environment": "production", "key": KEY}}
        job = self.push.build_jobs(self.spec, devices, "test", "", 600, "https://r/v1/notify")[0]
        self.assertEqual(job.tag, "JKF7ZnopSLx4EAaCW3a2Hx")

    def test_a_job_s_repr_shows_only_the_kind(self):
        devices = {DEVICE: {"token": TOKEN, "environment": "production", "key": KEY}}
        job = self.push.build_jobs(self.spec, devices, "reply", "chat", 60, "https://r/v1/notify")[0]
        text = repr(job) + str(job)
        for secret in (TOKEN, KEY, DEVICE, job.tag, job.rid, "https://r"):
            self.assertNotIn(secret, text)
        self.assertIn("reply", text)


class DebounceTests(PushTest):
    def test_one_per_key_per_window(self):
        now = [0.0]
        debouncer = self.push.Debouncer(15, clock=lambda: now[0])
        self.assertTrue(debouncer.allow(("d", "t", "reply")))
        self.assertFalse(debouncer.allow(("d", "t", "reply")))
        self.assertTrue(debouncer.allow(("d", "t", "approval")))
        self.assertTrue(debouncer.allow(("d", "other", "reply")))
        self.assertTrue(debouncer.allow(("e", "t", "reply")))
        now[0] = 14.9
        self.assertFalse(debouncer.allow(("d", "t", "reply")))
        now[0] = 15.0
        self.assertTrue(debouncer.allow(("d", "t", "reply")))
        now[0] = 100.0
        debouncer.allow(("x", "y", "reply"))
        self.assertEqual(len(debouncer._last), 1, "old keys are dropped")


class RegistryTests(PushTest):
    def register(self, registry, device=DEVICE, token=TOKEN, environment="production", key=KEY):
        registry.register(device, token, environment, key, "1.2 (420)")

    def test_register_and_read_back(self):
        registry = self.registry()
        self.assertEqual((registry.count(), registry.devices(), registry.last()), (0, {}, None))
        self.register(registry)
        devices = registry.devices()
        self.assertEqual(list(devices), [DEVICE])
        self.assertEqual(devices[DEVICE], {"token": TOKEN, "environment": "production", "key": KEY,
                                           "app_version": "1.2 (420)", "added_at": 1_800_000_000,
                                           "refreshed_at": 1_800_000_000})
        self.assertTrue(registry.has(DEVICE))
        self.assertEqual(fakes.FakePluginState.calls[-1], ("hervi", ""), "PluginState('hervi'), positionally")
        stored = json.loads(registry.state.path.read_text(encoding="utf-8"))
        self.assertEqual(list(stored), ["push_devices"])

    def test_a_refresh_keeps_added_at_and_moves_refreshed_at(self):
        registry = self.registry()
        self.register(registry)
        self.now[0] += 3600
        self.register(registry, environment="sandbox")
        entry = registry.devices()[DEVICE]
        self.assertEqual((entry["added_at"], entry["refreshed_at"], entry["environment"]),
                         (1_800_000_000, 1_800_003_600, "sandbox"))

    def test_the_same_token_under_a_new_id_replaces_the_old_registration(self):
        registry = self.registry()
        self.register(registry)
        self.register(registry, device=DEVICE_2)
        self.assertEqual(list(registry.devices()), [DEVICE_2])

    def test_the_cap_evicts_the_least_recently_refreshed(self):
        registry = self.registry()
        for number in range(1, 6):
            self.now[0] += 10
            registry.register(device_id(number), f"{number:02x}" * 32, "production", KEY, "1.2 (420)")
        self.now[0] += 10
        registry.register(device_id(1), "01" * 32, "production", KEY, "1.2 (420)")  # 1 is fresh again
        self.now[0] += 10
        registry.register(device_id(6), "06" * 32, "production", KEY, "1.2 (420)")
        self.assertEqual(sorted(registry.devices()), sorted(device_id(n) for n in (1, 3, 4, 5, 6)))
        self.assertEqual(registry.count(), 5)

    def test_stale_registrations_are_left_out_and_dropped(self):
        registry = self.registry()
        self.register(registry)
        self.now[0] += 29 * 86400
        self.register(registry, device=DEVICE_2, token=TOKEN_2)
        self.assertEqual(registry.count(), 2)
        self.now[0] += 2 * 86400  # DEVICE is 31 days old, DEVICE_2 two
        self.assertEqual(list(registry.devices()), [DEVICE_2])
        registry.unregister("ffffffff-ffff-4fff-8fff-ffffffffffff")  # any write drops it from the file
        self.assertEqual(list(registry.state.get("push_devices")), [DEVICE_2])

    def test_unusable_entries_are_ignored(self):
        state = self.plugin.bridge.plugin_state()
        good = {"token": TOKEN, "environment": "production", "key": KEY, "refreshed_at": 1_800_000_000}
        state.set("push_devices", {
            DEVICE: good,
            "not-an-id": good,
            DEVICE_2: {**good, "token": "XYZ"},
            device_id(3): {**good, "environment": "development"},
            device_id(4): {**good, "key": "short"},
            device_id(5): {**good, "refreshed_at": "yesterday"},
            device_id(6): "nonsense",
        })
        self.assertEqual(list(self.registry(state).devices()), [DEVICE])
        state.set("push_devices", ["nonsense"])
        self.assertEqual(self.registry(state).devices(), {})

    def test_unregister(self):
        registry = self.registry()
        self.register(registry)
        self.assertTrue(registry.unregister(DEVICE))
        self.assertFalse(registry.unregister(DEVICE))
        self.assertEqual(registry.count(), 0)

    def test_record_gone_removes_only_the_same_token(self):
        registry = self.registry()
        self.register(registry)
        self.assertEqual(registry.record(DEVICE, TOKEN_2, "gone"), "missing", "a newer token stays")
        self.assertTrue(registry.has(DEVICE))
        self.assertEqual(registry.record(DEVICE, TOKEN, "gone"), "removed")
        self.assertFalse(registry.has(DEVICE))
        self.assertEqual(registry.last(), {"outcome": "gone", "at": 1_800_000_000})

    def test_record_corrects_the_environment(self):
        registry = self.registry()
        self.register(registry, environment="sandbox")
        self.now[0] += 5
        self.assertEqual(registry.record(DEVICE, TOKEN, "sent", "production"), "corrected")
        entry = registry.devices()[DEVICE]
        self.assertEqual((entry["environment"], entry["last_outcome"], entry["last_at"]),
                         ("production", "sent", 1_800_000_005))
        self.assertEqual(registry.record(DEVICE, TOKEN, "throttled", "production"), "recorded")
        self.assertEqual(registry.record(DEVICE, TOKEN, "sent", "elsewhere"), "recorded")
        self.assertEqual(registry.devices()[DEVICE]["environment"], "production")
        self.assertEqual(registry.last(), {"outcome": "sent", "at": 1_800_000_005})

    def test_the_lock_file_lives_next_to_the_state(self):
        registry = self.registry()
        self.register(registry)
        self.assertTrue((registry.state.data_dir / ".hervi-push.lock").exists())

    def test_a_corrupt_state_raises(self):
        state = self.plugin.bridge.plugin_state()
        state.data_dir.mkdir(parents=True, exist_ok=True)
        state.path.write_text("{nope", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            self.registry(state).devices()


if __name__ == "__main__":
    unittest.main()


class PassTests(PushTest):
    def pass_for(self, token=TOKEN, exp=None):
        return fakes.make_pass(token, exp=exp if exp is not None else int(self.now[0]) + 86400)

    def register(self, registry, pass_=None, device=DEVICE, token=TOKEN):
        registry.register(device, token, "production", KEY, "1.2 (420)", pass_)

    def test_the_routes_and_states(self):
        self.assertEqual(self.push.ROUTES, ("status", "register", "unregister", "challenge", "attest", "renew"))
        self.assertEqual(self.push.PASS_STATES, ("ok", "missing", "expired", "refused"))
        self.assertIn("pass_needed", self.push.RELAY_STATUSES)

    def test_pass_expiry_reads_the_vector(self):
        vector = fakes.PASS_VECTOR
        self.assertEqual(self.push.pass_expiry(vector["pass"]), vector["exp"])

    def test_pass_expiry_refuses_anything_but_a_whole_version_1_pass(self):
        good = self.pass_for()
        for bad in (None, 5, "", good[:-1], good + "A", good + "=", fakes.make_pass(version=2),
                    fakes.make_pass(length=142), "!" * 191):
            self.assertIsNone(self.push.pass_expiry(bad), repr(bad)[:20])

    def test_register_without_pass_still_works(self):
        registry = self.registry()
        self.register(registry)
        self.assertEqual(registry.pass_state(DEVICE), "missing")
        self.assertNotIn("pass", registry.devices()[DEVICE])
        job = self.push.build_jobs(self.spec, registry.devices(), "reply", "chat", 60, "https://r/v1/notify")[0]
        self.assertNotIn("pass", job.body())

    def test_register_with_pass_stores_it_and_notify_carries_it(self):
        registry, pass_ = self.registry(), self.pass_for()
        self.register(registry, pass_)
        self.assertEqual(registry.devices()[DEVICE]["pass"], pass_)
        self.assertEqual(registry.pass_state(DEVICE), "ok")
        job = self.push.build_jobs(self.spec, registry.devices(), "reply", "chat", 60, "https://r/v1/notify")[0]
        self.assertEqual(job.body()["pass"], pass_)
        self.assertTrue(self.spec.valid(self.spec.notify_request, job.body()))

    def test_same_token_without_pass_keeps_the_pass(self):
        registry, pass_ = self.registry(), self.pass_for()
        self.register(registry, pass_)
        self.now[0] += 60
        self.register(registry)
        self.assertEqual(registry.devices()[DEVICE]["pass"], pass_)
        self.assertEqual(registry.pass_state(DEVICE), "ok")

    def test_new_token_drops_the_pass(self):
        registry = self.registry()
        self.register(registry, self.pass_for())
        self.register(registry, token=TOKEN_2)
        self.assertEqual(registry.pass_state(DEVICE), "missing")
        self.assertNotIn("pass", registry.devices()[DEVICE])

    def test_pass_for_another_token_is_not_stored(self):
        registry = self.registry()
        self.register(registry, self.pass_for(TOKEN_2))
        self.assertEqual(registry.pass_state(DEVICE), "missing")
        self.assertNotIn("pass", registry.devices()[DEVICE])
        # and it doesn't keep an older pass for a changed token either
        self.register(registry, self.pass_for())
        self.register(registry, self.pass_for(), token=TOKEN_2)
        self.assertEqual(registry.pass_state(DEVICE), "missing")

    def test_a_malformed_pass_is_not_stored(self):
        registry = self.registry()
        self.register(registry, "not-a-pass")
        self.assertEqual(registry.pass_state(DEVICE), "missing")

    def test_a_new_pass_clears_the_refusal(self):
        registry = self.registry()
        self.register(registry, self.pass_for())
        registry.record(DEVICE, TOKEN, "pass_needed", carried_pass=True)
        self.assertEqual(registry.pass_state(DEVICE), "refused")
        self.register(registry)  # no pass: the refusal stays
        self.assertEqual(registry.pass_state(DEVICE), "refused")
        self.register(registry, self.pass_for(exp=int(self.now[0]) + 99999))
        self.assertEqual(registry.pass_state(DEVICE), "ok")

    def test_pass_state_missing_expired_refused_ok(self):
        registry = self.registry()
        self.assertEqual(registry.pass_state(DEVICE), "missing")  # no device
        self.register(registry)
        self.assertEqual(registry.pass_state(DEVICE), "missing")  # no pass
        self.register(registry, self.pass_for(exp=int(self.now[0]) + 100))
        self.assertEqual(registry.pass_state(DEVICE), "ok")
        self.now[0] += 100  # exp <= now
        self.assertEqual(registry.pass_state(DEVICE), "expired")
        self.register(registry, self.pass_for(exp=int(self.now[0]) + 100))
        registry.record(DEVICE, TOKEN, "rejected", carried_pass=True)
        self.assertEqual(registry.pass_state(DEVICE), "refused")

    def test_a_stored_entry_with_a_bad_pass_loses_only_the_pass(self):
        registry = self.registry()
        self.register(registry)
        raw = registry.state.get("push_devices")
        raw[DEVICE]["pass"] = "garbage"
        registry.state.set("push_devices", raw)
        self.assertTrue(registry.has(DEVICE))
        self.assertNotIn("pass", registry.devices()[DEVICE])

    def test_pass_never_in_repr(self):
        registry, pass_ = self.registry(), self.pass_for()
        self.register(registry, pass_)
        job = self.push.build_jobs(self.spec, registry.devices(), "reply", "chat", 60, "https://r/v1/notify")[0]
        self.assertNotIn(pass_, repr(job) + str(job))
