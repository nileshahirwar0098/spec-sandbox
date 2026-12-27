"""Check a request against its schema, and read form bodies the way the schema types them."""

from __future__ import annotations

import re
from urllib.parse import parse_qsl

from .spec import Spec, types_of
from .synth import json_type

MAX_DEPTH = 40


def problems(spec: Spec, node, value, where: str = "", depth: int = 0) -> list[tuple[str, str]]:
    """What is wrong with a value, as (field, message). Empty when it fits the schema."""
    schema = spec.schema(node)
    if not schema or depth > MAX_DEPTH:
        return []
    if value is None and spec.nullable(schema):
        return []
    alternatives = schema.get("anyOf") or schema.get("oneOf")
    if alternatives:
        best: list[tuple[str, str]] | None = None
        for alternative in alternatives:
            found = problems(spec, alternative, value, where, depth + 1)
            if not found:
                best = []
                break
            if best is None or len(found) < len(best):
                best = found
        if best:
            return best
    out: list[tuple[str, str]] = []
    kinds = types_of(schema) - {"null"}
    kind = json_type(value)
    if kinds and kind not in kinds and not (kind == "integer" and "number" in kinds):
        return [(where, f"must be {' or '.join(sorted(kinds))}, got {kind}")]
    if "enum" in schema and value not in schema["enum"]:
        allowed = ", ".join(str(v) for v in schema["enum"][:8])
        return [(where, f"must be one of: {allowed}")]
    if "const" in schema and value != schema["const"]:
        return [(where, f"must be {schema['const']!r}")]
    if isinstance(value, str):
        low, high = schema.get("minLength"), schema.get("maxLength")
        if isinstance(low, int) and len(value) < low:
            out.append((where, f"must be at least {low} characters"))
        if isinstance(high, int) and len(value) > high:
            out.append((where, f"must be at most {high} characters"))
        pattern = schema.get("pattern")
        if isinstance(pattern, str):
            try:
                if not re.search(pattern, value):
                    out.append((where, f"must match {pattern}"))
            except re.error:
                pass
    elif isinstance(value, int | float) and not isinstance(value, bool):
        low, high = schema.get("minimum"), schema.get("maximum")
        if isinstance(low, int | float) and value < low:
            out.append((where, f"must be at least {low}"))
        if isinstance(high, int | float) and value > high:
            out.append((where, f"must be at most {high}"))
    elif isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                out += problems(spec, items, item, f"{where}[{index}]", depth + 1)
        low = schema.get("minItems")
        if isinstance(low, int) and len(value) < low:
            out.append((where, f"must have at least {low} items"))
    elif isinstance(value, dict):
        properties = schema.get("properties") or {}
        extra = schema.get("additionalProperties")
        if extra is False:  # first, since a misspelt name is often why a required field is missing
            out += [
                (f"{where}.{name}".lstrip("."), "is not a field this operation takes")
                for name in value
                if name not in properties
            ]
        for name in schema.get("required") or []:
            if name not in value:
                out.append((f"{where}.{name}".lstrip("."), "is required"))
        for name, item in value.items():
            inner = f"{where}.{name}".lstrip(".")
            if name in properties:
                out += problems(spec, properties[name], item, inner, depth + 1)
            elif isinstance(extra, dict):
                out += problems(spec, extra, item, inner, depth + 1)
    return out


def form(text: str) -> dict:
    """A form body as nested data: a[b]=1&c[]=x&d[0][e]=y becomes {a: {b: "1"}, c: ["x"], d: [{e: "y"}]}."""
    root: dict = {}
    for key, value in parse_qsl(text, keep_blank_values=True):
        head = key.split("[", 1)[0]
        path = [head] + re.findall(r"\[([^\]]*)\]", key[len(head) :])
        node = root
        for index, part in enumerate(path):
            if part == "":
                part = str(len(node))
            if index == len(path) - 1:
                node[part] = value
            else:
                inner = node.get(part)
                if not isinstance(inner, dict):
                    inner = node[part] = {}
                node = inner
    return _lists(root)


def _lists(node):
    if isinstance(node, dict):
        node = {k: _lists(v) for k, v in node.items()}
        if node and all(k.isdigit() for k in node):
            return [node[k] for k in sorted(node, key=int)]
    elif isinstance(node, list):
        node = [_lists(v) for v in node]
    return node


def typed(spec: Spec, node, value, depth: int = 0):
    """Form and query values arrive as text. Turn each into the type its schema asks for, where it parses."""
    schema = spec.schema(node)
    if not schema or depth > MAX_DEPTH:
        return value
    alternatives = spec.variants(schema)
    if len(alternatives) > 1:
        for alternative in alternatives:
            turned = typed(spec, alternative, value, depth + 1)
            kinds = types_of(alternative)
            if "enum" in alternative and turned not in alternative["enum"]:
                continue
            if not kinds or json_type(turned) in kinds or (json_type(turned) == "integer" and "number" in kinds):
                return turned
        return value
    kinds = types_of(schema)
    if isinstance(value, str):
        if "integer" in kinds and re.fullmatch(r"-?\d+", value):
            return int(value)
        if "number" in kinds and re.fullmatch(r"-?\d+(\.\d+)?", value):
            return float(value) if "." in value or "integer" not in kinds else int(value)
        if "boolean" in kinds and value in ("true", "false"):
            return value == "true"
        if "array" in kinds and "string" not in kinds:
            return [typed(spec, schema.get("items") or {}, v, depth + 1) for v in value.split(",") if v != ""]
        return value
    if isinstance(value, list):
        items = schema.get("items")
        return [typed(spec, items, v, depth + 1) for v in value] if isinstance(items, dict) else value
    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        extra = schema.get("additionalProperties")
        out = {}
        for name, item in value.items():
            sub = properties.get(name) or (extra if isinstance(extra, dict) else None)
            out[name] = typed(spec, sub, item, depth + 1) if sub else item
        return out
    return value
