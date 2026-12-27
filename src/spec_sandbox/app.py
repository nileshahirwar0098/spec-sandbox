"""Answer one request: find the operation, check the request, then read or change the records."""

from __future__ import annotations

import copy
import hashlib
import json
import random
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import paging as pages
from .auth import Auth
from .infer import CANNED, ECHO, REFUSED, STATEFUL, Collection, Plan, Route, norm
from .spec import FORM, Operation, Spec, SpecError
from .store import Faults, Store
from .synth import MISSING, Builder
from .validate import form, problems, typed

WRITES = ("POST", "PUT", "PATCH", "DELETE")
MESSAGE = ("message", "detail", "errormessage", "errordescription", "description", "title", "msg", "error")
STATUS_NAMES = {"status", "statuscode", "httpstatus", "httpstatuscode"}
FIELD_NAMES = {"param", "field", "parameter"}
KEYWORDS = {
    400: ("invalid", "validation", "bad"),
    401: ("auth", "credential", "token", "invalid"),
    403: ("forbidden", "permission", "invalid"),
    404: ("notfound", "missing", "invalid"),
    409: ("conflict", "exists", "duplicate", "invalid"),
    422: ("validation", "unprocessable", "invalid"),
    429: ("ratelimit", "toomany", "throttl", "rate", "invalid"),
}
SERVER = ("api", "server", "internal")


@dataclass
class Request:
    method: str
    target: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""


@dataclass
class Response:
    status: int
    body: object = None
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0


class Problem(Exception):
    """A request the sandbox answers with an error."""

    def __init__(self, status: int, message: str, field: str | None = None, headers=None, words=()):
        super().__init__(message)
        self.status, self.message, self.field = status, message, field
        self.headers, self.words = headers or {}, tuple(words)


def put(target: dict, path: tuple, value) -> None:
    for part in path[:-1]:
        target = target.setdefault(part, {})
    target[path[-1]] = value


def same(stored, wanted) -> bool:
    if isinstance(stored, dict):
        stored = next((stored[k] for k in ("id", "gid", "uuid") if k in stored), None)
    if isinstance(stored, bool) or isinstance(wanted, bool):
        return str(stored).lower() == str(wanted).lower()
    return str(stored) == str(wanted)


HINTS = ("collections", "effects", "order", "references")
COLLECTION_HINTS = ("id_field", "id_prefix", "order", "defaults")
ORDERS = ("oldest_first", "newest_first")


class App:
    def __init__(
        self,
        spec: Spec,
        hints: dict | None = None,
        key: str = "sandbox-key",
        ttl: int = 3600,
        clock=time.time,
        rng: random.Random | None = None,
        always_auth: bool = False,
        state: str | None = None,
        seed: dict | None = None,
        loose_refs: bool = False,
        strict: bool = False,
    ):
        self.spec = spec
        self.strict = strict
        self.hints = hints or {}
        self.plan = Plan(spec, self.hints)
        self.rng = rng or random.Random()
        self.builder = Builder(spec, clock, self.rng)
        self.builder.lookup = self._known
        self.auth = Auth(spec, key=key, ttl=ttl, clock=clock, rng=self.rng, always=always_auth)
        self.faults = Faults(clock)
        self.store = Store()
        self.state = state
        self.lock = threading.RLock()
        self._pagings: dict[str, pages.Paging] = {}
        self._references: dict[str, dict[str, list[Collection]]] = {}
        self._spellings: dict[str, dict[str, str]] = {}
        self.loose_refs = loose_refs or self.hints.get("references") == "loose"
        self._check_hints()
        self.common_error = self._common_error()
        if seed:
            self.seed(seed)
        self.store.mark_seed()
        if state and Path(state).exists():
            self.store.read(state)

    def _hint(self, collection: Collection, name: str):
        return ((self.hints.get("collections") or {}).get(collection.path) or {}).get(name)

    def _check_hints(self) -> None:
        """A hint that names nothing in the spec is a mistake, so it stops the sandbox before it serves."""
        hints = self.hints
        for key in hints:
            if key not in HINTS:
                raise SpecError(f"unknown hint {key!r}: the hints are {', '.join(HINTS)}")
        if hints.get("order", ORDERS[0]) not in ORDERS:
            raise SpecError(f"hint order must be one of: {', '.join(ORDERS)}")
        if hints.get("references", "strict") not in ("strict", "loose"):
            raise SpecError("hint references must be strict or loose")
        for path, about in (hints.get("collections") or {}).items():
            collection = self.plan.collections.get(path)
            if collection is None or not isinstance(about, dict):
                raise SpecError(f"hint for {path}: the spec has no collection at that path")
            for key in about:
                if key not in COLLECTION_HINTS:
                    raise SpecError(f"hint for {path}: unknown setting {key!r}")
            if about.get("order", ORDERS[0]) not in ORDERS:
                raise SpecError(f"hint for {path}: order must be one of: {', '.join(ORDERS)}")
            self._fields_exist(collection, about.get("defaults", {}), f"hint for {path}: defaults")
        operations = {route.op.key: route for route in self.plan.routes}
        for key, about in (hints.get("effects") or {}).items():
            route = operations.get(key)
            if route is None:
                raise SpecError(f"effect hint for {key}: the spec has no such operation")
            if route.mode != ECHO:
                raise SpecError(
                    f"effect hint for {key}: only an action on a record takes one, and this is {route.mode}"
                )
            if not isinstance(about, dict) or set(about) != {"set"}:
                raise SpecError(f'effect hint for {key}: write it as {{"set": {{field: value}}}}')
            self._fields_exist(route.collection, about["set"], f"effect hint for {key}: set")

    def _fields_exist(self, collection: Collection, values, where: str) -> None:
        if not isinstance(values, dict):
            raise SpecError(f"{where} must be an object of field and value")
        properties = self._properties(collection)
        for name, value in values.items():
            if name not in properties:
                raise SpecError(f"{where} names {name!r}, which {collection.name} records do not have")
            if self.builder.take(properties[name], copy.deepcopy(value)) is MISSING:
                raise SpecError(f"{where} gives {name!r} a value its schema does not allow")

    # -- entry -----------------------------------------------------------------------------------

    def handle(self, request: Request) -> Response:
        with self.lock:
            parts = urlsplit(request.target)
            path = parts.path or "/"
            query = form(parts.query)
            headers = {k.lower(): v for k, v in request.headers.items()}
            method = request.method.upper()
            if path in self.auth.token_paths and method == "POST":
                status, body = self.auth.token(self._loose_body(headers, request.body), headers)
                return Response(status, body, {"Cache-Control": "no-store"})
            if path in self.auth.authorize_paths and method == "GET":
                status, body, extra = self.auth.authorize(query)
                return Response(status, body or None, extra)
            if path == "/_sandbox" or path.startswith("/_sandbox/"):
                return self._control(method, path.rstrip("/"), request.body)
            return self._api(method, path, query, headers, request.body)

    @staticmethod
    def _loose_body(headers: dict[str, str], raw: bytes) -> dict:
        text = raw.decode("utf-8", "replace")
        if "json" in headers.get("content-type", ""):
            try:
                found = json.loads(text or "{}")
                return found if isinstance(found, dict) else {}
            except ValueError:
                return {}
        return form(text)

    def _api(self, method: str, path: str, query: dict, headers: dict[str, str], raw: bytes) -> Response:
        route, params, known = self.plan.match(method, path)
        base = self.spec.base_path
        if route is None and base and (path == base or path.startswith(base + "/")):
            route, params, also = self.plan.match(method, path[len(base) :] or "/")
            known = known or also
        if route is None:
            if known:
                return self.error(None, 405, f"{method} is not an operation on {path}.")
            return self.error(None, 404, f"No operation in the spec matches {method} {path}.")
        try:
            return self._serve(route, params, method, path, query, headers, raw)
        except Problem as problem:
            return self.error(route.op, problem.status, problem.message, problem.field, problem.headers, problem.words)

    def _serve(self, route: Route, params: dict, method: str, path: str, query: dict, headers: dict, raw: bytes):
        op = route.op
        who = self.auth.identity(headers, query)
        wait = self.faults.limited(who)
        if wait is not None:
            raise Problem(429, "Too many requests. Wait and try again.", headers={"Retry-After": str(wait)})
        delay = 0.0
        early = self.faults.pick(method, path, op.path, op.operation_id, after_write=False)
        if early:
            if early["status"] is not None:
                return self._faulted(op, early)
            delay = early["delay_ms"] / 1000
        why = self.auth.refuse(op, headers, query)
        if why:
            raise Problem(401, why, headers={"WWW-Authenticate": "Bearer"})
        write = method in WRITES
        key = headers.get("idempotency-key") if method in ("POST", "PUT", "PATCH") else None
        body = None
        try:
            if route.mode == REFUSED:
                raise Problem(501, f"The sandbox does not serve {op.key}: {route.note}. Nothing was changed.")
            if self.strict and write and self.unmodelled(route):
                raise Problem(501, f"The sandbox does not model what {op.key} changes. Nothing was changed.")
            args = self._query(op, query)
            body, is_form, found = self._body(op, headers, raw)
            if found:
                where, what = found[0]
                raise Problem(self._invalid(op), f"{where} {what}.".strip(), field=where or None)
            if key:
                kept = self.store.replays.get(f"{who}|{key}")
                if kept is not None:
                    mark = hashlib.sha256(raw).hexdigest()
                    if kept["mark"] != mark or kept["operation"] != op.key:
                        raise Problem(
                            self._documented(op, 409, 400),
                            "This Idempotency-Key was used before with a different request.",
                            words=("idempotency", "conflict"),
                        )
                    self._log(route, method, path, body, kept["status"], key, replayed=True)
                    self._persist()
                    extra = {"Idempotent-Replayed": "true", "Sandbox-Mode": route.mode}
                    return Response(kept["status"], copy.deepcopy(kept["body"]), extra)
            late = self.faults.pick(method, path, op.path, op.operation_id, after_write=True) if write else None
            reply, applied = self._dispatch(route, params, args, body, is_form)
        except Problem as problem:
            if write:
                self._log(route, method, path, body, problem.status, key, error=problem.message)
                self._persist()
            raise
        reply.headers.setdefault("Sandbox-Mode", route.mode)
        reply.delay = delay
        if write:
            self._log(route, method, path, body, reply.status, key, applied=applied, fault=late)
            if key:
                self.store.replays[f"{who}|{key}"] = {
                    "mark": hashlib.sha256(raw).hexdigest(),
                    "operation": op.key,
                    "status": reply.status,
                    "body": copy.deepcopy(reply.body),
                }
            self._persist()
            if late:
                return self._faulted(op, late)
        return reply

    def unmodelled(self, route: Route) -> bool:
        """A write the sandbox would answer without keeping what it changes."""
        if route.op.method not in WRITES:
            return False
        if route.mode == ECHO:
            return not (self.hints.get("effects") or {}).get(route.op.key)
        return route.mode == CANNED

    # -- reading the request ---------------------------------------------------------------------

    def _documented(self, op: Operation, *statuses: int) -> int:
        """The first of these statuses the operation documents, else the last."""
        replies = op.raw.get("responses") or {}
        return next((s for s in statuses if str(s) in replies), statuses[-1])

    def _invalid(self, op: Operation) -> int:
        return self._documented(op, 422, 400)

    def _query(self, op: Operation, query: dict) -> dict:
        out = dict(query)
        for name, param in op.query().items():
            schema = param.get("schema") or {}
            if name in query:
                value = typed(self.spec, schema, query[name])
                found = problems(self.spec, schema, value, name)
                if found:
                    raise Problem(self._invalid(op), f"{found[0][0]} {found[0][1]}.", field=name)
                out[name] = value
            elif param.get("required"):
                raise Problem(self._invalid(op), f"{name} is required.", field=name)
        return out

    def _body(self, op: Operation, headers: dict[str, str], raw: bytes) -> tuple[object, bool, list]:
        """The request body as data, whether it came as a form, and what is wrong with it."""
        content, schema = op.body()
        kind = headers.get("content-type", "").split(";")[0].strip().lower()
        text = raw.decode("utf-8", "replace")
        is_form = False
        if not text.strip():
            value = {}
        elif kind == FORM or (not kind and content == FORM):
            value, is_form = form(text), True
        else:
            try:
                value = json.loads(text)
            except ValueError:
                if content != FORM:
                    raise Problem(400, "The body is not valid JSON.") from None
                value, is_form = form(text), True
        if schema is None:
            return value, is_form, []
        if is_form:
            value = typed(self.spec, schema, value)
        return value, is_form, problems(self.spec, schema, value)

    # -- records ---------------------------------------------------------------------------------

    def _dispatch(self, route: Route, params: dict, args: dict, body, is_form: bool) -> tuple[Response, bool]:
        if route.mode == CANNED:
            return self._canned(route), False
        self._parents(route.collection, params)
        handler = {
            "list": self._list,
            "create": self._create,
            "retrieve": self._retrieve,
            "update": self._update,
            "delete": self._delete,
            "action": self._action,
        }[route.kind]
        return handler(route, params, args, body, is_form)

    def _known(self, key) -> dict | None:
        """The stored record with this id, when exactly one table has one."""
        rows = [rows[str(key)] for rows in self.store.tables.values() if str(key) in rows]
        return rows[0]["data"] if len(rows) == 1 else None

    def _properties(self, collection: Collection) -> dict:
        return self.spec.object_variant(collection.resource)[1].get("properties") or {}

    def field_for(self, collection: Collection, name: str) -> str:
        """The record's name for a field a client sends. Twilio takes FriendlyName and returns friendly_name."""
        properties = self._properties(collection)
        if name in properties:
            return name
        if collection.path not in self._spellings:
            found: dict[str, str] = {}
            for known in properties:
                found.setdefault(norm(known), known)
            self._spellings[collection.path] = found
        return self._spellings[collection.path].get(norm(name), name)

    def _named(self, collection: Collection, given: dict) -> dict:
        """What a client sent, under the record's names for those fields."""
        out: dict = {}
        for name, value in given.items():
            field = self.field_for(collection, name)
            out[name if field in given or field in out else field] = value
        return out

    def references(self, collection: Collection) -> dict[str, list[Collection]]:
        """Fields that hold the id of another record the sandbox keeps and a client can create.

        The spec shows them as "an id, or the record itself": anyOf of a string and a reference to the
        other record's schema. Only those are checked, since for them the spec names the target.
        """
        if collection.path not in self._references:
            creatable: dict[str, Collection] = {}
            for other in self.plan.collections.values():
                if "create" in other.kinds:
                    creatable.setdefault(other.table, other)
            found: dict[str, list[Collection]] = {}
            for name, sub in self._properties(collection).items():
                written = self.spec.deref(sub) or {}
                alternatives = written.get("anyOf") or written.get("oneOf") or []
                bare = any(
                    {"string", "integer"} & set(pages._kinds(self.spec, a)) for a in alternatives if "$ref" not in a
                )
                targets = [creatable[a["$ref"]] for a in alternatives if a.get("$ref") in creatable]
                if bare and targets and name != collection.id_field:
                    found[name] = targets
            self._references[collection.path] = found
        return self._references[collection.path]

    def _dangling(self, collection: Collection, given: dict, op: Operation | None) -> None:
        """Refuse a write that names a record which does not exist, as the API it stands in for would."""
        if self.loose_refs:
            return
        for name, targets in self.references(collection).items():
            value = given.get(name)
            if isinstance(value, bool) or not isinstance(value, str | int) or value == "":
                continue
            if not any(self.store.get(target.table, value) is not None for target in targets):
                status = self._documented(op, 400, 404, 422, 400) if op else 400
                raise Problem(
                    status, f"No such {targets[0].name} record: {str(value)!r}.", field=name, words=("missing",)
                )

    def _parents(self, collection: Collection, params: dict) -> None:
        for name in collection.parents:
            parent = self.plan.parent_of(collection, name)
            if parent is None or not parent.kinds or name not in params:
                continue
            if self.store.get(parent.table, params[name]) is None:
                raise Problem(404, f"No {parent.name} record has {parent.id_field} {params[name]!r}.", field=name)

    def _parent_field(self, collection: Collection, param: str) -> str | None:
        """The property of a nested record that names its parent: customer for {customer}."""
        by_norm = {norm(name): name for name in self._properties(collection)}
        key = norm(param)
        stem = next((key[: -len(s)] for s in ("gid", "uuid", "id") if key.endswith(s) and key != s), key)
        for wanted in (key, stem, stem + "id", stem + "gid"):
            if wanted in by_norm and wanted != norm(collection.id_field):
                return by_norm[wanted]
        return None

    def _inside(self, collection: Collection, row: dict, params: dict) -> bool:
        for name in collection.parents:
            if name not in params or row["parents"].get(name) == params[name]:
                continue
            owner = self._parent_field(collection, name)
            if owner is None or not same(row["data"].get(owner), params[name]):
                return False
        return True

    def _find(self, collection: Collection, key, params: dict) -> dict:
        row = self.store.get(collection.table, key)
        if row is None or not self._inside(collection, row, params):
            message = f"No {collection.name} record has {collection.id_field} {str(key)!r}."
            raise Problem(404, message, field=collection.id_field)
        return row

    def _insert(self, collection: Collection, given: dict, params: dict, op: Operation | None = None) -> dict:
        properties = self._properties(collection)
        given = self._named(collection, given)
        key = given.get(collection.id_field)
        if key is None or key == "":
            prefix = self._hint(collection, "id_prefix") or ""
            serial = self.store.next_serial(collection.table)
            key = self.builder.new_id(properties.get(collection.id_field) or {}, serial, prefix)
            if self.store.get(collection.table, key) is not None:
                raise Problem(409, f"Every {collection.id_field} a {collection.name} record may have is in use.")
        elif self.store.get(collection.table, key) is not None:
            status = self._documented(op, 409, 400) if op else 409
            message = f"A {collection.name} record with {collection.id_field} {str(key)!r} already exists."
            raise Problem(status, message, field=collection.id_field, words=("exists", "duplicate", "conflict"))
        self._dangling(collection, given, op)
        seed = {**copy.deepcopy(self._hint(collection, "defaults") or {}), **given}
        seed[collection.id_field] = key
        parents = {}
        for name in collection.parents:
            if name not in params:
                continue
            parents[name] = params[name]
            owner = self._parent_field(collection, name)
            if owner and owner not in seed:
                seed[owner] = typed(self.spec, properties[owner], params[name])
        data = self.builder.record(collection.resource, seed)
        data.setdefault(collection.id_field, key)  # a record is found by its id, whatever the schema says of it
        self.store.put(collection.table, key, data, parents)
        return data

    def _change(self, collection: Collection, row: dict, given: dict, method: str, is_form: bool, op=None) -> dict:
        properties = self._properties(collection)
        given = self._named(collection, given)
        self._dangling(collection, given, op)
        old = row["data"]
        merged = {}
        for name, value in given.items():
            if name == collection.id_field:
                continue
            before = old.get(name)
            sub = properties.get(name)
            if is_form and value == "" and sub is not None and self.spec.nullable(self.spec.schema(sub)):
                value = None
            elif isinstance(value, dict) and isinstance(before, dict) and method != "PUT":
                value = {k: v for k, v in {**before, **value}.items() if not (is_form and v == "")}
            merged[name] = value
        row["data"] = self.builder.record(collection.resource, merged, old=old)
        return row["data"]

    def _unwrapped(self, route: Route, body) -> list:
        if route.unwrap is None or not isinstance(body, dict) or route.unwrap[0] not in body:
            return [body]
        inner = body[route.unwrap[0]]
        return list(inner) if route.unwrap[1] and isinstance(inner, list) else [inner]

    def _shaped(self, route: Route, records: list[dict]):
        """The reply body for these records, in the envelope and shape this operation documents."""
        schema = route.op.success()[1]
        if schema is None:
            return None
        if route.wrap:
            key, many = route.wrap
            given = {key: records if many else (records[0] if records else None)}
        else:
            given = records[0] if records else {}
        shaped = self.builder.take(schema, given)
        return given if shaped is MISSING else shaped

    def _create(self, route: Route, params: dict, args: dict, body, is_form: bool):
        made = []
        for given in self._unwrapped(route, body):
            if not isinstance(given, dict):
                raise Problem(self._invalid(route.op), "A record must be a JSON object.")
            made.append(self._insert(route.collection, given, params, route.op))
        return Response(route.op.success()[0], self._shaped(route, made)), True

    def _retrieve(self, route: Route, params: dict, args: dict, body, is_form: bool):
        collection = route.collection
        row = self._find(collection, params[collection.id_param], params)
        return Response(route.op.success()[0], self._shaped(route, [row["data"]])), False

    def _update(self, route: Route, params: dict, args: dict, body, is_form: bool):
        collection = route.collection
        row = self._find(collection, params[collection.id_param], params)
        given = self._unwrapped(route, body)[0]
        if not isinstance(given, dict):
            raise Problem(self._invalid(route.op), "A record must be a JSON object.")
        data = self._change(collection, row, given, route.op.method, is_form, route.op)
        return Response(route.op.success()[0], self._shaped(route, [data])), True

    def _delete(self, route: Route, params: dict, args: dict, body, is_form: bool):
        collection = route.collection
        row = self._find(collection, params[collection.id_param], params)
        self.store.drop(collection.table, params[collection.id_param])
        return Response(route.op.success()[0], self._shaped(route, [row["data"]])), True

    def _action(self, route: Route, params: dict, args: dict, body, is_form: bool):
        owner = route.collection
        row = self._find(owner, params[owner.id_param], params)
        effect = ((self.hints.get("effects") or {}).get(route.op.key) or {}).get("set")
        reply = Response(route.op.success()[0])
        if effect:
            row["data"] = self.builder.record(owner.resource, dict(effect), old=row["data"])
            reply.headers["Sandbox-Effect"] = "hint"
        reply.body = self._shaped(route, [row["data"]])
        return reply, bool(effect)

    def paging(self, route: Route) -> pages.Paging:
        if route.op.key not in self._pagings:
            self._pagings[route.op.key] = pages.read(self.spec, route)
        return self._pagings[route.op.key]

    def _list(self, route: Route, params: dict, args: dict, body, is_form: bool):
        collection, op = route.collection, route.op
        properties = self._properties(collection)
        paging = self.paging(route)
        rows = [row for row in self.store.rows(collection.table) if self._inside(collection, row, params)]
        declared = op.query()
        for name, value in args.items():
            held = self.field_for(collection, name)
            is_filter = name in declared and held in properties and name not in paging.names
            if is_filter and not isinstance(value, dict | list):
                rows = [row for row in rows if same(row["data"].get(held), value)]
        order = self._hint(collection, "order") or self.hints.get("order")
        if order == "newest_first":
            rows.reverse()
        try:
            chosen, extras = pages.cut(paging, rows, args, lambda row: str(row["data"].get(collection.id_field)))
        except pages.BadCursor as error:
            raise Problem(self._invalid(op), str(error), field=paging.cursor) from None
        records = [row["data"] for row in chosen]
        status, schema, _ = op.success()
        if route.items_key is None:
            shaped = (self.builder.take(route.items, record) for record in records)
            return Response(status, [s for s in shaped if s is not MISSING]), False
        given = {route.items_key: records}
        for where, value in extras.items():
            put(given, where, value)
        shaped = self.builder.take(schema, given)
        return Response(status, given if shaped is MISSING else shaped), False

    def _canned(self, route: Route) -> Response:
        status, schema, _ = route.op.success()
        if schema is None:
            return Response(status)
        example = route.op.example()
        return Response(status, copy.deepcopy(example) if example is not None else self.builder.sample(schema))

    # -- errors and faults -----------------------------------------------------------------------

    def _common_error(self):
        seen: Counter = Counter()
        nodes: dict[str, dict] = {}
        for route in self.plan.routes:
            for code, reply in (route.op.raw.get("responses") or {}).items():
                if code != "default" and not code.startswith(("4", "5")):
                    continue
                for kind, media in ((self.spec.deref(reply) or {}).get("content") or {}).items():
                    schema = (media or {}).get("schema") if "json" in kind else None
                    if isinstance(schema, dict):
                        key = schema.get("$ref") or json.dumps(schema, sort_keys=True)[:300]
                        seen[key] += 1
                        nodes[key] = schema
        return nodes[seen.most_common(1)[0][0]] if seen else None

    def _error_given(self, node, status: int, message: str, name: str | None, words: tuple, depth: int):
        top = self.spec.object_variant(node)
        if top is None:
            return {}, False
        properties = top[1].get("properties") or {}
        given: dict = {}
        placed = False
        kinds = {key: pages._kinds(self.spec, sub) for key, sub in properties.items()}
        for wanted in MESSAGE:
            hit = next((k for k in properties if norm(k) == wanted and "string" in kinds[k]), None)
            if hit:
                given[hit], placed = message, True
                break
        keywords = words + (KEYWORDS.get(status) or (SERVER if status >= 500 else ("invalid",)))
        for key, sub in properties.items():
            if key in given:
                continue
            numeric_code = norm(key) == "code" and "integer" in kinds[key] and "string" not in kinds[key]
            if numeric_code or (norm(key) in STATUS_NAMES and kinds[key] & {"integer", "number"}):
                given[key] = status
            elif norm(key) in FIELD_NAMES and name and "string" in kinds[key]:
                given[key] = name
            else:
                options = [
                    v for variant in self.spec.variants(self.spec.schema(sub)) for v in variant.get("enum") or []
                    if isinstance(v, str)
                ]  # fmt: skip
                for word in keywords if options else ():
                    chosen = next((o for o in options if word in norm(o)), None)
                    if chosen:
                        given[key] = chosen
                        break
        if not placed and depth < 2:
            for key, sub in properties.items():
                items = self.spec.items_of(sub)
                inner, found = self._error_given(
                    items if items is not None else sub, status, message, name, words, depth + 1
                )
                if found:
                    given[key] = [inner] if items is not None else inner
                    placed = True
                    break
        return given, placed

    def error(self, op: Operation | None, status: int, message: str, name=None, headers=None, words=()) -> Response:
        """An error in the shape the spec documents for this operation, or the spec's usual one."""
        schema = (op.error_schema(status) if op else None) or self.common_error
        body = None
        if schema is not None:
            given, placed = self._error_given(schema, status, message, name, tuple(words), 0)
            if placed:
                shaped = self.builder.take(schema, given)
                body = given if shaped is MISSING else shaped
        if body is None:
            body = {"error": {"status": status, "message": message}}
        extra = {"Sandbox-Mode": "error"}
        extra.update(headers or {})
        return Response(status, body, extra)

    def _faulted(self, op: Operation, fault: dict) -> Response:
        extra = {"Sandbox-Fault": str(fault["id"])}
        if fault["retry_after"] is not None:
            extra["Retry-After"] = str(fault["retry_after"])
        if fault["body"] is not None:
            reply = Response(fault["status"], fault["body"], extra)
        else:
            reply = self.error(op, fault["status"], "Injected fault.", headers=extra)
        reply.delay = fault["delay_ms"] / 1000
        return reply

    # -- journal, seed, control ------------------------------------------------------------------

    def _log(self, route, method, path, body, status, key, applied=False, replayed=False, fault=None, error=None):
        self.store.journal.append(
            {
                "n": len(self.store.journal) + 1,
                "at": self.builder.moment(),
                "method": method,
                "path": path,
                "operation": route.op.operation_id or route.op.key,
                "mode": route.mode,
                "status": fault["status"] if fault else status,
                "applied": bool(applied),
                "replayed": replayed,
                "idempotency_key": key,
                "fault": fault["id"] if fault else None,
                "error": error,
                "request": body,
            }
        )

    def _persist(self) -> None:
        if self.state:
            self.store.save(self.state)

    def seed(self, data: dict) -> dict[str, int]:
        """Add records, given as {collection path: [records]}. A nested record names its parents in _parents."""
        if not isinstance(data, dict):
            raise ValueError("seed data is an object of collection path to a list of records")
        counts = {}
        base = self.spec.base_path
        for path, records in data.items():
            collection = self.plan.collections.get(path) or self.plan.collections.get(path.removeprefix(base))
            if collection is None:
                raise ValueError(f"no collection at {path}")
            if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
                raise ValueError(f"{path} needs a list of records")
            for record in records:
                record = dict(record)
                parents = collection.by_stored_names(record.pop("_parents", None) or {})
                loose, self.loose_refs = self.loose_refs, True
                try:
                    self._insert(collection, record, {k: str(v) for k, v in parents.items()})
                except Problem as problem:
                    raise ValueError(problem.message) from None
                finally:
                    self.loose_refs = loose
            counts[path] = len(records)
        return counts

    def snapshot(self) -> dict:
        records = {}
        for collection in self.plan.collections.values():
            name = collection.table.rsplit("/", 1)[-1]
            records[name] = [row["data"] for row in self.store.rows(collection.table)]
        return {
            "records": {k: v for k, v in records.items() if v},
            "counts": {k: len(v) for k, v in records.items() if v},
        }

    def about(self) -> dict:
        return {
            "spec": {"title": self.spec.title, "version": self.spec.version, "base_path": self.spec.base_path},
            "operations": self.plan.counts(),
            "writes_not_modelled": sum(1 for route in self.plan.routes if self.unmodelled(route)),
            "strict": self.strict,
            "collections": len(self.plan.collections),
            "credentials": {
                "key": self.auth.key,
                "client_id": self.auth.client[0],
                "client_secret": self.auth.client[1],
                "token_paths": sorted(self.auth.token_paths),
                "authorize_paths": sorted(self.auth.authorize_paths),
                "the_spec_asks_for": self.auth.kinds,
            },
            "records": sum(len(rows) for rows in self.store.tables.values()),
            "journal": len(self.store.journal),
        }

    def describe(self) -> list[dict]:
        out = []
        for route in sorted(self.plan.routes, key=lambda r: (r.op.path, r.op.method)):
            entry = {"operation": route.op.key, "id": route.op.operation_id, "mode": route.mode, "kind": route.kind}
            if route.collection is not None:
                entry["collection"] = route.collection.path
            if route.kind == "list" and route.mode == STATEFUL:
                entry["paging"] = self.paging(route).describe()
            if route.mode in (ECHO, CANNED, REFUSED):
                entry["note"] = route.note
            out.append(entry)
        return out

    def _control(self, method: str, path: str, raw: bytes) -> Response:
        try:
            body = json.loads(raw) if raw.strip() else None
        except ValueError:
            return Response(400, {"error": "The body is not valid JSON."})
        route = (method, path)
        try:
            if route == ("GET", "/_sandbox"):
                return Response(200, self.about())
            if route == ("GET", "/_sandbox/plan"):
                return Response(200, {"operations": self.describe()})
            if route == ("GET", "/_sandbox/state"):
                return Response(200, self.snapshot())
            if route == ("POST", "/_sandbox/reset"):
                self.store.reset()
                self.faults.rules.clear()
                self.faults.windows.clear()
                self._persist()
                return Response(200, {"reset": True, "records": sum(len(r) for r in self.store.tables.values())})
            if route == ("POST", "/_sandbox/seed"):
                counts = self.seed(body or {})
                self._persist()
                return Response(200, {"added": counts})
            if route == ("GET", "/_sandbox/journal"):
                return Response(200, {"entries": self.store.journal})
            if route == ("DELETE", "/_sandbox/journal"):
                self.store.journal.clear()
                self._persist()
                return Response(200, {"entries": []})
            if route == ("GET", "/_sandbox/faults"):
                return Response(200, {"faults": self.faults.live()})
            if route == ("POST", "/_sandbox/faults"):
                return Response(201, self.faults.add(body))
            if route == ("DELETE", "/_sandbox/faults"):
                self.faults.rules.clear()
                return Response(200, {"faults": []})
            if route == ("POST", "/_sandbox/tokens/expire"):
                return Response(200, {"expired": self.auth.expire_all()})
            if route == ("PUT", "/_sandbox/rate-limit"):
                if not body:
                    self.faults.limit = None
                else:
                    requests, seconds = body.get("requests"), body.get("seconds", 60)
                    if (
                        not isinstance(requests, int)
                        or requests < 1
                        or not isinstance(seconds, int | float)
                        or seconds <= 0
                    ):
                        raise ValueError("give requests (1 or more) and seconds (above 0)")
                    self.faults.limit = (requests, float(seconds))
                self.faults.windows.clear()
                limit = self.faults.limit
                return Response(200, {"limit": {"requests": limit[0], "seconds": limit[1]} if limit else None})
        except ValueError as error:
            return Response(400, {"error": str(error)})
        return Response(404, {"error": f"No sandbox control at {method} {path}."})
