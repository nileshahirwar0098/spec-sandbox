"""Read an OpenAPI 3 document and answer questions about its operations and schemas."""

from __future__ import annotations

import datetime as dt
import json
import re
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

METHODS = ("get", "post", "put", "patch", "delete")
FORM = "application/x-www-form-urlencoded"
AGENT = "spec-sandbox"


class SpecError(Exception):
    """The document cannot be used as it is."""


def _plain(node):
    """YAML reads 200 as a number and 2024-01-01 as a date. JSON has neither as a key or a value."""
    if isinstance(node, dict):
        return {str(k): _plain(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_plain(v) for v in node]
    if isinstance(node, dt.datetime | dt.date):
        return node.isoformat()
    return node


def read(source: str) -> dict:
    """The document at a file path or an http(s) address, as plain JSON types."""
    if re.match(r"https?://", source):
        request = urllib.request.Request(source, headers={"User-Agent": AGENT})
        with urllib.request.urlopen(request, timeout=120) as reply:
            text = reply.read().decode("utf-8")
    else:
        text = Path(source).read_text(encoding="utf-8")
    if text.lstrip().startswith("{"):
        return json.loads(text)
    try:
        import yaml
    except ImportError:
        raise SpecError(
            "this spec is YAML: install PyYAML (pip install 'spec-sandbox[yaml]') or give a JSON spec"
        ) from None
    return _plain(yaml.load(text, Loader=_loader(yaml)))


def _loader(yaml):
    """A loader that reads plain values as YAML 1.2 does, which is the YAML that OpenAPI asks for.

    PyYAML follows YAML 1.1, where no and on are booleans, 1:30 is the number 90, 2024-01-31 is a
    date and a bare = is a special value. Read that way, an enum of [yes, no] turns into [True, False].
    """
    base = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

    class Loader(base):
        pass

    keep = ("tag:yaml.org,2002:null", "tag:yaml.org,2002:merge")
    Loader.yaml_implicit_resolvers = {
        first: [(tag, pattern) for tag, pattern in found if tag in keep]
        for first, found in base.yaml_implicit_resolvers.items()
    }
    number = r"(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
    for tag, pattern, first in (
        ("bool", r"^(?:true|True|TRUE|false|False|FALSE)$", "tTfF"),
        ("int", r"^(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)$", "-+0123456789"),
        ("float", rf"^(?:[-+]?{number}|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$", "-+0123456789."),
    ):
        Loader.add_implicit_resolver(f"tag:yaml.org,2002:{tag}", re.compile(pattern), list(first))

    def whole(loader, node):  # PyYAML would read a leading 0 as octal, and YAML 1.2 does not
        text = loader.construct_scalar(node)
        return int(text[2:], 8 if text[1] == "o" else 16) if text[:2] in ("0o", "0x") else int(text)

    Loader.add_constructor("tag:yaml.org,2002:int", whole)
    return Loader


def types_of(schema: dict) -> set[str]:
    """The JSON types a schema allows, as far as it says."""
    kind = schema.get("type")
    out: set[str] = set()
    if isinstance(kind, list):
        out |= {str(k) for k in kind}
    elif isinstance(kind, str):
        out.add(kind)
    elif "properties" in schema or "additionalProperties" in schema:
        out.add("object")
    elif "items" in schema:
        out.add("array")
    if schema.get("nullable") or ("enum" in schema and None in schema["enum"]):
        out.add("null")
    return out


@dataclass
class Operation:
    """One method on one path."""

    spec: Spec
    method: str
    path: str
    raw: dict
    params: list[dict] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.method} {self.path}"

    @property
    def operation_id(self) -> str:
        return str(self.raw.get("operationId") or "")

    def query(self) -> dict[str, dict]:
        return {p["name"]: p for p in self.params if p.get("in") == "query" and "name" in p}

    def body(self) -> tuple[str | None, dict | None]:
        """The request body's content type and schema. JSON first, then a form."""
        content = (self.spec.deref(self.raw.get("requestBody")) or {}).get("content") or {}
        for kind, media in content.items():
            if "json" in kind:
                return kind, media.get("schema")
        if FORM in content:
            return FORM, content[FORM].get("schema")
        for kind in content:
            return kind, None
        return None, None

    def body_required(self) -> bool:
        return bool((self.spec.deref(self.raw.get("requestBody")) or {}).get("required"))

    def reply(self, status: int) -> dict | None:
        """The documented response for a status, falling back to 4XX, 5XX and default."""
        replies = self.raw.get("responses") or {}
        for key in (str(status), f"{status // 100}XX", f"{status // 100}xx", "default"):
            if key in replies:
                return self.spec.deref(replies[key])
        return None

    def success(self) -> tuple[int, dict | None, bool]:
        """The status of the first 2xx response, its JSON schema, and whether it has a body that is not JSON."""
        replies = self.raw.get("responses") or {}
        codes = sorted(k for k in replies if re.fullmatch(r"2\d\d", k))
        key = codes[0] if codes else next((k for k in ("2XX", "2xx", "default") if k in replies), None)
        if key is None:
            return 200, None, False
        status = int(key) if key.isdigit() else 200
        schema, other = _json_schema(self.spec.deref(replies[key]) or {})
        return status, schema, other

    def error_schema(self, status: int) -> dict | None:
        """The JSON schema of the documented reply for an error status, with 4XX and default as fallbacks."""
        reply = self.reply(status)
        return _json_schema(reply)[0] if reply else None

    def example(self):
        """The spec's own example of a successful reply, or None when it gives none."""
        replies = self.raw.get("responses") or {}
        codes = sorted(k for k in replies if re.fullmatch(r"2\d\d", k))
        key = codes[0] if codes else next((k for k in ("2XX", "2xx", "default") if k in replies), None)
        if key is None:
            return None
        for kind, media in ((self.spec.deref(replies[key]) or {}).get("content") or {}).items():
            if "json" not in kind or not isinstance(media, dict):
                continue
            if "example" in media:
                return media["example"]
            for example in (media.get("examples") or {}).values():
                example = self.spec.deref(example) or {}
                if "value" in example:
                    return example["value"]
        return None

    def security(self) -> list[dict]:
        """The security requirements: one must hold. An empty list means none is needed."""
        wanted = self.raw.get("security")
        if wanted is None:
            wanted = self.spec.doc.get("security") or []
        return [] if any(not w for w in wanted) else list(wanted)


def _json_schema(reply: dict) -> tuple[dict | None, bool]:
    content = reply.get("content") or {}
    for kind, media in content.items():
        if "json" in kind or kind == "*/*":
            return (media or {}).get("schema"), False
    return None, bool(content)


class Spec:
    """An OpenAPI 3 document with its references followed on demand."""

    def __init__(self, doc: dict, source: str = ""):
        if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
            raise SpecError("not an OpenAPI document: it has no paths")
        version = str(doc.get("openapi") or "")
        if not version.startswith("3."):
            found = f"swagger {doc['swagger']}" if "swagger" in doc else (version or "no version")
            raise SpecError(f"OpenAPI 3 is needed and this document says {found}")
        self.doc = doc
        self.source = source
        self.unresolved: set[str] = set()
        self._merged: dict[str, dict] = {}
        self._pointed: dict[str, object] = {}

    @classmethod
    def load(cls, source: str) -> Spec:
        return cls(read(source), source)

    @property
    def title(self) -> str:
        return str((self.doc.get("info") or {}).get("title") or "API")

    @property
    def version(self) -> str:
        return str((self.doc.get("info") or {}).get("version") or "")

    @property
    def base_path(self) -> str:
        """The path part of the first server address, which clients put before every path."""
        servers = self.doc.get("servers") or []
        if not servers:
            return ""
        address = re.sub(r"\{[^}]*\}", "x", str(servers[0].get("url") or ""))
        return urlsplit(address).path.rstrip("/")

    def pointer(self, ref: str):
        """What a reference points at. One that leaves the document or points at nothing reads as {}:
        any value. Each such reference is kept in `unresolved`, so the plan can say how many there are."""
        if ref in self._pointed:
            return self._pointed[ref]
        node = self.doc if ref.startswith("#") else None
        for part in ref[1:].split("/")[1:] if node is not None else []:
            raw = part.replace("~1", "/").replace("~0", "~")
            for key in (raw, unquote(raw)):
                if isinstance(node, dict) and key in node:
                    node = node[key]
                    break
                if isinstance(node, list) and key.isdigit() and int(key) < len(node):
                    node = node[int(key)]
                    break
            else:
                node = None
                break
        if node is None:
            self.unresolved.add(ref)
            node = {}
        self._pointed[ref] = node
        return node

    def deref(self, node):
        first = node.get("$ref") if isinstance(node, dict) else None
        hops = 0
        while isinstance(node, dict) and isinstance(node.get("$ref"), str):
            node = self.pointer(node["$ref"])
            hops += 1
            if hops > 50:  # a reference that leads back to itself
                self.unresolved.add(first)
                return {}
        return node

    def scan(self) -> set[str]:
        """Follow every reference in the document once, and return those that could not be followed."""

        def walk(node):
            if isinstance(node, dict):
                if isinstance(node.get("$ref"), str):
                    self.deref(node)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(self.doc)
        return self.unresolved

    def schema(self, node) -> dict:
        """A schema with its reference followed and its allOf parts merged in."""
        ref = node.get("$ref") if isinstance(node, dict) else None
        if ref and ref in self._merged:
            return self._merged[ref]
        found = self.deref(node)
        if not isinstance(found, dict):
            found = {}
        if "allOf" in found:
            found = self._merge(found)
        if ref:
            self._merged[ref] = found
        return found

    def _merge(self, schema: dict) -> dict:
        null_fits = self._null_fits(schema, 0)
        merged = {k: v for k, v in schema.items() if k not in ("allOf", "properties", "required")}
        properties: dict = {}
        required: list = []
        for part in schema["allOf"]:
            resolved = self.schema(part)
            properties.update(resolved.get("properties") or {})
            required += [r for r in resolved.get("required") or [] if r not in required]
            for key, value in resolved.items():
                if key not in ("properties", "required"):
                    merged.setdefault(key, value)
        properties.update(schema.get("properties") or {})
        required += [r for r in schema.get("required") or [] if r not in required]
        if properties:
            merged["properties"] = properties
        if required:
            merged["required"] = required
        if not null_fits and "null" in types_of(merged):  # one part says nullable and another refuses null
            merged["nullable"] = False
            if isinstance(merged.get("type"), list):
                merged["type"] = [kind for kind in merged["type"] if kind != "null"]
        return merged

    def variants(self, schema: dict) -> list[dict]:
        """The alternatives of anyOf and oneOf, flattened. A schema without them is its own only variant."""
        alternatives = schema.get("anyOf") or schema.get("oneOf")
        if not alternatives:
            return [schema]
        out: list[dict] = []
        for alternative in alternatives:
            out.extend(self.variants(self.schema(alternative)))
        return out

    def nullable(self, schema: dict) -> bool:
        """Whether the spec says null and null also fits, read as OpenAPI 3.0 defines it."""
        said = "null" in types_of(schema) or any(
            "null" in types_of(v) for v in self.variants(schema) if v is not schema
        )
        return said and self._null_fits(schema, 0)

    def _null_fits(self, node, depth: int) -> bool:
        """nullable counts only beside a type in the same schema. A null must still fit every allOf part and
        one anyOf or oneOf alternative, so `nullable: true` over a list of object schemas does not let it in."""
        schema = self.deref(node)
        if not isinstance(schema, dict) or depth > 20:
            return True
        if ("enum" in schema and None not in schema["enum"]) or schema.get("const", None) is not None:
            return False
        if "type" in schema and "null" not in types_of(schema):
            return False
        if not all(self._null_fits(part, depth + 1) for part in schema.get("allOf") or []):
            return False
        for key in ("anyOf", "oneOf"):
            if schema.get(key) and not any(self._null_fits(part, depth + 1) for part in schema[key]):
                return False
        return True

    def object_variant(self, node) -> tuple[str | None, dict] | None:
        """The first object alternative of a schema: its reference, if it has one, and the schema."""
        ref = None
        hops = 0
        while isinstance(node, dict) and "$ref" in node and hops < 50:
            ref = node["$ref"]
            node = self.pointer(ref)
            hops += 1
        schema = self.schema({"$ref": ref}) if ref else self.schema(node)
        alternatives = schema.get("anyOf") or schema.get("oneOf")
        if alternatives:
            for alternative in alternatives:
                found = self.object_variant(alternative)
                if found:
                    return found
            return None
        if "object" in types_of(schema) and "array" not in types_of(schema):
            return ref, schema
        return None

    def items_of(self, node) -> dict | None:
        """The item schema when a schema is an array, else None."""
        schema = self.schema(node)
        if "array" in types_of(schema) and isinstance(schema.get("items"), dict):
            return schema["items"]
        return None

    def operations(self) -> list[Operation]:
        out = []
        for path, item in self.doc["paths"].items():
            item = self.deref(item) or {}
            shared = [self.deref(p) for p in item.get("parameters") or []]
            for method in METHODS:
                raw = item.get(method)
                if not isinstance(raw, dict):
                    continue
                own = [self.deref(p) for p in raw.get("parameters") or []]
                named = {(p.get("in"), p.get("name")) for p in own}
                params = own + [p for p in shared if (p.get("in"), p.get("name")) not in named]
                out.append(Operation(self, method.upper(), path, raw, params))
        return out

    def security_schemes(self) -> dict[str, dict]:
        schemes = (self.doc.get("components") or {}).get("securitySchemes") or {}
        return {name: self.deref(scheme) or {} for name, scheme in schemes.items()}
