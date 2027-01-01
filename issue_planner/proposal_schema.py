"""Model-facing proposal JSON Schema and a small, dependency-free local checker.

Dynamic owner/derived coverage keys need patternProperties, which the provider's
strict structured-output subset does not promise. The request uses its supported
json_object mode; this checker and the publisher's full contract remain authoritative.
"""

import re

from .contract import ContractError


class SchemaError(ContractError):
    def __init__(self, path, reason):
        self.path = path
        super().__init__(f"{reason} at {path}")


def _text():
    return {"type": "string", "minLength": 1}


def _list(item, *, minimum=0, maximum=16):
    return {"type": "array", "items": item, "minItems": minimum, "maxItems": maximum}


def _object(properties, *, required=None):
    return {"type": "object", "properties": properties,
            "required": list(properties) if required is None else required,
            "additionalProperties": False}


_entry = _object({"owner": _text(), "contributors": _list(_text(), maximum=8),
                  "evidence": _text()})
_coverage = {"type": "object", "patternProperties": {
    r"^owner-[1-9][0-9]*$": _entry,
    r"^derived-[1-9][0-9]*$": _entry,
}, "additionalProperties": False}
_completion = _object({"integration_criterion": {"type": ["string", "null"]}})
_derived = _list(_object({"id": {"type": "string", "pattern": r"^derived-[1-9][0-9]*$"},
                          "text": _text()}), maximum=64)
_slug = r"^[a-z][a-z0-9_-]{0,39}$"
_slice = _object({
    "key": {"type": "string", "pattern": _slug},
    "title": _text(), "outcome": _text(),
    "acceptance": _list(_text(), minimum=1), "validation": _text(),
    "paths": _list(_text()), "depends_on": {"type": "object",
                                           "patternProperties": {_slug: _text()},
                                           "additionalProperties": False},
    "constraints": _list(_text()), "exclusions": _list(_text()),
})
_common = {"derived_criteria": _derived, "coverage": _coverage, "completion": _completion}
PROPOSAL_SCHEMA = {
    "type": "object",
    "oneOf": [
        _object({"outcome": {"const": "needs_clarification"},
                 "questions": _list(_text(), minimum=1, maximum=8)}),
        _object({"outcome": {"const": "no_split"}, **_common}),
        _object({"outcome": {"const": "split"}, **_common,
                 "slices": _list(_slice, minimum=2, maximum=8)}),
    ],
}


def check_schema(value, schema=PROPOSAL_SCHEMA, path="$"):
    """Reject structural defects with an exact safe category/path for repair."""
    if "oneOf" in schema:
        if type(value) is not dict:
            raise SchemaError(path, "expected object")
        for variant in schema["oneOf"]:
            if value.get("outcome") == variant["properties"]["outcome"]["const"]:
                return check_schema(value, variant, path)
        raise SchemaError(f"{path}.outcome", "unknown outcome")
    if "const" in schema:
        if value != schema["const"]:
            raise SchemaError(path, "unexpected value")
        return
    kinds = schema["type"]
    if isinstance(kinds, str):
        kinds = [kinds]
    actual = {"object": type(value) is dict, "array": type(value) is list,
              "string": type(value) is str, "null": value is None}
    if not any(actual.get(kind, False) for kind in kinds):
        raise SchemaError(path, "unexpected type")
    if type(value) is str:
        if len(value) < schema.get("minLength", 0) or (
            "pattern" in schema and re.fullmatch(schema["pattern"], value) is None
        ):
            raise SchemaError(path, "invalid string")
    elif type(value) is list:
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            raise SchemaError(path, "invalid list size")
        for index, item in enumerate(value):
            check_schema(item, schema["items"], f"{path}[{index}]")
    elif type(value) is dict:
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                raise SchemaError(f"{path}.{key}", "missing field")
        for key, item in value.items():
            spec = properties.get(key)
            if spec is None:
                spec = next((candidate for pattern, candidate in schema.get("patternProperties", {}).items()
                             if type(key) is str and re.fullmatch(pattern, key)), None)
            if spec is None:
                raise SchemaError(f"{path}.<extra>", "unexpected field")
            # Never put an arbitrary key, potentially copied from repository data,
            # into a workflow log. Owner aliases are deterministic; derived keys
            # and all other dynamic paths get a fixed wildcard.
            safe_key = key if key in properties or (
                type(key) is str and re.fullmatch(r"owner-[1-9][0-9]{0,2}", key)
            ) else "*"
            check_schema(item, spec, f"{path}.{safe_key}")
