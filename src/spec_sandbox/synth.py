"""Build values that fit a schema: a record from what a client wrote, a canned reply, a probe request.

A record keeps every field the client sent whose name and type the response schema also has. Fields the
API would set itself get the least the schema allows: the id, a timestamp, the one value of a
single-value enum, null where null is allowed, and a zero otherwise.
"""

from __future__ import annotations

import copy
import datetime as dt
import random
import re
import time
import uuid

from .infer import id_field, norm
from .spec import Spec, types_of

MISSING = object()
CREATED = {
    "created", "createdat", "datecreated", "createddateutc", "createdtime", "creationdate", "createdon",
    "createddate", "timecreated", "insertedat",
}  # fmt: skip
UPDATED = {
    "updated", "updatedat", "dateupdated", "updateddateutc", "modifiedat", "modified", "lastmodified",
    "lastmodifiedat", "modifiedon", "updatedon", "lastupdated", "updatedtime", "lastmodifieddate",
    "updateddate", "modifieddate",
}  # fmt: skip
SIMPLEST = ("string", "integer", "number", "boolean", "array", "object")
MAX_DEPTH = 8


def json_type(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def literal_of(pattern: str) -> str | None:
    """The text a pattern such as ^/v1/customers pins down, when it pins down plain text."""
    hit = re.fullmatch(r"\^((?:[A-Za-z0-9_/\-:. ]|\\[./\-])+)\$?", pattern or "")
    return re.sub(r"\\(.)", r"\1", hit.group(1)) if hit else None


DIGITS, LETTERS = "0123456789", "abcdefghijklmnopqrstuvwxyz"
CLASSES = {"d": DIGITS, "w": LETTERS + DIGITS + "_", "s": " "}


def _class(body: str) -> str | None:
    """The characters a class such as 0-9a-fA-F allows. None for a negated one."""
    if body.startswith("^"):
        return None
    out, index = "", 0
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            out += CLASSES.get(body[index + 1], body[index + 1])
            index += 2
        elif index + 2 < len(body) and body[index + 1] == "-":
            out += "".join(chr(code) for code in range(ord(char), ord(body[index + 2]) + 1))
            index += 3
        else:
            out += char
            index += 1
    return out or None


def from_pattern(pattern: str, rng: random.Random, roomy: bool = False) -> str | None:
    """Text that fits a simple pattern, such as ^AC[0-9a-fA-F]{32}$ for an id.

    Reads literals, classes and counts. Returns None for anything else (groups, alternatives) and for a
    result that does not fit after all. roomy picks 16 characters where the pattern leaves the count
    open, which an id needs, and the shortest text otherwise.
    """
    body = pattern[1:] if pattern.startswith("^") else pattern
    body = body[:-1] if body.endswith("$") and not body.endswith("\\$") else body
    out, index = [], 0
    while index < len(body):
        char = body[index]
        if char == "(":  # a choice between plain texts, such as (SM|MM): the first
            end = body.find(")", index)
            choices = body[index + 1 : end].removeprefix("?:").split("|") if end > 0 else []
            if not choices or not all(re.fullmatch(r"[A-Za-z0-9_\-]+", choice) for choice in choices):
                return None
            if body[end + 1 : end + 2] in ("*", "+", "?", "{") and end + 1 < len(body):
                return None
            out.append(choices[0])
            index = end + 1
            continue
        if char in ")|^$*+?{":
            return None
        if char == "[":
            end = body.find("]", index + 2)
            chars = _class(body[index + 1 : end]) if end > 0 else None
            index = end + 1
        elif char == "\\":
            if index + 1 >= len(body):
                return None
            escaped = body[index + 1]
            chars = CLASSES.get(escaped) or (None if escaped.isalnum() else escaped)
            index += 2
        else:
            chars = "x" if char == "." else char
            index += 1
        if not chars:
            return None
        count = 1
        if index < len(body) and body[index] in "*+?":
            count = 16 if roomy and body[index] != "?" else int(body[index] == "+")
            index += 1
        elif index < len(body) and body[index] == "{":
            end = body.find("}", index)
            hit = re.fullmatch(r"(\d+)(,(\d*))?", body[index + 1 : end]) if end > 0 else None
            if not hit:
                return None
            count = int(hit.group(1))
            if roomy and hit.group(2):
                count = max(count, min(16, int(hit.group(3) or 16)))
            index = end + 1
        out.append("".join(rng.choice(chars) for _ in range(count)))
    value = "".join(out)
    try:
        return value if re.fullmatch(pattern, value) else None
    except re.error:
        return None


def _found(pattern: str, text: str) -> bool:
    try:
        return re.search(pattern, text) is not None
    except re.error:
        return True


class Builder:
    def __init__(self, spec: Spec, clock=time.time, rng: random.Random | None = None):
        self.spec = spec
        self.clock = clock
        self.rng = rng or random.Random()
        self.lookup = None  # set by the app: the stored record with a given id, when exactly one has it

    # -- what a schema allows --------------------------------------------------------------------

    def fits(self, schema: dict, value) -> bool:
        """Whether one alternative of a schema takes a value of this type."""
        if "enum" in schema and value not in schema["enum"]:
            return False
        if "const" in schema and value != schema["const"]:
            return False
        kinds = types_of(schema)
        kind = json_type(value)
        return not kinds or kind in kinds or (kind == "integer" and "number" in kinds)

    def take(self, node, given, depth: int = 0):
        """The given value shaped to the schema, or MISSING when the schema has no place for it."""
        schema = self.spec.schema(node)
        if given is None:
            return None if self.spec.nullable(schema) else MISSING
        for alternative in self.spec.variants(schema):
            if not self.fits(alternative, given):
                continue
            if isinstance(given, dict):
                return self.object(alternative, given, depth + 1)
            if isinstance(given, list):
                items = alternative.get("items")
                if not isinstance(items, dict):
                    return copy.deepcopy(given)
                shaped = (self.take(items, g, depth + 1) for g in given)
                return [s for s in shaped if s is not MISSING]
            return given
        if isinstance(given, str | int | float) and not isinstance(given, bool):
            other = self._respelt(schema, given)
            if other is not MISSING:
                return other
            return self.reference(schema, given, depth)
        return MISSING

    def _respelt(self, schema: dict, given):
        """A number where the schema wants text, or text that is a number where it wants a number.

        Jira returns a new record's id as text and the record itself holds it as a number. The same value
        has to come back from both, so the two spellings count as one value.
        """
        for alternative in self.spec.variants(schema):
            kinds = types_of(alternative)
            if isinstance(given, str):
                for kind, read in (("integer", int), ("number", float)):
                    if kind in kinds:
                        try:
                            value = read(given)
                        except ValueError:
                            continue
                        if self.fits(alternative, value):
                            return value
            elif "string" in kinds and self.fits(alternative, str(given)):
                return str(given)
        return MISSING

    def reference(self, schema: dict, given, depth: int):
        """A client wrote a bare id where the record holds an object with that id: a task's workspace, say.
        Keep it as that object, filled from the stored record when the sandbox has one."""
        for alternative in self.spec.variants(schema):
            if "object" not in types_of(alternative):
                continue
            found = id_field(self.spec, alternative, None)
            if not found:
                continue
            if self.take(alternative["properties"][found[0]], given, depth + 1) is MISSING:
                continue
            known = self.lookup(given) if self.lookup else None
            return self.object(alternative, {**(known or {}), found[0]: given}, depth + 1)
        return MISSING

    def object(self, schema: dict, given: dict, depth: int = 0) -> dict:
        properties = schema.get("properties") or {}
        required = set(schema.get("required") or [])
        out = {}
        for name, sub in properties.items():
            value = self.take(sub, given[name], depth) if name in given else MISSING
            if value is MISSING and name in required and depth <= MAX_DEPTH:
                value = self.fill(sub, depth)
            elif value is MISSING and name not in given:
                value = self._only(self.spec.schema(sub))
            if value is not MISSING:
                out[name] = value
        for name in required - set(properties):  # required and not described: a spec may do that
            out[name] = copy.deepcopy(given.get(name))
        extra = schema.get("additionalProperties")
        for name, value in given.items():
            if name in properties or name in out:
                continue
            if isinstance(extra, dict):
                shaped = self.take(extra, value, depth)
                if shaped is not MISSING:
                    out[name] = shaped
            elif extra is True or (extra is None and not properties):
                out[name] = copy.deepcopy(value)
        return out

    def fill(self, node, depth: int = 0):
        """The least a schema allows, for a field nobody wrote."""
        schema = self.spec.schema(node)
        found = self._stated(schema)
        if found is not MISSING:
            return found
        if self.spec.nullable(schema):
            return None
        alternatives = self.spec.variants(schema)
        simplest = min(
            alternatives, key=lambda a: min((SIMPLEST.index(t) for t in types_of(a) if t in SIMPLEST), default=9)
        )
        found = self._stated(simplest)
        return found if found is not MISSING else self.zero(simplest, depth)

    @staticmethod
    def _only(schema: dict):
        """The value of a field that can hold one value only."""
        if "const" in schema:
            return schema["const"]
        options = schema.get("enum")
        return options[0] if isinstance(options, list) and len(options) == 1 else MISSING

    @staticmethod
    def _stated(schema: dict):
        if "const" in schema:
            return schema["const"]
        if schema.get("enum"):
            return next((v for v in schema["enum"] if v is not None), None)
        if "default" in schema:
            return copy.deepcopy(schema["default"])
        return MISSING

    def zero(self, schema: dict, depth: int = 0):
        kinds = types_of(schema)
        if "string" in kinds:
            return self.text(schema, "")
        if "integer" in kinds or "number" in kinds:
            low, high = schema.get("minimum"), schema.get("maximum")
            value = 0
            if isinstance(low, int | float) and value < low:
                value = low
            if isinstance(high, int | float) and value > high:
                value = high
            return int(value) if "integer" in kinds else value
        if "boolean" in kinds:
            return False
        if "array" in kinds:
            items = schema.get("items")
            count = int(schema.get("minItems") or 0)
            return [self.fill(items, depth + 1) for _ in range(count)] if isinstance(items, dict) else []
        if "object" in kinds:
            return self.object(schema, {}, depth + 1)
        return None

    def text(self, schema: dict, plain: str) -> str:
        fmt = schema.get("format")
        if fmt == "date-time":
            return self.moment()
        if fmt == "date":
            return self.moment()[:10]
        if fmt == "uuid":
            return self.uuid()
        if fmt == "email":
            return "sandbox@example.com"
        if fmt in ("uri", "url", "uri-reference"):
            return "https://sandbox.invalid/"
        if fmt == "decimal":  # a number written as text, which a client library parses
            return "0"
        pattern = schema.get("pattern")
        pinned = literal_of(pattern)
        if pinned is None and isinstance(pattern, str) and not _found(pattern, plain):
            pinned = from_pattern(pattern, self.rng)
        value = pinned if pinned is not None else plain
        short = int(schema.get("minLength") or 0) - len(value)
        if short > 0:
            value += "x" * short
        longest = schema.get("maxLength")
        return value[:longest] if isinstance(longest, int) else value

    # -- ids and times ---------------------------------------------------------------------------

    def moment(self) -> str:
        stamp = dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc)
        return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")

    def uuid(self) -> str:
        return str(uuid.UUID(int=self.rng.getrandbits(128), version=4))

    def stamp(self, node):
        """The present time in the type a timestamp field asks for."""
        kinds: set[str] = set()
        schema = self.spec.schema(node)
        for alternative in self.spec.variants(schema):
            kinds |= types_of(alternative)
        if "integer" in kinds:
            return int(self.clock())
        if "number" in kinds:
            return float(self.clock())
        if "string" in kinds:
            fmt = next((a.get("format") for a in self.spec.variants(schema) if a.get("format")), None)
            return self.moment()[:10] if fmt == "date" else self.moment()
        return MISSING

    def new_id(self, node, serial: int, prefix: str = ""):
        """An id of the type the id field asks for. serial counts records made in the table."""
        kinds: set[str] = set()
        fmt = None
        text: dict = {}
        for alternative in self.spec.variants(self.spec.schema(node)):
            kinds |= types_of(alternative)
            fmt = fmt or alternative.get("format")
            allowed = alternative.get("enum") or ([alternative["const"]] if "const" in alternative else [])
            if allowed:  # the id is one of a few named values, so hand them out in turn
                return allowed[(serial - 1) % len(allowed)]
            if "string" in types_of(alternative) and not text:
                text = alternative
        if "string" not in kinds and kinds & {"integer", "number"}:
            return 1000 + serial
        if fmt == "uuid":
            return self.uuid()
        pattern = text.get("pattern")
        if isinstance(pattern, str) and not prefix:
            made = from_pattern(pattern, self.rng, roomy=True)
            if made is not None:
                return made
        low, high = text.get("minLength"), text.get("maxLength")
        size = max(16, low - len(prefix)) if isinstance(low, int) else 16
        made = prefix + "".join(self.rng.choice(DIGITS + LETTERS) for _ in range(size))
        return made[:high] if isinstance(high, int) and high >= 1 else made

    # -- records ---------------------------------------------------------------------------------

    def record(self, resource: dict, given: dict, old: dict | None = None) -> dict:
        """A record from what was written. With old, the record after a change."""
        schema = self.spec.object_variant(resource)[1]
        merged = dict(given)
        for name, sub in (schema.get("properties") or {}).items():
            if name in given and (old is None or name not in old or self.take(sub, given[name]) is not MISSING):
                continue
            kind = norm(name)
            if kind in UPDATED or (kind in CREATED and old is None):
                stamp = self.stamp(sub)
                if stamp is not MISSING:
                    merged[name] = stamp
            elif old is not None and name in old:
                merged[name] = old[name]
        return self.object(schema, merged, 0)

    # -- canned replies and probe requests -------------------------------------------------------

    def sample(self, node, depth: int = 0):
        """A reply for an operation the sandbox does not model: the spec's own example, else the least it allows."""
        schema = self.spec.schema(node)
        if "example" in schema:
            return copy.deepcopy(schema["example"])
        if isinstance(schema.get("examples"), list) and schema["examples"]:
            return copy.deepcopy(schema["examples"][0])
        return self.fill(node, depth)

    def probe(self, node, name: str = "", depth: int = 0):
        """A value a client could send for this schema, with content that is easy to spot when read back."""
        schema = self.spec.schema(node)
        found = self._chosen(schema)
        if found is not MISSING:
            return found
        alternative = next(
            (a for a in self.spec.variants(schema) if a.get("enum") != [""] and types_of(a) != {"null"}), schema
        )
        found = self._chosen(alternative)
        if found is not MISSING:
            return found
        kinds = types_of(alternative)
        if "string" in kinds:
            fmt = alternative.get("format")
            if fmt == "date-time":
                return "2026-01-02T03:04:05Z"
            if fmt == "date":
                return "2026-01-02"
            if fmt == "email":
                return "check@example.com"
            if fmt in ("uri", "url"):
                return "https://example.com/check"
            if fmt == "uuid":
                return "00000000-0000-4000-8000-000000000001"
            if fmt == "decimal":
                return "1.5"
            return self.text(alternative, f"check-{name}" if name else "check")
        if "integer" in kinds or "number" in kinds:
            low, high = alternative.get("minimum"), alternative.get("maximum")
            value = 1
            if isinstance(low, int | float) and value < low:
                value = low
            if isinstance(high, int | float) and value > high:
                value = high
            return int(value) if "integer" in kinds else value
        if "boolean" in kinds:
            return True
        if "array" in kinds:
            items = alternative.get("items")
            count = max(1, int(alternative.get("minItems") or 0))
            if not isinstance(items, dict) or depth > MAX_DEPTH:
                return []
            return [self.probe(items, name, depth + 1) for _ in range(count)]
        if "object" in kinds and depth <= MAX_DEPTH:
            properties = alternative.get("properties") or {}
            wanted = [key for key in alternative.get("required") or [] if key in properties]
            extra = alternative.get("additionalProperties")
            if not properties and isinstance(extra, dict):
                return {"check_field": self.probe(extra, "check_field", depth + 1)}
            if not wanted and properties:
                plain = (k for k, v in properties.items() if not types_of(self.spec.schema(v)) & {"object", "array"})
                wanted = [next(plain, next(iter(properties)))]
            return {key: self.probe(properties[key], key, depth + 1) for key in wanted}
        return {} if "object" in kinds else "check"

    @staticmethod
    def _chosen(schema: dict):
        """A value the schema names outright. An empty string is how some APIs spell "unset", so it comes last."""
        if "const" in schema:
            return schema["const"]
        options = [v for v in schema.get("enum") or [] if v is not None]
        if options:
            return next((v for v in options if v != ""), options[0])
        return MISSING
