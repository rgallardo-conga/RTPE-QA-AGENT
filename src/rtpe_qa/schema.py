"""Small OpenAPI-schema helpers: validate a JSON response against the spec (contract checks) and build a
skeleton request body from the spec (a starting point, never a guess sent as is).

Supported keywords: $ref, type, properties, required, items, enum, allOf, oneOf/anyOf (any branch),
nullable, additionalProperties (ignored). Unknown keywords are ignored, so the validator never fails on
spec constructs it does not understand: it reports only clear violations.
"""

from __future__ import annotations

from typing import Any

from . import openapi

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
}
MAX_ERRORS = 20


def validate(service: str, schema: dict[str, Any] | None, data: Any, path: str = "$") -> list[str]:
    errors: list[str] = []
    _validate(service, schema, data, path, errors, depth=0)
    return errors[:MAX_ERRORS]


def _kinds(schema: dict[str, Any]) -> tuple[list[str], bool]:
    """(documented types, null allowed). OpenAPI 3.1 writes nullable types as a list: type: [string, "null"]."""
    kind = schema.get("type")
    kinds = [k for k in kind if k != "null"] if isinstance(kind, list) else ([kind] if isinstance(kind, str) else [])
    nullable = bool(schema.get("nullable")) or (isinstance(kind, list) and "null" in kind) or kind in (None, "null")
    return [k for k in kinds if k != "null"], nullable


def _validate(service: str, schema: Any, data: Any, path: str, errors: list[str], depth: int) -> None:
    if len(errors) >= MAX_ERRORS or depth > 12 or not isinstance(schema, dict):
        return
    schema = openapi.resolve(service, schema)
    if not isinstance(schema, dict):
        return
    kinds, nullable = _kinds(schema)
    if data is None:
        if nullable:
            return
        # many specs omit nullable; a null where a value is documented is reported but rarely critical
        errors.append(f"{path}: null where {'/'.join(kinds)} is documented")
        return
    for branch in schema.get("allOf") or []:
        _validate(service, branch, data, path, errors, depth + 1)
    options = schema.get("oneOf") or schema.get("anyOf")
    if options:
        if not any(not validate(service, o, data, path) for o in options):
            errors.append(f"{path}: matches none of the {len(options)} documented alternatives")
        return
    known = [k for k in kinds if k in _TYPES]
    if known and not any(_is(k, data) for k in known):
        errors.append(f"{path}: expected {'/'.join(known)}, got {type(data).__name__}")
        return
    if isinstance(schema.get("enum"), list) and data not in schema["enum"]:
        errors.append(f"{path}: {data!r} not in documented enum {schema['enum'][:8]}")
    if isinstance(data, dict):
        for name in schema.get("required") or []:
            if name not in data:
                errors.append(f"{path}: required property {name!r} missing")
        props = schema.get("properties") or {}
        for name, value in data.items():
            if name in props:
                _validate(service, props[name], value, f"{path}.{name}", errors, depth + 1)
    elif isinstance(data, list) and "items" in schema:
        for i, item in enumerate(data[:50]):
            _validate(service, schema["items"], item, f"{path}[{i}]", errors, depth + 1)


def _is(kind: str, data: Any) -> bool:
    if kind in ("integer", "number") and isinstance(data, bool):
        return False
    if kind == "integer" and isinstance(data, float):
        return data.is_integer()
    return isinstance(data, _TYPES[kind])


def check_response(op: openapi.Operation, status: int, data: Any) -> list[str]:
    schemas = openapi.response_schemas(op)
    schema = schemas.get(str(status)) or schemas.get(f"{str(status)[0]}XX") or schemas.get("default")
    if schema is None or data is None:
        return []
    return validate(op.service, schema, data)


def example(service: str, schema: Any, depth: int = 0, *, full: bool = False) -> Any:
    """Skeleton value for a schema: required fields only (all fields when nothing is required, or when full)."""
    schema = openapi.resolve(service, schema) if isinstance(schema, dict) else {}
    if not isinstance(schema, dict) or depth > 6:
        return None
    if "example" in schema:
        return schema["example"]
    for key in ("allOf",):
        if schema.get(key):
            merged: dict[str, Any] = {}
            for branch in schema[key]:
                value = example(service, branch, depth + 1, full=full)
                if isinstance(value, dict):
                    merged.update(value)
            return merged
    for key in ("oneOf", "anyOf"):
        if schema.get(key):
            return example(service, schema[key][0], depth + 1, full=full)
    if "enum" in schema:
        return schema["enum"][0]
    kinds, _ = _kinds(schema)
    kind = kinds[0] if kinds else ("object" if "properties" in schema else None)
    if kind == "object":
        props = schema.get("properties") or {}
        names = list(props) if full else (schema.get("required") or list(props))
        return {n: example(service, props.get(n, {}), depth + 1, full=full) for n in names}
    if kind == "array":
        return [example(service, schema.get("items", {}), depth + 1, full=full)]
    return {"string": "<string>", "integer": 0, "number": 0, "boolean": False}.get(kind or "", None)
