"""The base class every plugin test uses: a fresh import of the plugin (as Hermes imports it) over fake internals."""

from __future__ import annotations

import json
import logging
import unittest
from typing import Any, Optional

try:
    from . import _load, fakes
except ImportError:  # run with -s plugin/tests and no top-level directory
    import _load  # type: ignore[no-redef]
    import fakes  # type: ignore[no-redef]

PLUGIN = _load.PLUGIN
REPO = _load.REPO
SID = fakes.SID


class CapturingHandler(logging.Handler):
    """Every record any logger emits, formatted as it would be written."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list = []
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    @property
    def text(self) -> str:
        return "\n".join(self.format(record) for record in self.records)


class PluginTest(unittest.TestCase):
    """`self.plugin` (the package), `self.hermes` (the fakes, installed), `self.ctx`, `self.logs`, and
    `self.worker` (a `FakeWorker` in place of the relay worker: nothing is sent unless a test sends it)."""

    dashboard = True
    without: tuple = ()

    def setUp(self) -> None:
        self.hermes = fakes.FakeHermes(dashboard=self.dashboard)
        self.hermes.install(without=self.without)
        self.addCleanup(self.hermes.uninstall)
        self.plugin = _load.load_plugin()
        self.addCleanup(_load.evict)
        self.plugin.bridge.monotonic = self.hermes.clock
        self.worker = fakes.FakeWorker()
        self.plugin.relay.WORKER = self.worker
        self.contract = self.plugin.load_contract()
        self.ctx = fakes.RecordingContext()
        self.logs = CapturingHandler()
        root = logging.getLogger()
        root.addHandler(self.logs)
        previous = root.level
        root.setLevel(logging.DEBUG)
        self.addCleanup(lambda: (root.removeHandler(self.logs), root.setLevel(previous)))

    def register(self, ctx: Optional[Any] = None) -> Any:
        ctx = ctx or self.ctx
        self.plugin.register(ctx)
        return ctx

    def call(self, tool: str, arguments: Optional[dict] = None, ctx: Optional[Any] = None, **kwargs: Any) -> dict:
        """Calls the registered handler for `tool` and parses what it returns to the model."""
        ctx = ctx or self.ctx
        if tool not in ctx.tools:
            self.register(ctx)
        text = ctx.handler(tool)(arguments if arguments is not None else {}, **kwargs)
        self.assertIsInstance(text, str)
        return json.loads(text)

    def example(self, tool: str, name: str) -> dict:
        for tool_name, example in self.examples():
            if tool_name == tool and example["name"] == name:
                return example
        raise KeyError(f"{tool} example {name!r}")

    def examples(self):
        """`(tool name, example)` for every example in the contract."""
        for entry in self.contract.data["tools"]:
            for example in entry["examples"]:
                yield entry["name"], example
