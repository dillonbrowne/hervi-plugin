"""What the plugin returns to the model: the contract's `model_results`, built from the phone's answer.

- `ok`: `{"ok": true, ...the tool's result keys, "phone": {now, time_zone, utc_offset}}`. Result keys the tool's
  result schema doesn't name are dropped (so notes, attendees or URLs never reach the model even from a buggy app
  build), lists stop at their `maxItems`, and text at its `maxLength`.
- Otherwise `{"ok": false, "error": <code>, "message": <the contract's fixed message>, ...keys}`, where the code
  comes from the contract's `from` lists: `phone:declined`, `phone:failed:<reason>[:<permission>]`, or one of the
  plugin's own outcomes (`plugin:timeout`, `plugin:settled_early`, ...). Extra keys are the ones the error lists,
  copied from the answer only when they fit `model_results.error_schema`.

Standard library only.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional, Tuple

from .contract import Contract, Tool

TIMEOUT = "plugin:timeout"
SETTLED_EARLY = "plugin:settled_early"
NOT_A_HERVI_CHAT = "plugin:not_a_hervi_chat"
INVALID_ARGUMENTS = "plugin:invalid_arguments"
MALFORMED_ANSWER = "plugin:malformed_answer"
EXCEPTION = "plugin:exception"
HEALTH_OFF = "plugin:health_off"
STATUSES = ("ok", "declined", "failed")


def error(contract: Contract, source: str, answer: Optional[Mapping] = None, **extra: Any) -> dict:
    """The model error for `source`, with the keys it lists taken from `answer` (or `extra`) when valid."""
    spec = contract.error_for(source) or contract.error_for(EXCEPTION)
    result = {"ok": False, "error": spec.code, "message": spec.message}
    values = {**(answer or {}), **extra}
    properties = contract.error_schema.get("properties") or {}
    for key in spec.keys:
        if key in values and _fits(contract, properties.get(key) or {}, values[key]):
            result[key] = values[key]
    return result


def from_answer(contract: Contract, tool: Tool, answer: Any, call_id: str) -> Tuple[dict, str]:
    """`(model_result, outcome)` for the phone's answer; `outcome` is a short label for the log (no values)."""
    if not isinstance(answer, Mapping):
        return error(contract, MALFORMED_ANSWER), "malformed: not an object"
    status = answer.get("status")
    schema = answer.get("schema")
    if status not in STATUSES:
        return error(contract, MALFORMED_ANSWER), "malformed: unknown status"
    if isinstance(schema, bool) or not isinstance(schema, int) or schema < 1:
        return error(contract, MALFORMED_ANSWER), "malformed: no schema"
    answered_id = answer.get("call_id")
    if answered_id != call_id and not (status == "failed" and answered_id is None):
        return error(contract, MALFORMED_ANSWER), "malformed: another call's answer"
    if status == "declined":
        return error(contract, "phone:declined"), "declined"
    if status == "failed":
        reason = answer.get("reason")
        if not isinstance(reason, str) or reason not in contract.failure_reasons:
            return error(contract, MALFORMED_ANSWER), "malformed: unknown reason"
        specific = f"phone:failed:{reason}:{answer.get('permission')}"
        source = specific if contract.error_for(specific) else f"phone:failed:{reason}"
        if contract.error_for(source) is None:
            return error(contract, MALFORMED_ANSWER), f"malformed: unmapped reason {reason}"
        return error(contract, source, answer), f"failed: {reason}"
    result, phone = answer.get("result"), answer.get("phone")
    if not isinstance(result, Mapping) or not isinstance(phone, Mapping):
        return error(contract, MALFORMED_ANSWER), "malformed: ok without result or phone"
    trimmed = prune(contract, tool.result, result)
    trimmed.pop("ok", None)
    trimmed.pop("phone", None)
    return {"ok": True, **trimmed, "phone": prune(contract, {"x-shape": "phone_context"}, phone)}, "ok"


def render(result: Mapping) -> str:
    """The JSON text a tool handler returns."""
    return json.dumps(result, ensure_ascii=False)


def prune(contract: Contract, schema: Any, value: Any) -> Any:
    """`value` with object keys the schema doesn't name dropped, lists cut at `maxItems` and text at
    `maxLength`. Values of the wrong type pass through as they are (the phone's checks own the types)."""
    schema = contract.resolve(schema)
    kind = schema.get("type")
    if kind == "object" and isinstance(value, Mapping):
        properties = schema.get("properties") or {}
        return {key: prune(contract, properties[key], item) for key, item in value.items() if key in properties}
    if kind == "array" and isinstance(value, list):
        limit = schema.get("maxItems")
        items = value[:limit] if isinstance(limit, int) else value
        return [prune(contract, schema.get("items") or {}, item) for item in items]
    if kind == "string" and isinstance(value, str) and isinstance(schema.get("maxLength"), int):
        return value[:schema["maxLength"]]
    return value


def _fits(contract: Contract, schema: Mapping, value: Any) -> bool:
    """Whether `value` fits `schema` (the error schema's extra keys: strings, enums, a list of candidates)."""
    schema = contract.resolve(schema)
    kind = schema.get("type")
    if kind == "string":
        if not isinstance(value, str) or len(value) < schema.get("minLength", 0):
            return False
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            return False
        return "enum" not in schema or value in schema["enum"]
    if kind == "array":
        if not isinstance(value, list) or len(value) > schema.get("maxItems", len(value)):
            return False
        return all(_fits(contract, schema.get("items") or {}, item) for item in value)
    if kind == "object":
        if not isinstance(value, Mapping):
            return False
        properties = schema.get("properties") or {}
        if any(key not in properties for key in value) or any(key not in value for key in schema.get("required", ())):
            return False
        return all(_fits(contract, properties[key], item) for key, item in value.items())
    return False
