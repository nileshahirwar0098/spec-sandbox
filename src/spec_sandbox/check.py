"""Run every collection through create, read, change, list and delete, and check each reply against the spec.

This is how the sandbox measures itself on a spec nobody has tried it on. It answers three questions:
which collections work end to end, whether each reply fits the schema the spec documents for it, and how
many of the fields a client writes come back when the record is read.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urlencode

from .app import App, Problem, Request, Response, same
from .infer import STATEFUL, Collection, Route
from .spec import FORM, Operation, Spec, types_of
from .validate import problems

STEPS = ("create", "retrieve", "update", "list", "delete")
KEY = "check-key"
REFUSED = "the sandbox refused the request the check built"
CLOCK = 1767323045.0  # 2026-01-02T03:04:05Z, so two runs print the same thing


@dataclass
class Result:
    collection: str
    steps: dict[str, str] = field(default_factory=dict)
    sent: int = 0
    echoed: int = 0
    lost: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return bool(self.steps) and all(v == "ok" for v in self.steps.values())

    @property
    def unbuilt(self) -> bool:
        """Not passed, and only because the check could not write a request the spec accepts."""
        wrong = [v for v in self.steps.values() if v != "ok"]
        return bool(wrong) and all(v.startswith(REFUSED) for v in wrong)


@dataclass
class Report:
    title: str
    version: str
    validator: str
    operations: dict[str, int]
    results: list[Result] = field(default_factory=list)
    replies: int = 0
    valid: int = 0
    unreadable: int = 0  # replies whose schema the library could not read, checked with the built-in one

    def totals(self) -> dict:
        steps = {}
        for step in STEPS:
            ran = [r.steps[step] for r in self.results if step in r.steps]
            steps[step] = {"ok": sum(1 for s in ran if s == "ok"), "ran": len(ran)}
        return {
            "collections": len(self.results),
            "passed": sum(1 for r in self.results if r.passed),
            "check_could_not_ask": sum(1 for r in self.results if r.unbuilt),
            "steps": steps,
            "replies_checked": self.replies,
            "replies_valid": self.valid,
            "replies_checked_built_in": self.unreadable,
            "fields_sent": sum(r.sent for r in self.results),
            "fields_read_back": sum(r.echoed for r in self.results),
        }

    def failures(self) -> Counter:
        seen: Counter = Counter()
        for result in self.results:
            for step, outcome in result.steps.items():
                if outcome != "ok":
                    seen[f"{step}: {outcome}"] += 1
        return seen

    def as_dict(self) -> dict:
        return {
            "spec": {"title": self.title, "version": self.version},
            "validator": self.validator,
            "operations": self.operations,
            **self.totals(),
            "results": [
                {"collection": r.collection, "steps": r.steps, "sent": r.sent, "read_back": r.echoed, "lost": r.lost}
                for r in self.results
            ],
        }


def to_form(value, prefix: str = "") -> list[tuple[str, str]]:
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in to_form(v, f"{prefix}[{k}]" if prefix else str(k))]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in to_form(v, f"{prefix}[{i}]")]
    if isinstance(value, bool):
        return [(prefix, "true" if value else "false")]
    return [(prefix, "" if value is None else str(value))]


def kept(sent, read) -> bool:
    """Whether what was read back holds what was written. An id read back as an object with that id counts."""
    if sent == read:
        return True
    if isinstance(read, dict) and not isinstance(sent, dict | list):
        return same(read, sent)
    if isinstance(sent, dict) and isinstance(read, dict):
        return all(kept(value, read.get(name)) for name, value in sent.items())
    if isinstance(sent, list) and isinstance(read, list) and len(sent) == len(read):
        return all(kept(a, b) for a, b in zip(sent, read, strict=True))
    return False


class Validator:
    """Checks a reply against the schema the spec documents, with a library that shares no code with the sandbox."""

    def __init__(self, spec: Spec, independent: bool = True):
        self.spec = spec
        self.name = "built-in"
        self.unreadable = 0
        self._make = None
        if independent:
            try:
                from importlib.metadata import version

                import openapi_schema_validator as library
                from jsonschema.exceptions import SchemaError, UnknownType
                from referencing import Registry, Resource
                from referencing.exceptions import Unresolvable
                from referencing.jsonschema import DRAFT202012
            except ImportError:
                return
            self._unreadable = (Unresolvable, UnknownType, SchemaError)
            newer = str(spec.doc.get("openapi", "")).startswith("3.1")
            cls = library.OAS31Validator if newer else library.OAS30Validator
            resource = Resource.from_contents(spec.doc, default_specification=DRAFT202012)
            registry = Registry().with_resource("urn:spec", resource)
            self._make = lambda pointer: cls({"$ref": "urn:spec" + pointer}, registry=registry)
            self.name = f"openapi-schema-validator {version('openapi-schema-validator')}"

    def pointer(self, op: Operation, status: int) -> str | None:
        def escape(text: str) -> str:
            return text.replace("~", "~0").replace("/", "~1")

        replies = op.raw.get("responses") or {}
        key = next(
            (k for k in (str(status), f"{status // 100}XX", f"{status // 100}xx", "default") if k in replies), None
        )
        if key is None:
            return None
        node = replies[key]
        pointer = f"#/paths/{escape(op.path)}/{op.method.lower()}/responses/{escape(key)}"
        hops = 0
        while isinstance(node, dict) and "$ref" in node and hops < 20:
            pointer = node["$ref"]
            node = self.spec.pointer(pointer)
            hops += 1
        for kind, media in (node.get("content") or {}).items():
            if ("json" in kind or kind == "*/*") and isinstance(media, dict) and "schema" in media:
                return f"{pointer}/content/{escape(kind)}/schema"
        return None

    def _built_in(self, pointer: str, body) -> str | None:
        found = problems(self.spec, self.spec.pointer(pointer), body)
        return f"{found[0][0]} {found[0][1]}".strip() if found else None

    def wrong(self, op: Operation, status: int, body) -> str | None:
        """Why a reply does not fit its documented schema, or None when it does or none is documented."""
        pointer = self.pointer(op, status)
        if pointer is None:
            return None
        if self._make is None:
            return self._built_in(pointer, body)
        try:
            errors = sorted(self._make(pointer).iter_errors(body), key=lambda e: len(e.absolute_path))
        except self._unreadable:  # a dead reference, or a type OpenAPI 3.0 does not have
            self.unreadable += 1
            return self._built_in(pointer, body)
        if not errors:
            return None
        first = errors[0]
        where = ".".join(str(p) for p in first.absolute_path)
        if first.validator == "oneOf" and "is valid under each of" in first.message:
            return f"{where}: the spec says oneOf and the value fits more than one of its alternatives"
        return f"{where}: {first.message}"[:200] if where else first.message[:200]


class Checker:
    def __init__(self, spec: Spec, hints: dict | None = None, independent: bool = True):
        self.spec = spec
        self.app = App(spec, hints, key=KEY, clock=lambda: CLOCK, rng=random.Random(1))
        self.validator = Validator(spec, independent)
        self.list_filters: list[str] = []
        self.report = Report(spec.title, spec.version, self.validator.name, self.app.plan.counts())

    # -- calling the sandbox ---------------------------------------------------------------------

    def call(self, route: Route, params: dict, body=None, query: dict | None = None) -> Response:
        op = route.op
        path = route.address(params)
        wanted = dict(query or {})
        for name, param in op.query().items():
            if param.get("required") and name not in wanted:
                wanted[name] = self.app.builder.probe(param.get("schema") or {}, name)
        target = path + ("?" + urlencode(to_form(wanted)) if wanted else "")
        headers = {"Authorization": f"Bearer {KEY}"}
        raw = b""
        if body is not None:
            content, _ = op.body()
            if content == FORM:
                headers["Content-Type"], raw = FORM, urlencode(to_form(body)).encode()
            else:
                headers["Content-Type"], raw = "application/json", json.dumps(body).encode()
        return self.app.handle(Request(op.method, target, headers, raw))

    def judge(self, route: Route, reply: Response) -> str:
        """ok, or what was wrong with a reply that should have succeeded."""
        wanted = route.op.success()[0]
        if reply.status != wanted:
            last = self.app.store.journal[-1] if self.app.store.journal else {}
            if reply.status in (400, 422) and route.op.method != "GET" and last.get("error"):
                return f"{REFUSED}: {last['error']}"[:200]  # a limit of the check, and the operation went untested
            message = json.dumps(reply.body)[:160] if reply.body is not None else ""
            return f"status {reply.status}, not {wanted}: {message}"
        if route.op.success()[1] is None:
            return "ok"
        self.report.replies += 1
        wrong = self.validator.wrong(route.op, reply.status, reply.body)
        if wrong:
            return f"reply does not fit its schema: {wrong}"
        self.report.valid += 1
        return "ok"

    # -- building requests -----------------------------------------------------------------------

    def record_schema(self, route: Route) -> dict | None:
        """The schema of one record inside this operation's request body."""
        _, schema = route.op.body()
        if schema is None:
            return None
        if route.unwrap:
            top = self.spec.object_variant(schema)
            inner = (top[1].get("properties") or {}).get(route.unwrap[0]) if top else None
            if inner is not None:
                items = self.spec.items_of(inner)
                return items if items is not None else inner
        return schema

    def wrapped(self, route: Route, record: dict):
        if route.unwrap is None:
            return record
        return {route.unwrap[0]: [record] if route.unwrap[1] else record}

    def plain(self, node) -> bool:
        """Whether a field holds text, a number or true/false, and never an object or a list."""
        kinds: set[str] = set()
        for variant in self.spec.variants(self.spec.schema(node)):
            kinds |= types_of(variant)
        return bool(kinds - {"null"}) and kinds <= {"string", "integer", "number", "boolean", "null"}

    def writable(self, route: Route, collection: Collection) -> dict[str, dict]:
        """Plain fields this request takes that the record also has, by name."""
        schema = self.record_schema(route)
        top = self.spec.object_variant(schema) if schema else None
        if top is None:
            return {}
        have = self.app._properties(collection)
        out = {}
        for name, sub in (top[1].get("properties") or {}).items():
            held = self.app.field_for(collection, name)
            if held != collection.id_field and held in have and self.plain(sub) and self.plain(have[held]):
                out[name] = sub
        return out

    def new_record(self, route: Route, collection: Collection) -> tuple[dict, dict]:
        schema = self.record_schema(route)
        top = self.spec.object_variant(schema) if schema else None
        if top is None:
            return {}, {}
        properties = top[1].get("properties") or {}
        have = self.app._properties(collection)
        record = {}
        for name in top[1].get("required") or []:
            if name in properties:
                record[name] = self.value_for(collection, name, properties[name])
        for name, sub in self.writable(route, collection).items():
            record.setdefault(name, self.plain_value(collection, name, sub))
        for name in self.list_filters:
            if name in properties and name != collection.id_field:
                record.setdefault(name, self.value_for(collection, name, properties[name]))
        sent = {}  # what was written, under the record's names for those fields
        for name, value in record.items():
            held = self.app.field_for(collection, name)
            if held in have and held != collection.id_field:
                sent[held] = value
        return record, sent

    def value_for(self, collection: Collection, name: str, sub: dict):
        """A value for a request field: the id of a record made for the purpose when the field names one."""
        if self.app.field_for(collection, name) in self.app.references(collection):
            return self.plain_value(collection, name, sub)
        return self.app.builder.probe(sub, name)

    def plain_value(self, collection: Collection, name: str, sub: dict, second: bool = False):
        """A value to write to a plain field. Where the request schema takes any text and the record lists
        the values it can hold, one of those: a client that knows the API would send nothing else."""
        field = self.app.field_for(collection, name)
        targets = self.app.references(collection).get(field)
        if targets:
            target = targets[-1] if second and len(targets) > 1 else targets[0]
            made = self.app._insert(target, {}, {k: str(v) for k, v in self.parents(target).items()})
            return made[target.id_field]
        value = self.app.builder.probe(sub, name)
        held = self.spec.schema(self.app._properties(collection).get(field) or {})
        options = [o for v in self.spec.variants(held) for o in v.get("enum") or [] if isinstance(o, str) and o]
        if isinstance(value, str) and options and value not in options:
            allowed = [o for o in options if not problems(self.spec, sub, o)]
            if allowed:
                return allowed[-1] if second else allowed[0]
        return value

    def parents(self, collection: Collection) -> dict:
        """Path values for a nested collection, making the parent records it needs."""
        values: dict = {}
        for name in collection.parents:
            parent = self.app.plan.parent_of(collection, name)
            if parent is not None and parent.kinds:
                made = self.app._insert(parent, {}, {k: str(v) for k, v in self.parents(parent).items()})
                values[name] = made[parent.id_field]
            else:
                values[name] = "check"
        return values

    def record_in(self, route: Route, body, collection: Collection) -> dict | None:
        if route.wrap and isinstance(body, dict):
            body = body.get(route.wrap[0])
            if route.wrap[1] and isinstance(body, list):
                body = body[0] if body else None
        return body if isinstance(body, dict) else None

    # -- one collection --------------------------------------------------------------------------

    def cycle(self, collection: Collection, routes: dict[str, Route]) -> Result:
        result = Result(collection.path)
        self.app.store.reset()
        self.list_filters = [
            name
            for name, param in (routes["list"].op.query().items() if "list" in routes else ())
            if param.get("required")
        ]
        try:
            params = self.parents(collection)
        except Exception as error:  # a parent the sandbox cannot make is a finding, not a crash
            result.steps["create"] = f"could not make the parent record: {error}"
            return result
        key = None
        sent: dict = {}
        if "create" in routes:
            route = routes["create"]
            record, sent = self.new_record(route, collection)
            reply = self.call(route, params, self.wrapped(route, record))
            result.steps["create"] = self.judge(route, reply)
            made = self.record_in(route, reply.body, collection)
            if made is not None:
                key = made.get(collection.id_field)
            if key is None and reply.status < 300:
                rows = self.app.store.rows(collection.table)
                key = rows[-1]["data"].get(collection.id_field) if rows else None
        if key is None:
            if "create" in routes and result.steps["create"] != "ok":
                return result
            have = self.app._properties(collection)
            filters = routes["list"].op.query() if "list" in routes else {}
            given = {
                name: self.value_for(collection, name, filters[name].get("schema") or {})
                for name in self.list_filters
                if name in have and name != collection.id_field
            }
            try:
                made = self.app._insert(collection, given, {k: str(v) for k, v in params.items()})
            except Problem as problem:
                result.steps["retrieve"] = f"could not make a record to read: {problem.message}"
                return result
            key = made[collection.id_field]
        item = {**params, collection.id_param: key} if collection.id_param else dict(params)

        if "retrieve" in routes:
            route = routes["retrieve"]
            reply = self.call(route, item)
            result.steps["retrieve"] = self.judge(route, reply)
            read = self.record_in(route, reply.body, collection) or {}
            result.sent = len(sent)
            for name, value in sent.items():
                if kept(value, read.get(name)):
                    result.echoed += 1
                else:
                    result.lost.append(name)

        if "update" in routes:
            route = routes["update"]
            change = self.change_for(route, collection)
            reply = self.call(route, item, self.wrapped(route, change))
            outcome = self.judge(route, reply)
            if outcome == "ok" and change and "retrieve" in routes:
                read = self.record_in(routes["retrieve"], self.call(routes["retrieve"], item).body, collection) or {}
                changed = next(iter(self.writable(route, collection)), None)
                held = self.app.field_for(collection, changed) if changed else None
                if changed in change and not kept(change[changed], read.get(held)):
                    outcome = f"wrote {changed} and read back something else"
            result.steps["update"] = outcome

        if "list" in routes:
            route = routes["list"]
            row = self.app.store.get(collection.table, key)
            stored = row["data"] if row else {}
            filters = {}
            for name in self.list_filters:
                held = stored.get(self.app.field_for(collection, name))
                if isinstance(held, dict):
                    held = next((held[k] for k in ("id", "gid", "uuid") if k in held), None)
                if isinstance(held, str | int | float | bool):
                    filters[name] = held
            reply = self.call(route, params, query=filters)
            outcome = self.judge(route, reply)
            if outcome == "ok":
                rows = (
                    reply.body.get(route.items_key) if route.items_key and isinstance(reply.body, dict) else reply.body
                )
                found = any(isinstance(r, dict) and str(r.get(collection.id_field)) == str(key) for r in rows or [])
                if not found:
                    outcome = "the record that was made is not in the list"
            result.steps["list"] = outcome

        if "delete" in routes:
            route = routes["delete"]
            reply = self.call(route, item)
            outcome = self.judge(route, reply)
            if outcome == "ok" and "retrieve" in routes:
                after = self.call(routes["retrieve"], item)
                if after.status != 404:
                    outcome = f"the record still answers with {after.status} after the delete"
                else:
                    self.report.replies += 1
                    wrong = self.validator.wrong(routes["retrieve"].op, 404, after.body)
                    if wrong:
                        outcome = f"the 404 does not fit the documented error schema: {wrong}"
                    else:
                        self.report.valid += 1
            result.steps["delete"] = outcome
        return result

    def change_for(self, route: Route, collection: Collection) -> dict:
        """A request that changes one plain field, with whatever else the operation requires."""
        schema = self.record_schema(route)
        top = self.spec.object_variant(schema) if schema else None
        if top is None:
            return {}
        properties = top[1].get("properties") or {}
        change = {
            name: self.value_for(collection, name, properties[name])
            for name in top[1].get("required") or []
            if name in properties
        }
        name = next(iter(self.writable(route, collection)), None)
        if name is not None:
            value = self.plain_value(collection, name, properties[name], second=True)
            if self.app.field_for(collection, name) in self.app.references(collection):
                pass
            elif isinstance(value, bool):
                value = not value
            elif isinstance(value, int | float):
                value = value + 1
            elif isinstance(value, str) and "check" in value:
                value = value.replace("check", "again")
            change[name] = value
        return change

    def run(self) -> Report:
        by_collection: dict[str, dict[str, Route]] = {}
        for route in self.app.plan.routes:
            if route.mode == STATEFUL and route.collection is not None:
                by_collection.setdefault(route.collection.path, {}).setdefault(route.kind, route)
        for path in sorted(by_collection):
            self.report.results.append(self.cycle(self.app.plan.collections[path], by_collection[path]))
        self.report.unreadable = self.validator.unreadable
        return self.report


def run(spec: Spec, hints: dict | None = None, independent: bool = True) -> Report:
    return Checker(spec, hints, independent).run()
