"""The phone tools contract, as the plugin reads it: `contract/phone-tools.json` (a byte-identical copy of the
repository's `contract/phone-tools.json`, checked by `Tools/contract-check/phone_tools.py`).

The contract fixes the tools the model sees, the `hervi.phone_tool` request the plugin sends, the answers the Hervi
app sends back, and what the plugin returns to the model for each answer (`model_results`). This module loads it,
checks the parts the plugin relies on, and builds the model-facing tool schemas (every `x-*` annotation stripped).

Standard library only; nothing here touches Hermes.
"""

from __future__ import annotations

import copy
import datetime
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

#: The bundled contract (the plugin installs from `plugin/` alone, so it carries its own copy).
CONTRACT_PATH = Path(__file__).resolve().parent / "contract" / "phone-tools.json"
CONTRACT_NAME = "hervi.phone-tools"
METHOD = "hervi.phone_tool"
SCHEMA_VERSION = 1

#: The plugin's own outcomes, each mapped to a model error by `model_results.errors[*].from`.
PLUGIN_SOURCES = ("plugin:timeout", "plugin:settled_early", "plugin:not_a_hervi_chat", "plugin:invalid_arguments",
                  "plugin:malformed_answer", "plugin:exception")
#: Formats whose values hold a calendar date that must exist.
DATED_FORMATS = ("day", "date", "local_datetime", "date_or_local_datetime")
_DATE = re.compile(r"^([0-9]{4})-([0-9]{2})-([0-9]{2})")


class ContractError(ValueError):
    """The bundled contract is missing, unreadable or not one this plugin speaks."""


@dataclass(frozen=True)
class Tool:
    """One phone tool: what the model sees and what the phone answers."""

    name: str
    family: str
    copy_key: str
    writes: bool
    description: str
    #: The argument schema, annotations (`x-format`, `x-default`) included.
    arguments: Mapping[str, Any]
    #: The result schema of an `ok` answer, `x-shape` references included.
    result: Mapping[str, Any]

    def model_schema(self) -> dict:
        """The schema `ctx.register_tool` takes: `{name, description, parameters}`, with no `x-*` keys."""
        return {"name": self.name, "description": self.description,
                "parameters": strip_annotations(self.arguments)}

    @property
    def argument_names(self) -> tuple:
        return tuple((self.arguments.get("properties") or {}).keys())


@dataclass(frozen=True)
class ModelError:
    """One model-facing error: a fixed message and the answer keys it carries (`model_results.errors`)."""

    code: str
    message: str
    keys: tuple
    sources: tuple


class Contract:
    """The loaded, checked contract."""

    def __init__(self, data: Mapping[str, Any]):
        if not isinstance(data, Mapping) or data.get("contract") != CONTRACT_NAME:
            raise ContractError(f"not the {CONTRACT_NAME} contract")
        if data.get("method") != METHOD or data.get("schema_version") != SCHEMA_VERSION:
            raise ContractError(f"for {data.get('method')!r} version {data.get('schema_version')!r}, "
                                f"not {METHOD!r} version {SCHEMA_VERSION}")
        self.data = data
        self.method: str = METHOD
        self.schema_version: int = SCHEMA_VERSION
        self.toolset: str = _text(data, "toolset")
        limits = data.get("limits") if isinstance(data.get("limits"), Mapping) else {}
        self.timeout_s: int = _count(data.get("timeout_s"), "timeout_s")
        self.min_timeout_s: int = _count(limits.get("min_timeout_s"), "limits.min_timeout_s")
        self.write_guard_s: int = _count(limits.get("write_guard_s"), "limits.write_guard_s")
        self.max_answer_bytes: int = _count(limits.get("max_answer_bytes"), "limits.max_answer_bytes")
        self.max_list_items: int = _count(limits.get("max_list_items"), "limits.max_list_items")
        if not 1 <= self.min_timeout_s <= self.timeout_s:
            raise ContractError("timeout_s is below limits.min_timeout_s")

        self.formats: dict = {}
        for name, spec in (data.get("formats") or {}).items():
            try:
                self.formats[name] = re.compile(spec["pattern"])
            except (TypeError, KeyError, re.error) as error:
                raise ContractError(f"formats.{name} has no usable pattern") from error
        self.shapes: Mapping = data.get("shapes") if isinstance(data.get("shapes"), Mapping) else {}

        answer = data.get("answer") if isinstance(data.get("answer"), Mapping) else {}
        self.failure_reasons: tuple = tuple(answer.get("failure_reasons") or ())
        self.permissions: tuple = tuple(answer.get("permissions") or ())

        model = data.get("model_results") if isinstance(data.get("model_results"), Mapping) else {}
        self.error_schema: Mapping = model.get("error_schema") if isinstance(model.get("error_schema"), Mapping) else {}
        self.errors: dict = {}
        self.sources: dict = {}
        for code, spec in (model.get("errors") or {}).items():
            if not isinstance(spec, Mapping) or not isinstance(spec.get("message"), str):
                raise ContractError(f"model_results.errors.{code} has no message")
            error = ModelError(code, spec["message"], tuple(spec.get("keys") or ()), tuple(spec.get("from") or ()))
            self.errors[code] = error
            for source in error.sources:
                self.sources[source] = code
        needed = [*PLUGIN_SOURCES, "phone:declined"]
        missing = [source for source in needed if source not in self.sources]
        if missing:
            raise ContractError(f"model_results maps no error for {', '.join(missing)}")

        tools = data.get("tools")
        if not isinstance(tools, list) or not tools:
            raise ContractError("lists no tools")
        self.tools: tuple = tuple(_tool(entry) for entry in tools)
        self._by_name = {tool.name: tool for tool in self.tools}
        if len(self._by_name) != len(self.tools):
            raise ContractError("lists a tool twice")

    def tool(self, name: str) -> Optional[Tool]:
        return self._by_name.get(name)

    @property
    def tool_names(self) -> tuple:
        return tuple(tool.name for tool in self.tools)

    def resolve(self, schema: Any) -> Mapping:
        """`schema`, or the shape an `x-shape` reference names."""
        if isinstance(schema, Mapping) and "x-shape" in schema:
            shape = self.shapes.get(schema["x-shape"])
            return shape if isinstance(shape, Mapping) else {}
        return schema if isinstance(schema, Mapping) else {}

    def format_ok(self, name: str, value: str) -> bool:
        """Whether `value` is in format `name`: the contract's pattern, and a real date where it holds one."""
        pattern = self.formats.get(name)
        if pattern is None or not isinstance(value, str) or not pattern.fullmatch(value):
            return False
        date = _DATE.match(value)
        if date and name in DATED_FORMATS:
            try:
                datetime.date(int(date.group(1)), int(date.group(2)), int(date.group(3)))
            except ValueError:
                return False
        return True

    def error_for(self, source: str) -> Optional[ModelError]:
        code = self.sources.get(source)
        return self.errors.get(code) if code else None


def load(path: Optional[Path] = None) -> Contract:
    """The contract at `path` (the bundled one by default), loaded and checked."""
    path = Path(path) if path is not None else CONTRACT_PATH
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as error:
        raise ContractError(f"can't read {path.name}: {type(error).__name__}") from error
    try:
        return Contract(data)
    except ContractError as error:
        raise ContractError(f"{path.name}: {error}") from None


def strip_annotations(schema: Any) -> Any:
    """A deep copy of `schema` without the contract's `x-*` annotations (models never see them)."""
    if isinstance(schema, Mapping):
        return {key: strip_annotations(value) for key, value in schema.items() if not str(key).startswith("x-")}
    if isinstance(schema, list):
        return [strip_annotations(item) for item in schema]
    return copy.deepcopy(schema)


def _tool(entry: Any) -> Tool:
    if not isinstance(entry, Mapping):
        raise ContractError("lists a tool that isn't an object")
    name = entry.get("name")
    arguments, result = entry.get("arguments"), entry.get("result")
    if not isinstance(name, str) or not isinstance(arguments, Mapping) or not isinstance(result, Mapping):
        raise ContractError(f"tool {name!r} needs a name, arguments and a result")
    if arguments.get("type") != "object" or not isinstance(arguments.get("properties"), Mapping):
        raise ContractError(f"tool {name}'s arguments are not an object schema")
    return Tool(name=name, family=str(entry.get("family") or ""), copy_key=str(entry.get("copy_key") or ""),
                writes=bool(entry.get("writes")), description=str(entry.get("description") or ""),
                arguments=arguments, result=result)


def _text(data: Mapping, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value:
        raise ContractError(f"has no {key}")
    return value


def _count(value: Any, key: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ContractError(f"{key} is not a count")
    return value
