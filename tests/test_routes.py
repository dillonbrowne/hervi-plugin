"""The push routes (routes.py) and their FastAPI glue (dashboard/plugin_api.py, over a minimal fake FastAPI):
the admission, the schemas, the size limit, the switch, and what's stored."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
import unittest
from unittest import mock

try:
    from . import fakes
    from .fake_relay import CHALLENGE, FakeRelay, PASS
    from .support import PLUGIN, PluginTest
    from .test_hooks import DEVICE, KEY, TOKEN
except ImportError:
    import fakes  # type: ignore[no-redef]
    from fake_relay import CHALLENGE, FakeRelay, PASS  # type: ignore[no-redef]
    from support import PLUGIN, PluginTest  # type: ignore[no-redef]
    from test_hooks import DEVICE, KEY, TOKEN  # type: ignore[no-redef]

REGISTRATION = {"device_id": DEVICE, "token": TOKEN, "environment": "production", "key": KEY,
                "app_version": "1.2 (420)"}


class Request:
    """The parts of a starlette Request the glue and the fake guard read."""

    def __init__(self, body: bytes = b"", admitted: bool = True, headers: dict = None, chunk: int = 512):
        self.admitted = admitted
        self._body = body
        self._chunk = chunk
        self.headers = {"content-length": str(len(body)), **(headers or {})}
        self.read = 0

    async def stream(self):
        for start in range(0, len(self._body), self._chunk):
            piece = self._body[start:start + self._chunk]
            self.read += len(piece)
            yield piece


def encode(value) -> bytes:
    return json.dumps(value).encode("utf-8")


class RouteTest(PluginTest):
    def setUp(self) -> None:
        super().setUp()
        self.routes = self.plugin.routes
        self.push = self.plugin.push

    def serve(self, route, value=None, *, body=None, admitted=True):
        body = encode(value) if body is None else body
        status, payload = self.routes.serve(route, body, Request(body, admitted))
        if status == 200:
            schema = self.push.bundled().route(route)["response"]
            self.assertTrue(self.push.bundled().valid(schema, payload), payload)
        return status, payload

    def registry(self):
        return self.push.Registry(self.plugin.bridge.plugin_state(), self.push.bundled())


class StatusTests(RouteTest):
    def test_status_with_push_off_and_on(self):
        self.assertEqual(self.serve("status", {"device_id": DEVICE}),
                         (200, {"schema_version": 1, "push": "off", "registered": False, "pass": "missing"}))
        self.hermes.push_on()
        self.assertEqual(self.serve("status", {"device_id": DEVICE}),
                         (200, {"schema_version": 1, "push": "on", "registered": False, "pass": "missing"}))


    def test_status_is_off_while_the_relay_address_is_unusable(self):
        self.hermes.push_on()
        self.hermes.config["plugins"]["entries"]["hervi"]["settings"]["push_relay"] = "http://relay.example.com"
        self.assertEqual(self.serve("status", {"device_id": DEVICE}),
                         (200, {"schema_version": 1, "push": "off", "registered": False, "pass": "missing"}))
        self.assertEqual(self.serve("register", REGISTRATION)[1]["registered"], False, "nothing stored either")


class RegisterTests(RouteTest):
    def test_register_stores_the_phone_while_push_is_on(self):
        self.hermes.push_on()
        self.assertEqual(self.serve("register", REGISTRATION),
                         (200, {"schema_version": 1, "push": "on", "registered": True, "pass": "missing"}))
        entry = self.registry().devices()[DEVICE]
        self.assertEqual((entry["token"], entry["environment"], entry["key"], entry["app_version"]),
                         (TOKEN, "production", KEY, "1.2 (420)"))
        self.assertEqual(self.serve("status", {"device_id": DEVICE})[1]["registered"], True)

    def test_register_stores_nothing_while_push_is_off(self):
        self.assertEqual(self.serve("register", REGISTRATION),
                         (200, {"schema_version": 1, "push": "off", "registered": False, "pass": "missing"}))
        self.assertEqual(self.registry().count(), 0)
        self.assertFalse(self.plugin.bridge.plugin_state().path.exists())

    def test_unregister_forgets_the_phone_whatever_the_switch(self):
        self.hermes.push_on()
        self.serve("register", REGISTRATION)
        self.hermes.config["plugins"]["entries"]["hervi"]["settings"]["push"] = False
        self.assertEqual(self.serve("unregister", {"device_id": DEVICE}),
                         (200, {"schema_version": 1, "push": "off", "registered": False, "pass": "missing"}))
        self.assertEqual(self.registry().count(), 0)
        self.assertEqual(self.serve("unregister", {"device_id": DEVICE})[0], 200, "twice is fine")


ATTEST = {"challenge": CHALLENGE, "key_id": "k" * 43, "attestation": "a" * 200, "token": TOKEN}
RENEW = {"challenge": CHALLENGE, "pass": PASS, "assertion": "s" * 100}


def padded(value, size: int) -> bytes:
    """`value` as JSON, padded with trailing whitespace to exactly `size` bytes (still schema-valid)."""
    body = encode(value)
    assert len(body) <= size
    return body + b" " * (size - len(body))


class PassRouteTest(RouteTest):
    def setUp(self) -> None:
        super().setUp()
        self.relay = FakeRelay()
        self.addCleanup(self.relay.close)
        self.hermes.push_on(self.relay.url)
        patch = mock.patch.object(self.plugin.relay.time, "sleep")
        self.sleeps = patch.start()
        self.addCleanup(patch.stop)


class ForwardingTests(PassRouteTest):
    def test_challenge_forwards_and_answers_the_challenge(self):
        self.assertEqual(self.serve("challenge", {}), (200, {"status": "ok", "challenge": CHALLENGE}))
        request = self.relay.requests[0]
        self.assertEqual((request.method, request.path, request.body), ("POST", "/v1/attest/challenge", {}))
        self.assertEqual(request.headers.get("User-Agent"), "hervi-plugin")

    def test_attest_forwards_the_body_unchanged(self):
        self.assertEqual(self.serve("attest", ATTEST), (200, {"status": "ok", "pass": PASS}))
        request = self.relay.requests[0]
        self.assertEqual((request.path, request.body), ("/v1/attest", ATTEST))

    def test_renew_forwards(self):
        self.assertEqual(self.serve("renew", RENEW), (200, {"status": "ok", "pass": PASS}))
        request = self.relay.requests[0]
        self.assertEqual((request.path, request.body), ("/v1/attest/renew", RENEW))

    def test_the_relay_s_refusals_are_answered_with_200(self):
        for http, status in ((400, "rejected"), (429, "throttled"), (502, "failed")):
            with self.subTest(status=status):
                self.relay.answer(http, {"status": status})
                if http == 502:
                    self.relay.answer(http, {"status": status})
                self.assertEqual(self.serve("attest", ATTEST), (200, {"status": status}))

    def test_off_answers_off_without_calling_the_relay(self):
        for route, value in (("challenge", {}), ("attest", ATTEST), ("renew", RENEW)):
            with self.subTest(route=route, why="switch"):
                self.hermes.config["plugins"]["entries"]["hervi"]["settings"]["push"] = False
                self.assertEqual(self.serve(route, value), (200, {"status": "off"}))
            with self.subTest(route=route, why="address"):
                self.hermes.push_on("http://relay.example.com")
                self.assertEqual(self.serve(route, value), (200, {"status": "off"}))
        self.assertEqual(self.relay.requests, [])

    def test_unreachable_relay(self):
        self.relay.close()
        self.assertEqual(self.serve("challenge", {}), (200, {"status": "unreachable"}))
        self.sleeps.assert_called_once_with(self.push.bundled().limits.relay_retry_after_s)

    def test_relay_answers_junk_gives_failed(self):
        for answer in (b"<html>", {"status": "ok"}, {"status": "ok", "challenge": "short"}, {"status": "ok", "pass": PASS},
                       {"status": "sent"}):
            with self.subTest(answer=answer):
                self.relay.answer(200, answer)
                self.assertEqual(self.serve("challenge", {}), (200, {"status": "failed"}))
        self.relay.answer(200, {"status": "ok", "pass": "x" * 190})
        self.assertEqual(self.serve("attest", ATTEST), (200, {"status": "failed"}))

    def test_body_limit_per_route(self):
        limits = self.push.bundled().limits
        self.assertEqual((self.routes.body_limit("attest"), self.routes.body_limit("renew")),
                         (limits.max_attest_body_bytes, limits.max_attest_body_bytes))
        for route in ("status", "register", "unregister", "challenge"):
            self.assertEqual(self.routes.body_limit(route), limits.max_route_body_bytes)
        self.assertEqual(limits.max_attest_body_bytes, 16384)

    def test_attest_body_limit(self):
        limit = self.push.bundled().limits.max_attest_body_bytes
        for route, value in (("attest", ATTEST), ("renew", RENEW)):
            with self.subTest(route=route):
                before = len(self.relay.requests)
                exact = padded(value, limit)
                self.assertEqual((len(exact), len(padded(value, limit + 1))), (16384, 16385))
                self.assertEqual(self.serve(route, body=exact)[0], 200)
                self.assertEqual(len(self.relay.requests), before + 1, "16384 bytes reach the relay")
                self.assertEqual(self.serve(route, body=padded(value, limit + 1)), (400, {"detail": "invalid"}))
                self.assertEqual(len(self.relay.requests), before + 1, "16385 never does")
        self.assertEqual(self.routes.serve("attest", None, Request(admitted=True)), (400, {"detail": "invalid"}))

    def test_requests_the_schema_refuses_never_reach_the_relay(self):
        for route, value in (("challenge", {"x": 1}), ("attest", {**ATTEST, "key_id": "short"}),
                             ("renew", {**RENEW, "assertion": "s"}), ("renew", {"challenge": CHALLENGE})):
            with self.subTest(route=route):
                self.assertEqual(self.serve(route, value), (400, {"detail": "invalid"}))
        self.assertEqual(self.relay.requests, [])

    def test_the_log_names_the_route_and_outcome_only(self):
        self.serve("attest", ATTEST)
        self.serve("renew", RENEW)
        self.serve("challenge", {})
        text = self.logs.text
        self.assertIn("Hervi push route attest: 200 after", text)
        self.assertIn("ok", text)
        for secret in (CHALLENGE, PASS, ATTEST["key_id"], ATTEST["attestation"], RENEW["assertion"], TOKEN,
                       self.relay.url, "127.0.0.1"):
            self.assertNotIn(secret, text)


class PassStateTests(RouteTest):
    def test_status_reports_pass_state(self):
        self.hermes.push_on()
        self.assertEqual(self.serve("status", {"device_id": DEVICE})[1]["pass"], "missing")
        self.serve("register", REGISTRATION)
        self.assertEqual(self.serve("status", {"device_id": DEVICE})[1]["pass"], "missing")
        self.registry().register(DEVICE, TOKEN, "production", KEY, "1.2 (420)", fakes.make_pass(TOKEN, exp=2**31))
        self.assertEqual(self.serve("status", {"device_id": DEVICE})[1]["pass"], "ok")
        self.registry().register(DEVICE, TOKEN, "production", KEY, "1.2 (420)", fakes.make_pass(TOKEN, exp=1))
        self.assertEqual(self.serve("status", {"device_id": DEVICE})[1]["pass"], "expired")
        self.assertEqual(self.serve("unregister", {"device_id": DEVICE})[1]["pass"], "missing")

    def test_register_accepts_pass(self):
        self.hermes.push_on()
        made = fakes.make_pass(TOKEN, exp=2**31)
        status, payload = self.serve("register", {**REGISTRATION, "pass": made})
        self.assertEqual((status, payload["pass"], payload["registered"]), (200, "ok", True))
        self.assertEqual(self.registry().devices()[DEVICE]["pass"], made)
        self.assertEqual(self.serve("register", {**REGISTRATION, "pass": "x"})[0], 400)
        self.assertNotIn(made, self.logs.text)


class InvalidTests(RouteTest):
    def test_bodies_that_do_not_fit_the_schema(self):
        self.hermes.push_on()
        cases = {
            "status": [{}, {"device_id": "not-a-uuid"}, {"device_id": DEVICE.upper()},
                       {"device_id": DEVICE, "token": TOKEN}, [DEVICE], "x", None, 3],
            "register": [{**REGISTRATION, "token": TOKEN.upper()}, {**REGISTRATION, "environment": "development"},
                         {**REGISTRATION, "key": KEY + "="}, {**REGISTRATION, "app_version": "1.2"},
                         {**REGISTRATION, "name": "Anna"}, {k: v for k, v in REGISTRATION.items() if k != "key"},
                         {**REGISTRATION, "token": 5}],
            "unregister": [{"device_id": DEVICE, "extra": True}, {"device_id": None}],
        }
        for route, values in cases.items():
            for value in values:
                with self.subTest(route=route, value=value):
                    self.assertEqual(self.serve(route, value), (400, {"detail": "invalid"}))
        self.assertEqual(self.registry().count(), 0)

    def test_bodies_that_are_not_json(self):
        for body in (b"", b"{", b"\xff\xfe", b"null"):
            with self.subTest(body=body):
                self.assertEqual(self.serve("status", body=body), (400, {"detail": "invalid"}))

    def test_an_oversized_body(self):
        limit = self.push.bundled().limits.max_route_body_bytes
        padded = encode({"device_id": DEVICE}) + b" " * limit
        self.assertEqual(self.serve("status", body=padded), (400, {"detail": "invalid"}))
        self.assertEqual(self.routes.serve("status", None, Request(admitted=True)), (400, {"detail": "invalid"}))

    def test_an_unknown_route(self):
        self.assertEqual(self.serve("delete", {"device_id": DEVICE}), (400, {"detail": "invalid"}))


class GuardTests(RouteTest):
    def test_a_request_the_dashboard_s_guard_refuses(self):
        self.hermes.push_on()
        self.assertEqual(self.serve("register", REGISTRATION, admitted=False), (401, {"detail": "Unauthorized"}))
        self.assertEqual(self.registry().count(), 0)

    def test_no_guard_means_no_admission(self):
        sys.modules["hermes_cli.plugin_host_http_auth"] = None
        self.assertEqual(self.serve("status", {"device_id": DEVICE})[0], 401)

    def test_anything_unexpected_is_unavailable(self):
        state = self.plugin.bridge.plugin_state()
        state.data_dir.mkdir(parents=True, exist_ok=True)
        state.path.write_text("{nope", encoding="utf-8")
        self.assertEqual(self.serve("status", {"device_id": DEVICE}), (500, {"detail": "unavailable"}))
        self.assertIn("Hervi push route status: internal error RuntimeError", self.logs.text)
        self.assertIn("Hervi push route status: 500 after", self.logs.text)


class LogTests(RouteTest):
    def test_the_log_names_the_route_and_status_only(self):
        self.hermes.push_on()
        self.serve("register", REGISTRATION)
        self.serve("status", {"device_id": DEVICE})
        self.serve("register", {**REGISTRATION, "name": "Anna"})
        self.serve("unregister", {"device_id": DEVICE})
        text = self.logs.text
        self.assertIn("Hervi push route register: 200 after", text)
        self.assertIn("Hervi push route register: 400 after", text)
        for secret in (DEVICE, TOKEN, KEY, "Anna", "1.2 (420)"):
            self.assertNotIn(secret, text)


# -- dashboard/plugin_api.py ------------------------------------------------------------------------------------

class FakeRouter:
    def __init__(self):
        self.routes: dict = {}

    def post(self, path):
        def decorate(function):
            self.routes[path] = function
            return function
        return decorate


class FakeJSONResponse:
    def __init__(self, content, status_code=200):
        self.content, self.status_code = content, status_code


def fake_fastapi() -> dict:
    fastapi = types.ModuleType("fastapi")
    fastapi.APIRouter = FakeRouter
    fastapi.Request = Request
    responses = types.ModuleType("fastapi.responses")
    responses.JSONResponse = FakeJSONResponse
    concurrency = types.ModuleType("fastapi.concurrency")

    async def run_in_threadpool(function, *args, **kwargs):
        return function(*args, **kwargs)

    concurrency.run_in_threadpool = run_in_threadpool
    return {"fastapi": fastapi, "fastapi.responses": responses, "fastapi.concurrency": concurrency}


class PluginApiTests(RouteTest):
    def setUp(self) -> None:
        super().setUp()
        saved = {name: sys.modules.get(name) for name in fake_fastapi()}
        sys.modules.update(fake_fastapi())

        def restore():
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module

        self.addCleanup(restore)
        name = "hermes_dashboard_plugin_hervi"  # what Hermes names it
        spec = importlib.util.spec_from_file_location(name, PLUGIN / "dashboard" / "plugin_api.py")
        self.api = importlib.util.module_from_spec(spec)
        sys.modules[name] = self.api
        self.addCleanup(sys.modules.pop, name, None)
        spec.loader.exec_module(self.api)
        self.addCleanup(self.evict)

    def evict(self):
        for key in [key for key in sys.modules if key == self.api.PACKAGE or key.startswith(self.api.PACKAGE + ".")]:
            del sys.modules[key]

    def post(self, path, request):
        response = asyncio.run(self.api.router.routes[path](request))
        return response.status_code, response.content

    def test_plugin_api_mounts_six_routes(self):
        self.assertEqual(sorted(self.api.router.routes), ["/push/attest", "/push/challenge", "/push/register",
                                                          "/push/renew", "/push/status", "/push/unregister"])

    def test_each_route_reads_its_own_body_limit(self):
        relay = FakeRelay()
        self.addCleanup(relay.close)
        self.hermes.push_on(relay.url)
        limit = self.push.bundled().limits.max_attest_body_bytes
        body = encode({**ATTEST, "attestation": "a" * 3000})
        self.assertGreater(len(body), self.push.bundled().limits.max_route_body_bytes)
        self.assertEqual(self.post("/push/attest", Request(body))[0], 200)
        self.assertEqual(self.post("/push/status", Request(body)), (400, {"detail": "invalid"}))
        for path, value in (("/push/attest", ATTEST), ("/push/renew", RENEW)):
            with self.subTest(path=path):
                before = len(relay.requests)
                self.assertEqual(self.post(path, Request(padded(value, limit)))[0], 200)
                self.assertEqual(len(relay.requests), before + 1)
                # declared length over the limit: refused before reading
                over = Request(padded(value, limit + 1))
                self.assertEqual(self.post(path, over), (400, {"detail": "invalid"}))
                self.assertEqual(over.read, 0)
                # no declared length: the stream is cut at 16385 bytes
                streamed = Request(padded(value, limit + 1), headers={"content-length": ""})
                self.assertEqual(self.post(path, streamed), (400, {"detail": "invalid"}))
                self.assertEqual(len(relay.requests), before + 1, "16385 never reaches the relay")

    def test_the_plugin_folder_loads_as_a_private_package(self):
        package = self.api.load_package()
        self.assertTrue(package.__name__.startswith("_hervi_push_routes_"))
        self.assertNotIn("hermes_plugins", package.__name__)
        self.assertIs(self.api.load_package(), package)
        self.assertIn(package.__name__ + ".routes", sys.modules)
        self.assertIsNot(package.routes, self.plugin.routes, "a copy of its own, never the hook's")

    def test_requests_are_served_by_routes_py(self):
        self.hermes.push_on()
        self.assertEqual(self.post("/push/register", Request(encode(REGISTRATION))),
                         (200, {"schema_version": 1, "push": "on", "registered": True, "pass": "missing"}))
        self.assertEqual(self.post("/push/status", Request(encode({"device_id": DEVICE}))),
                         (200, {"schema_version": 1, "push": "on", "registered": True, "pass": "missing"}))
        self.assertEqual(self.post("/push/unregister", Request(encode({"device_id": DEVICE}))),
                         (200, {"schema_version": 1, "push": "on", "registered": False, "pass": "missing"}))
        self.assertEqual(self.post("/push/status", Request(encode({"device_id": DEVICE}), admitted=False)),
                         (401, {"detail": "Unauthorized"}))

    def test_a_body_over_the_limit_is_not_read_past_it(self):
        limit = self.push.bundled().limits.max_route_body_bytes
        big = b"{" + b" " * (limit * 4) + b"}"
        request = Request(big, headers={"content-length": ""})
        self.assertEqual(self.post("/push/status", request), (400, {"detail": "invalid"}))
        self.assertLessEqual(request.read, limit + 512)
        declared = Request(big)
        self.assertEqual(self.post("/push/status", declared), (400, {"detail": "invalid"}))
        self.assertEqual(declared.read, 0, "a declared length over the limit is refused before reading")

    def test_a_folder_that_will_not_load_is_unavailable(self):
        self.api.PACKAGE = "_hervi_push_routes_broken"
        self.api.PLUGIN_DIR = PLUGIN / "contract"  # no __init__.py there
        self.assertEqual(self.post("/push/status", Request(encode({"device_id": DEVICE}))),
                         (500, {"detail": "unavailable"}))
        self.assertNotIn("_hervi_push_routes_broken", sys.modules)


if __name__ == "__main__":
    unittest.main()
