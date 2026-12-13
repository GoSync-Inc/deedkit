"""Strict wire-argument validation for the reviewed gateway tools."""

from copy import deepcopy
import base64
import binascii
import math

from jsonschema import Draft202012Validator
from jsonschema.validators import extend

from platform_contracts.field_errors import SEGMENT

from .field_errors import field_errors


# JSON Schema treats 1.0 as an integer. The backend's strict integer fields
# reject it, so validate the same wire types before any upstream admission.
StrictValidator = extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine_many({
        "integer": lambda checker, value: type(value) is int,
        "number": lambda checker, value: type(value) is int or type(value) is float and math.isfinite(value),
    }),
)


def finite_numbers(value):
    # Check untyped operation parameters too: schema bounds do not reject NaN,
    # and HTTPX would otherwise fail serialization after capability admission.
    # The refusal names the top-level field that holds the number (`$` when it is no plain field name).
    for key, member in value.items() if isinstance(value, dict) else [("$", value)]:
        pending = [member]
        while pending:
            item = pending.pop()
            if type(item) is float and not math.isfinite(item):
                field = key if isinstance(key, str) and SEGMENT.fullmatch(key) else "$"
                raise InvalidArguments([{"field": field, "reason": "type", "expected": "number"}])
            if isinstance(item, dict):
                pending.extend(item.values())
            elif isinstance(item, list):
                pending.extend(item)


class InvalidArguments(ValueError):
    """`invalid_arguments` for arguments that fail the tool's schema, with bounded field_errors."""

    def __init__(self, field_errors):
        super().__init__("invalid_arguments")
        self.field_errors = field_errors


# A bare messaging operation that feedback accepted before ANYM-342 but that has no gateway tool: keep it valid so
# a recorded request can still be replayed through the gateway. It makes no tool callable.
LEGACY_FEEDBACK_OPERATIONS = frozenset({"download"})
FEEDBACK_OPERATION_HINT = "a tool name from tools/list, with or without the messages_ prefix"


def feedback_operation_errors(value, known_tools):
    """`operation` of submit_feedback must name a reviewed catalog tool, bare or with the `messages_` prefix.

    The static catalog decides, not the modules deployed or visible to the key, so a report about an unavailable
    tool is still accepted (ANYM-342). The submitted name is never echoed.
    """
    name = value.get("operation")
    if isinstance(name, str) and name not in known_tools and "messages_" + name not in known_tools and name not in LEGACY_FEEDBACK_OPERATIONS:
        return [{"field": "operation", "reason": "enum", "expected": FEEDBACK_OPERATION_HINT}]
    return []


def arguments(tool, value, known_tools):
    if not isinstance(value, dict):
        raise InvalidArguments([{"field": "$", "reason": "type", "expected": "object"}])
    if tool.get('name') == 'android_session' and 'lease_s' in value:
        if 'seconds' in value:
            raise InvalidArguments([{'field': 'lease_s', 'reason': 'unknown_field',
                                     'expected': 'Use seconds or lease_s, not both'}])
        value = {**value, 'seconds': value['lease_s']}
        del value['lease_s']
    finite_numbers(value)
    schema = tool["inputSchema"]
    errors = list(StrictValidator(schema).iter_errors(value))
    if errors:
        raise InvalidArguments(field_errors(schema, errors))
    if tool.get("name") == "messages_submit_feedback" and (errors := feedback_operation_errors(value, known_tools)):
        raise InvalidArguments(errors)
    if tool.get("routes_actions") and not value.get("dry_run") and "request_id" not in value:
        # ANYM-549: a live call of a risk-class tool needs the caller's own key; dry_run neither needs nor uses it.
        raise InvalidArguments([{"field": "request_id", "reason": "required"}])
    if tool["operation"] == "upload_file_chunk":
        try:
            raw = base64.b64decode(value["data_base64"], validate=True)
        except (ValueError, binascii.Error):
            raise InvalidArguments([{"field": "data_base64", "reason": "format"}]) from None
        if not 0 < len(raw) <= 262144:
            raise InvalidArguments([{"field": "data_base64", "reason": "size"}])
    result = deepcopy(value)
    # REST and MCP backend defaults differ for conversation tools. Preserve the
    # reviewed MCP defaults when routing either gateway transport over REST.
    for key, prop in schema.get("properties", {}).items():
        # Android may upgrade after the gateway. Its backend applies the same
        # defaults; injecting new optional fields breaks older strict backends.
        if tool.get('name') == 'android_run_flow' and key in {'element_timeout_ms', 'optional_timeout_ms'}:
            continue
        # ANYM-972: the agent's fields belong to one action each; a start-only default injected into a get or stop
        # would be refused, so the backend alone applies them.
        if tool.get('name') in ('android_agent', 'android_task'):
            continue
        if key not in result and "default" in prop:
            result[key] = deepcopy(prop["default"])
    return result

