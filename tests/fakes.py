"""Public Hermes plugin interfaces, an isolated profile, and a scripted client."""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import sys
import tempfile
import types
from pathlib import Path
from typing import Any, Callable, Optional

SID = "a1b2c3d4"
_PUSH = json.loads((Path(__file__).resolve().parents[1] / "contract" / "push.json").read_text(encoding="utf-8"))
#: The push contract's vector keys and example tokens (the phones the tests register).
PUSH_KEY, PUSH_KEY_2 = _PUSH["vectors"][0]["key"], _PUSH["vectors"][3]["key"]
PUSH_TOKEN, PUSH_TOKEN_2 = _PUSH["examples"][0]["notify"]["token"], _PUSH["examples"][1]["notify"]["token"]
PASS_VECTOR = _PUSH["pass"]["vectors"]


def make_pass(token: str = PUSH_TOKEN, exp: int = 1_815_552_000, environment: int = 1, iat: int = 1_800_000_000,
              length: int = 143, version: int = 1) -> str:
    """A pass in the contract's layout (the HMAC is a stand-in: the plugin never checks it, the relay does)."""
    raw = (bytes([version]) + bytes.fromhex(PASS_VECTOR["secret_id"]) + bytes([environment]) +
           iat.to_bytes(4, "big") + exp.to_bytes(4, "big") + hashlib.sha256(token.encode("ascii")).digest() +
           bytes.fromhex(PASS_VECTOR["public_key"]) + b"\x07" * 32)
    raw = (raw + b"\x00" * length)[:length]
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


AGENT_SESSION_ID = "20261112_090000_aaaaaa"
ROOT_ID = "20261112_083416_19ab39"
CLIENT = {"name": "hervi", "kind": "mobile"}


def profile(**settings):
    return {"plugins": {"enabled": ["hervi"], "entries": {"hervi": {"settings": {"phone_tools": True, **settings}}}},
            "platform_toolsets": {"cli": ["clarify", "memory", "hervi_phone"]}}


class PluginClientRequestError(Exception):
    def __init__(self, message, reason="failed"):
        super().__init__(message)
        self.reason = reason


class FakePluginState:
    """`hermes_cli.plugins_state.PluginState`: atomic-enough JSON key/value state in `<home>/plugin-data/<id>`."""

    home: Path = Path(".")
    calls: list = []

    def __init__(self, plugin_id, data_namespace="", /):
        type(self).calls.append((plugin_id, data_namespace))
        self._id = plugin_id

    @property
    def data_dir(self) -> Path:
        return type(self).home / "plugin-data" / f"agent-plugin-{self._id}"

    @property
    def path(self) -> Path:
        return self.data_dir / "state.json"

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError as exc:
            raise RuntimeError(f"Cannot parse plugin state {self.path}: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"Cannot parse plugin state {self.path}: root must be an object")
        return data

    def get(self, key, default=None):
        return self._read().get(key, default)

    def set(self, key, value):
        data = self._read()
        data[key] = value
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


class Request:
    def __init__(self, number: int, method: str, sid: str, params: dict, timeout: Optional[float]):
        self.id = f"srq-{number:012x}"
        self.method, self.sid, self.params, self.timeout = method, sid, dict(params), timeout


class FakeHermes:
    """Installs the fakes on `install()`; `uninstall()` puts `sys.modules` back as it was."""

    MODULES = ("gateway", "gateway.session_context", "hermes_cli", "hermes_cli.config", "hermes_cli.plugin_rpc",
               "hermes_cli.version_info", "hermes_cli.plugin_session", "hermes_cli.plugins_state",
               "tui_gateway", "tui_gateway.contracts", "tui_gateway.contracts.registry")

    def __init__(self):
        self.clock = FakeClock()
        self.server_requests_table: dict = {}
        self.source = "gui"
        self.creator, self.submitter = dict(CLIENT), dict(CLIENT)
        self.viewers = [dict(CLIENT)]
        self.delegated, self.fork, self.origin = False, "", None
        self.home: Optional[Path] = None
        self.session_env = {"HERMES_SESSION_PLATFORM": "local", "HERMES_SESSION_CHAT_ID": SID,
                            "HERMES_SESSION_ID": AGENT_SESSION_ID}
        self.config = profile()
        self.sent: list = []
        #: `responder(request) -> (answer, seconds waited)`; the default never answers and waits out the deadline.
        self.responder: Callable[[Request], tuple] = lambda request: (None, request.timeout or 0)
        self.send_error: Optional[BaseException] = None
        self._saved: dict = {}
        self.modules: dict = {}

    # -- installing -------------------------------------------------------------------------------------------

    def install(self, *, without: tuple = ()) -> "FakeHermes":
        """Puts the fakes in `sys.modules`; module names in `without` are left out (an older Hermes)."""
        for name in self.MODULES:
            self._saved[name] = sys.modules.get(name)
        self.home = Path(tempfile.mkdtemp(prefix="hervi-fake-home-"))
        FakePluginState.home = self.home
        FakePluginState.calls = []
        self.modules = self._build()
        for name in self.MODULES:
            sys.modules.pop(name, None)
        for name, module in self.modules.items():
            if name in without:
                sys.modules[name] = None  # importing it fails, even where a real Hermes is importable
            else:
                sys.modules[name] = module
        return self

    def uninstall(self) -> None:
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        self._saved = {}
        if self.home is not None:
            shutil.rmtree(self.home, ignore_errors=True)
            self.home = None

    def __enter__(self) -> "FakeHermes":
        return self.install()

    def __exit__(self, *exc: Any) -> None:
        self.uninstall()

    def _build(self) -> dict:
        modules = {name: types.ModuleType(name) for name in self.MODULES}
        for package in ("gateway", "hermes_cli", "tui_gateway", "tui_gateway.contracts"):
            modules[package].__path__ = []
        # A sentinel for old hosts. No production code needs this module.
        registry = modules["tui_gateway.contracts.registry"]
        registry.SERVER_REQUESTS = self.server_requests_table
        registry.server_request = lambda name, **kw: self.server_requests_table.update({name: kw})
        modules["gateway.session_context"].get_session_env = self.session_env.get
        modules["hermes_cli.config"].load_config_readonly = lambda: self.config
        modules["hermes_cli.version_info"].hermes_user_agent = lambda: "hermes-cli/1.0.4"
        modules["hermes_cli.plugins_state"].PluginState = FakePluginState
        modules["hermes_cli.plugin_rpc"].PluginClientRequestError = PluginClientRequestError
        self.session = modules["hermes_cli.plugin_session"]
        self.session.session_source = lambda: self.source
        self.session.session_client = lambda: self.creator
        self.session.turn_client = lambda: self.submitter
        self.session.turn_origin = lambda: self.origin
        self.session.in_delegated_child = lambda: self.delegated
        self.session.fork_origin = lambda: self.fork
        self.session.session_viewers = lambda: self.viewers
        return modules

    def request_client(self, session_id, name, payload=None, *, timeout=60):
        if self.send_error:
            raise self.send_error
        request = Request(len(self.sent), name, session_id, payload, timeout)
        self.sent.append(request)
        answer, waited = self.responder(request)
        self.clock.now += waited
        if answer is None:
            raise PluginClientRequestError("no viewer answered", "unanswered")
        return answer

    def push_on(self, relay: Optional[str] = None, **settings: Any) -> None:
        """Turns the profile's push switch on (and points it at `relay`)."""
        entry = self.config.setdefault("plugins", {}).setdefault("entries", {}).setdefault("hervi", {})
        values = entry.setdefault("settings", {})
        values["push"] = True
        if relay is not None:
            values["push_relay"] = relay
        values.update(settings)

    # -- scripting answers ------------------------------------------------------------------------------------

    def answer_with(self, build: Callable[[Request], Any], waited: float = 4.0) -> None:
        """Answer each request with `build(request)` after `waited` seconds."""
        self.responder = lambda request: (build(request), waited)

    def settle_early(self, waited: float = 0.2) -> None:
        """Settle each request with nothing, early (an error frame or a cancel)."""
        self.responder = lambda request: (None, waited)


class RecordingContext:
    """A `PluginContext` stand-in: records registrations, refuses a second prompt section as Hermes does."""

    def __init__(self, settings: Optional[dict] = None, hermes=None):
        self.request_client = hermes.request_client if hermes else self.unexpected_request
        self.rpcs = {}
        self.settings = dict(settings or {})
        self.tools: dict = {}
        self.sections: dict = {}
        self.commands: dict = {}
        self.hooks: dict = {}
        self.calls: list = []
        self.fail_tool: Optional[str] = None
        self.fail_hook: Optional[str] = None

    def unexpected_request(self, *args, **kwargs):
        raise AssertionError("unexpected request")

    def register_rpc(self, name, handler):
        self.rpcs[name] = handler

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False, default_platforms=()):
        self.calls.append(("register_tool", name))
        if name == self.fail_tool:
            raise ValueError(f"{name} collides")
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, "check_fn": check_fn,
                            "default_platforms": default_platforms, "is_async": is_async, "description": description, "emoji": emoji, "override": override}

    def register_system_prompt_section(self, id, content, *, position="after_memory", max_chars=4000):
        self.calls.append(("register_system_prompt_section", id))
        if id in self.sections:
            raise ValueError(f"system prompt section {id!r} is already registered by plugin 'hervi'")
        self.sections[id] = {"content": content, "position": position, "max_chars": max_chars}

    def register_cli_command(self, name, help, setup_fn, handler_fn=None, description=""):
        self.calls.append(("register_cli_command", name))
        self.commands[name] = {"help": help, "setup_fn": setup_fn, "handler_fn": handler_fn,
                               "description": description}

    def register_hook(self, hook_name, callback):
        self.calls.append(("register_hook", hook_name))
        if hook_name == self.fail_hook:
            raise ValueError(f"{hook_name} refused")
        self.hooks.setdefault(hook_name, []).append(callback)

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def handler(self, name: str) -> Callable[..., str]:
        return self.tools[name]["handler"]

    def fire(self, hook_name: str, **kwargs: Any) -> None:
        """Calls every callback registered for `hook_name`, as Hermes's invoke_hook does."""
        for callback in self.hooks.get(hook_name, []):
            callback(**kwargs)


class FakeWorker:
    """Stands in for relay.Worker: records what would be queued (and the context it would run under)."""

    def __init__(self, accept: bool = True):
        self.accept = accept
        self.jobs: list = []
        self.contexts: list = []

    def enqueue(self, job, context=None) -> bool:
        if not self.accept:
            return False
        self.jobs.append(job)
        self.contexts.append(context)
        return True
