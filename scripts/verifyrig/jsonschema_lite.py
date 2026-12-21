"""A strict JSON Schema subset validator (design v0.5 §4), stdlib only.

Validation keywords: ``type``, ``required``, ``properties``, ``additionalProperties``,
``enum``, ``const``, ``pattern``, ``minLength``, ``maxLength``, ``minimum``, ``items``,
``maxItems``. Annotation keywords that never affect validation: ``$schema``, ``$id``,
``title``, ``description``. Any other keyword is a schema error: an unsupported keyword
would be silently ignored, and an ignored constraint is a false pass.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List

VALIDATION_KEYWORDS = frozenset(
    (
        "type",
        "required",
        "properties",
        "additionalProperties",
        "enum",
        "const",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "items",
        "maxItems",
    )
)
ANNOTATION_KEYWORDS = frozenset(("$schema", "$id", "title", "description"))
SUPPORTED_KEYWORDS = VALIDATION_KEYWORDS | ANNOTATION_KEYWORDS
TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")


class SchemaError(Exception):
    """The schema itself is not usable (unsupported keyword, wrong shape)."""


def unsupported_keywords(schema: Any, where: str = "#") -> List[str]:
    """Every problem in the schema itself; an empty list means the schema is usable."""
    errors: List[str] = []
    if isinstance(schema, bool):
        return errors
    if not isinstance(schema, dict):
        return [f"{where}: a schema must be an object or a boolean"]
    for key, value in schema.items():
        if key not in SUPPORTED_KEYWORDS:
            errors.append(f"{where}: unsupported keyword {key!r}")
            continue
        if key == "properties":
            if not isinstance(value, dict):
                errors.append(f"{where}/properties: must be an object")
                continue
            for name, sub in value.items():
                errors.extend(unsupported_keywords(sub, f"{where}/properties/{name}"))
        elif key in ("items", "additionalProperties"):
            errors.extend(unsupported_keywords(value, f"{where}/{key}"))
        elif key == "type":
            names = value if isinstance(value, list) else [value]
            if not names or any(n not in TYPES for n in names):
                errors.append(f"{where}/type: unknown type {value!r}")
        elif key == "required":
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                errors.append(f"{where}/required: must be a list of strings")
        elif key == "enum":
            if not isinstance(value, list) or not value:
                errors.append(f"{where}/enum: must be a non-empty list")
        elif key == "pattern":
            try:
                re.compile(value)
            except (re.error, TypeError) as exc:
                errors.append(f"{where}/pattern: invalid regex: {exc}")
        elif key in ("minLength", "maxLength", "maxItems"):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                errors.append(f"{where}/{key}: must be a non-negative integer")
        elif key == "minimum":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"{where}/minimum: must be a number")
    return errors


def _reject_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON constant {token!r}")


def load_schema(path: Path) -> Dict[str, Any]:
    try:
        schema = json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise SchemaError(f"cannot read schema {path}: {exc}") from exc
    problems = unsupported_keywords(schema)
    if problems:
        raise SchemaError(f"schema {path} is not supported: " + "; ".join(problems))
    if not isinstance(schema, dict):
        raise SchemaError(f"schema {path} must be an object")
    return schema


def _is_type(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    return False


def json_equal(a: Any, b: Any) -> bool:
    """JSON equality: ``true`` is not ``1``, and object key order does not matter."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(json_equal(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(json_equal(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def validate(instance: Any, schema: Any, where: str = "") -> List[str]:
    """Return a list of validation errors (``<json-pointer>: message``); empty means valid."""
    path = where or "/"
    if schema is True:
        return []
    if schema is False:
        return [f"{path}: no value is allowed here"]
    if not isinstance(schema, dict):
        raise SchemaError(f"{path}: a schema must be an object or a boolean")
    problems = [p for p in schema if p not in SUPPORTED_KEYWORDS]
    if problems:
        raise SchemaError(f"{path}: unsupported keyword(s) {problems}")

    errors: List[str] = []
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_is_type(instance, n) for n in names):
            return [f"{path}: expected type {'|'.join(names)}, got {_type_name(instance)}"]
    if "const" in schema and not json_equal(instance, schema["const"]):
        errors.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and not any(json_equal(instance, v) for v in schema["enum"]):
        errors.append(f"{path}: must be one of {schema['enum']!r}")

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
    if _is_type(instance, "number") and "minimum" in schema and instance < schema["minimum"]:
        errors.append(f"{path}: less than minimum {schema['minimum']}")

    if isinstance(instance, list):
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        if "items" in schema:
            for i, item in enumerate(instance):
                errors.extend(validate(item, schema["items"], f"{where}/{i}"))

    if isinstance(instance, dict):
        for key in schema.get("required", []):
            if key not in instance:
                errors.append(f"{path}: missing required property {key!r}")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, value in instance.items():
            child = f"{where}/{key}"
            if key in props:
                errors.extend(validate(value, props[key], child))
            elif extra is False:
                errors.append(f"{child}: additional property is not allowed")
            elif isinstance(extra, dict):
                errors.extend(validate(value, extra, child))
    return errors


def _type_name(value: Any) -> str:
    for name in ("null", "boolean", "integer", "number", "string", "array", "object"):
        if _is_type(value, name):
            return name
    return type(value).__name__
