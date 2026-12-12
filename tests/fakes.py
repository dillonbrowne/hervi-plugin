"""Fakes of the Hermes internals the plugin touches, installed into `sys.modules` for one test.

`FakeHermes` stands in for:

- `tui_gateway.contracts.registry` (`SERVER_REQUESTS`, `server_request` that refuses a second declaration with
  RuntimeError as `_declare` does, `validate_params` that reports unknown keys only), `.base` (`Result`,
  `JsonValue`) and `.server_requests` (`ServerRequestParams` with `session_id`);
- `tui_gateway.server_requests` (`send` checks the method is declared and the params' keys, records the request,
  and answers through a scripted `responder`; `resolve_response`, `open_requests`);
- `tui_gateway.server` (`_sessions`, whose chat has an `agent` with `session_id` and `_conversation_root_id()`,
  and `_session_answering_clients` reading `answering`), present only when `dashboard=True`;
- `gateway.session_context.get_session_env` (reads `session_env`);
- `hermes_cli.config.load_config_readonly` (returns `config`), `hermes_cli.plugins_manifest.running_hermes_version`;
- `hermes_cli.plugins_state.PluginState` (a real JSON file per plugin id under a temporary home, positional
  arguments only, as the plugin must call it), `hermes_cli.plugin_host_http_auth.admitted_for_sensitive_route`
  (reads `admit`, or the request's own `admitted`);
- `agent.deadline.resolve_timeout` (reads `config["timeouts"]`, as Hermes does).

Time is a `FakeClock`: `send` advances it by the scripted wait, so timeouts need no sleeping.
"""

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


#: The chat's top-level agent: its session id and its lineage root (a contract vector's chat id).
AGENT_SESSION_ID = "20261112_090000_aaaaaa"
ROOT_ID = "20261112_083416_19ab39"


class FakeAgent:
    """The parts of an AIAgent the plugin reads."""

    def __init__(self, session_id: str = AGENT_SESSION_ID, root: Optional[str] = ROOT_ID,
                 error: Optional[BaseException] = None):
        self.session_id, self.root, self.error = session_id, root, error

    def _conversation_root_id(self):
        if self.error is not None:
            raise self.error
        return self.root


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


class Params:
    model_config = {"extra": "forbid", "populate_by_name": True}


class Result:
    model_config = {"extra": "forbid"}


class ServerRequestParams(Params):
    session_id: str


def declared_fields(cls: type) -> set:
    names = set()
    for klass in cls.__mro__:
        names |= set(getattr(klass, "__annotations__", {}))
    return names


class Request:
    def __init__(self, number: int, method: str, sid: str, params: dict, timeout: Optional[float]):
        self.id = f"srq-{number:012x}"
        self.method, self.sid, self.params, self.timeout = method, sid, dict(params), timeout


class FakeHermes:
    """Installs the fakes on `install()`; `uninstall()` puts `sys.modules` back as it was."""

    MODULES = ("tui_gateway", "tui_gateway.contracts", "tui_gateway.contracts.registry", "tui_gateway.contracts.base",
               "tui_gateway.contracts.server_requests", "tui_gateway.server_requests", "tui_gateway.server",
               "tui_gateway.session_transports", "gateway", "gateway.session_context", "hermes_cli",
               "hermes_cli.config", "hermes_cli.plugins_manifest", "hermes_cli.plugins_state",
               "hermes_cli.plugin_host_http_auth", "agent", "agent.deadline", "agent.tool_executor")

    def __init__(self, *, dashboard: bool = True, version: str = "0.22.5"):
        self.dashboard = dashboard
        self.version = version
        self.clock = FakeClock()
        self.server_requests_table: dict = {}
        self.agent = FakeAgent()
        self.sessions: dict = {SID: {"source": "hervi", "session_key": "key-1", "agent": self.agent}}
        #: `_session_answering_clients(sid)`: the clients attached to each chat that answer server requests.
        self.answering: dict = {}
        #: `admitted_for_sensitive_route`: None asks the request (`request.admitted`).
        self.admit: Optional[bool] = None
        self.home: Optional[Path] = None
        self.session_env: dict = {"HERMES_UI_SESSION_ID": SID, "HERMES_SESSION_SOURCE": "hervi"}
        self.config: dict = {"plugins": {"enabled": ["hervi"]},
                             "platform_toolsets": {"cli": ["clarify", "memory", "hervi_phone"]}}
        self.sent: list = []
        #: `responder(request) -> (answer, seconds waited)`; the default never answers and waits out the deadline.
        self.responder: Callable[[Request], tuple] = lambda request: (None, request.timeout or 0)
        self.declare_race = False
        self.declare_error: Optional[BaseException] = None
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
            elif name != "tui_gateway.server" or self.dashboard:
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

    def set_dashboard(self, present: bool) -> None:
        if present:
            sys.modules["tui_gateway.server"] = self.modules["tui_gateway.server"]
        else:
            sys.modules.pop("tui_gateway.server", None)

    # -- the fake modules -------------------------------------------------------------------------------------

    def _build(self) -> dict:
        fake = self

        def package(name: str) -> types.ModuleType:
            module = types.ModuleType(name)
            module.__path__ = []  # type: ignore[attr-defined]
            return module

        tui_gateway, contracts, gateway, hermes_cli, agent = (package(n) for n in (
            "tui_gateway", "tui_gateway.contracts", "gateway", "hermes_cli", "agent"))

        base = types.ModuleType("tui_gateway.contracts.base")
        base.Params, base.Result, base.JsonValue = Params, Result, Any

        contract_server_requests = types.ModuleType("tui_gateway.contracts.server_requests")
        contract_server_requests.ServerRequestParams = ServerRequestParams

        registry = types.ModuleType("tui_gateway.contracts.registry")
        registry.SERVER_REQUESTS = self.server_requests_table

        class ServerRequestContract:
            def __init__(self, name, params, result, doc=""):
                self.name, self.params, self.result, self.doc = name, params, result, doc

        def server_request(name, *, params, result, doc=""):
            if fake.declare_error is not None:
                raise fake.declare_error
            if fake.declare_race:  # another profile home declared it between the check and this call
                fake.server_requests_table[name] = ServerRequestContract(name, params, result, "other home")
            if name in fake.server_requests_table:
                raise RuntimeError(f"contract declared twice: {name}")
            entry = ServerRequestContract(name, params, result, doc)
            fake.server_requests_table[name] = entry
            return entry

        def validate_params(contract, params):
            unknown = sorted(set(params) - declared_fields(contract.params))
            if unknown:
                return None, f"invalid params for {contract.name}: {unknown[0]}: Extra inputs are not permitted"
            return params, None

        registry.ServerRequestContract = ServerRequestContract
        registry.server_request = server_request
        registry.validate_params = validate_params

        server_requests = types.ModuleType("tui_gateway.server_requests")

        def send(method, sid, params, *, timeout, qids=None):
            if method not in fake.server_requests_table:
                raise RuntimeError(f"server request {method!r} has no contract in tui_gateway/contracts")
            _, problem = validate_params(fake.server_requests_table[method], {"session_id": sid, **params})
            if problem is not None:
                raise ValueError(problem)
            request = Request(len(fake.sent) + 1, method, sid, params, timeout)
            fake.sent.append(request)
            if fake.send_error is not None:
                raise fake.send_error
            answer, waited = fake.responder(request)
            fake.clock.now += waited
            return answer

        server_requests.send = send
        server_requests.resolve_response = lambda frame, transport=None: False
        server_requests.open_requests = lambda sid: [
            {"id": r.id, "method": r.method, "params": {"session_id": r.sid, **r.params}} for r in fake.sent]

        def answering_clients(sid):
            return list(fake.answering.get(sid, ()))

        session_transports = types.ModuleType("tui_gateway.session_transports")
        session_transports._session_answering_clients = answering_clients

        server = types.ModuleType("tui_gateway.server")
        server._sessions = self.sessions
        server._session_answering_clients = answering_clients

        session_context = types.ModuleType("gateway.session_context")
        session_context.get_session_env = lambda name, default="": fake.session_env.get(name, default)

        config = types.ModuleType("hermes_cli.config")
        config.load_config_readonly = lambda: fake.config

        manifest = types.ModuleType("hermes_cli.plugins_manifest")
        manifest.running_hermes_version = lambda: fake.version

        plugins_state = types.ModuleType("hermes_cli.plugins_state")
        plugins_state.PluginState = FakePluginState

        http_auth = types.ModuleType("hermes_cli.plugin_host_http_auth")

        def admitted_for_sensitive_route(request):
            if fake.admit is not None:
                return fake.admit
            return getattr(request, "admitted", False) is True

        http_auth.admitted_for_sensitive_route = admitted_for_sensitive_route

        deadline = types.ModuleType("agent.deadline")

        def resolve_timeout(key, *, default, env_var=None):
            section = fake.config.get("timeouts") or {}
            value = section
            for part in key.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            raw = value if value is not None else default
            if raw is None or float(raw) <= 0:
                return None
            return float(raw)

        deadline.resolve_timeout = resolve_timeout

        tool_executor = types.ModuleType("agent.tool_executor")

        return {"tui_gateway": tui_gateway, "tui_gateway.contracts": contracts,
                "tui_gateway.contracts.registry": registry, "tui_gateway.contracts.base": base,
                "tui_gateway.contracts.server_requests": contract_server_requests,
                "tui_gateway.server_requests": server_requests, "tui_gateway.server": server,
                "tui_gateway.session_transports": session_transports,
                "gateway": gateway, "gateway.session_context": session_context,
                "hermes_cli": hermes_cli, "hermes_cli.config": config, "hermes_cli.plugins_manifest": manifest,
                "hermes_cli.plugins_state": plugins_state, "hermes_cli.plugin_host_http_auth": http_auth,
                "agent": agent, "agent.deadline": deadline, "agent.tool_executor": tool_executor}

    # -- push -------------------------------------------------------------------------------------------------

    def push_on(self, relay: Optional[str] = None, **settings: Any) -> None:
        """Turns the profile's push switch on (and points it at `relay`)."""
        entry = self.config.setdefault("plugins", {}).setdefault("entries", {}).setdefault("hervi", {})
        values = entry.setdefault("settings", {})
        values["push"] = True
        if relay is not None:
            values["push_relay"] = relay
        values.update(settings)

    def attach(self, sid: str = SID, clients: int = 1) -> None:
        """`clients` answering clients attached to `sid` (0 detaches them)."""
        self.answering[sid] = [object() for _ in range(clients)]

    # -- scripting answers ------------------------------------------------------------------------------------

    def answer_with(self, build: Callable[[Request], Any], waited: float = 4.0) -> None:
        """Answer each request with `build(request)` after `waited` seconds."""
        self.responder = lambda request: (build(request), waited)

    def settle_early(self, waited: float = 0.2) -> None:
        """Settle each request with nothing, early (an error frame or a cancel)."""
        self.responder = lambda request: (None, waited)


class RecordingContext:
    """A `PluginContext` stand-in: records registrations, refuses a second prompt section as Hermes does."""

    def __init__(self, settings: Optional[dict] = None):
        self.settings = dict(settings or {})
        self.tools: dict = {}
        self.sections: dict = {}
        self.commands: dict = {}
        self.hooks: dict = {}
        self.calls: list = []
        self.fail_tool: Optional[str] = None
        self.fail_hook: Optional[str] = None

    def register_tool(self, name, toolset, schema, handler, check_fn=None, requires_env=None, is_async=False,
                      description="", emoji="", override=False):
        self.calls.append(("register_tool", name))
        if name == self.fail_tool:
            raise ValueError(f"{name} collides")
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, "check_fn": check_fn,
                            "is_async": is_async, "description": description, "emoji": emoji, "override": override}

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
