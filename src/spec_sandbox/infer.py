"""Work out, from the paths and schemas alone, which operations create, read, change and delete records.

A spec says what each call takes and returns. It does not say that POST /customers adds a record which
GET /customers/{id} then returns. This module infers that from the shape of the paths and the responses,
and says so for every operation it could not place.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .spec import Operation, Spec, types_of

STATEFUL, ECHO, CANNED, REFUSED = "stateful", "echo", "canned", "refused"
LIST_KEYS = ("data", "results", "items", "records", "values", "value", "entries", "list", "objects", "rows")
ID_SUFFIXES = ("gid", "uuid", "guid", "sid", "id", "key", "number", "code", "slug")
ID_NAMES = ("id", "gid", "uuid", "guid", "sid")


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).lower())


def segments(path: str) -> list[str]:
    """The parts of a path that say where a record sits.

    Two things in a path say nothing about that and are left out: a #fragment, which Box uses to tell two
    operations on one path apart, and a .json ending, which Twilio puts on every path.
    """
    parts = [s for s in path.split("#")[0].split("/") if s]
    if parts and parts[-1].endswith(".json"):
        parts[-1] = parts[-1][: -len(".json")]
    return parts


def is_param(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}") and segment.count("{") == 1


def shape(path: str) -> str:
    """A path with the names of its values left out, so /dashboard/{id} and /dashboard/{dashboardId} agree."""
    return "/" + "/".join("{}" if is_param(part) else part for part in segments(path))


def path_params(path: str) -> list[str]:
    return re.findall(r"\{([^}]+)\}", path)


@dataclass
class Collection:
    """A set of records the sandbox keeps: /customers with /customers/{id}."""

    path: str
    item_path: str | None
    id_param: str | None
    id_field: str
    table: str
    resource: dict
    name: str
    parents: list[str] = field(default_factory=list)
    kinds: set[str] = field(default_factory=set)

    @property
    def writable(self) -> bool:
        return bool(self.kinds & {"create", "update", "delete"})

    @property
    def named(self) -> list[str]:
        """The path of one record, in parts. Its value names are the ones the sandbox stores under."""
        return segments(self.item_path or self.path)

    def by_stored_names(self, parents: dict) -> dict:
        """Parent values given under the names the collection path uses, under the stored names."""
        written = [part[1:-1] for part in segments(self.path) if is_param(part)]
        alias = dict(zip(written, self.parents, strict=False))
        return {alias.get(name, name): value for name, value in parents.items()}


@dataclass
class Route:
    """What the sandbox does for one operation."""

    op: Operation
    kind: str
    mode: str
    collection: Collection | None = None
    wrap: tuple[str, bool] | None = None
    unwrap: tuple[str, bool] | None = None
    items_key: str | None = None
    items: dict | None = None
    note: str = ""

    def __post_init__(self):
        pattern = "".join(
            f"(?P<{re.sub(r'[^A-Za-z0-9_]', '_', part[1:-1])}>[^/]+?)" if is_param(part) else re.escape(part)
            for part in re.split(r"(\{[^}]+\})", self.op.path.split("#")[0])
        )
        self.regex = re.compile(pattern + "/?")
        self.names = {re.sub(r"[^A-Za-z0-9_]", "_", n): n for n in path_params(self.op.path)}
        self.literals = sum(1 for s in segments(self.op.path) if "{" not in s)
        self.own = {name: name for name in path_params(self.op.path)}
        if self.collection is not None:
            self._use_names_of(self.collection)

    def _use_names_of(self, collection: Collection) -> None:
        """Give this path's values the names the collection uses for the same places in the path.

        /dashboard/{dashboardId}/gadget and /dashboard/{id} name one value two ways. Records are stored
        under one set of names, those of the path of a single record, so every route to the collection
        reports its values by those.
        """
        named = collection.named
        for index, part in enumerate(segments(self.op.path)):
            if is_param(part) and index < len(named) and is_param(named[index]):
                self.own[part[1:-1]] = named[index][1:-1]
                self.names[re.sub(r"[^A-Za-z0-9_]", "_", part[1:-1])] = named[index][1:-1]

    def address(self, values: dict) -> str:
        """The path of this operation with its values filled in, given under the collection's names."""
        path = self.op.path.split("#")[0]
        for own, name in self.own.items():
            if name in values:
                path = path.replace("{" + own + "}", str(values[name]))
        return path


def _scalar(spec: Spec, node) -> bool:
    kinds: set[str] = set()
    for variant in spec.variants(spec.schema(node)):
        kinds |= types_of(variant)
    return bool(kinds & {"string", "integer", "number"}) and not kinds & {"object", "array"}


def id_field(spec: Spec, schema: dict, param: str | None) -> tuple[str, int] | None:
    """The property that holds a record's id, and how sure the match is (3 exact name, 2 suffix, 1 by custom)."""
    properties = schema.get("properties") or {}
    by_norm: dict[str, str] = {}
    for name in properties:
        by_norm.setdefault(norm(name), name)
    wanted: list[tuple[str, int]] = []
    if param:
        wanted.append((norm(param), 3))
        for suffix in ID_SUFFIXES:
            if norm(param).endswith(suffix) and norm(param) != suffix:
                wanted.append((suffix, 2))
                break
    wanted += [(name, 1) for name in ID_NAMES]
    for name, rank in wanted:
        found = by_norm.get(name)
        if found and _scalar(spec, properties[found]):
            return found, rank
    return None


@dataclass
class Found:
    wrap: tuple[str, bool] | None
    node: dict
    ref: str | None
    schema: dict
    id_field: str
    rank: int


def find_resource(spec: Spec, node, param: str | None) -> Found | None:
    """Where the record sits in a response: the body itself, or one property down (data, Invoices)."""
    if not isinstance(node, dict):
        return None
    top = spec.object_variant(node)
    if top is None:
        return None
    ref, schema = top
    direct = id_field(spec, schema, param)
    if direct:
        return Found(None, {"$ref": ref} if ref else schema, ref, schema, *direct)
    best: Found | None = None
    properties = schema.get("properties") or {}
    for key, sub in properties.items():
        inner_node = spec.items_of(sub)
        many = inner_node is not None
        inner = spec.object_variant(inner_node if many else sub)
        if inner is None:
            continue
        found = id_field(spec, inner[1], param)
        if not found:
            continue
        rank = found[1] * 2 + (1 if len(properties) == 1 else 0)
        if best is None or rank > best.rank:
            inner_ref = inner[0]
            best = Found(
                (key, many), {"$ref": inner_ref} if inner_ref else inner[1], inner_ref, inner[1], found[0], rank
            )
    return best


def find_list(spec: Spec, node, name: str, id_name: str | None) -> tuple[str | None, dict] | None:
    """Where the records sit in a list response: the body itself, or an array property of it."""
    if not isinstance(node, dict):
        return None
    items = spec.items_of(node)
    if items is not None:
        return (None, items) if spec.object_variant(items) else None
    top = spec.object_variant(node)
    if top is None:
        return None
    arrays = []
    for key, sub in (top[1].get("properties") or {}).items():
        inner = spec.items_of(sub)
        if inner is not None and spec.object_variant(inner):
            arrays.append((key, inner))
    if not arrays:
        return None

    def rank(entry):
        key, inner = entry
        has_id = id_name is not None and id_name in (spec.object_variant(inner)[1].get("properties") or {})
        named = norm(key) in LIST_KEYS or norm(key) == norm(name)
        return (has_id, named)

    return max(arrays, key=rank)


class Plan:
    """Every operation of a spec with what the sandbox does for it."""

    def __init__(self, spec: Spec, hints: dict | None = None):
        self.spec = spec
        self.hints = hints or {}
        self.routes: list[Route] = []
        self.collections: dict[str, Collection] = {}
        self._by_path: dict[str, dict[str, Operation]] = {}
        for op in spec.operations():
            self._by_path.setdefault(op.path, {})[op.method] = op
        self._build()

    # -- inference -------------------------------------------------------------------------------

    def _build(self):
        placed: set[str] = set()
        item_paths: dict[str, list[str]] = {}  # the shape of a collection path, and the paths of one record in it
        written: dict[str, str] = {}  # the same shape, and the collection path as the spec writes it
        for path in self._by_path:
            parts = segments(path)
            if not parts:
                continue
            if is_param(parts[-1]):
                item_paths.setdefault(shape("/" + "/".join(parts[:-1])), []).append(path)
            elif "{" not in parts[-1]:
                written.setdefault(shape(path), path)
        for key in sorted(set(written) | set(item_paths), key=lambda k: (k.count("/"), k)):
            if key == "/" or key.endswith("{}"):
                continue
            items = item_paths.get(key, [])
            path = written.get(key) or "/" + "/".join(segments(items[0])[:-1])
            self._collection(path, items, placed)
        self._by_item = {shape(c.item_path): c for c in self.collections.values() if c.item_path}
        for ops in self._by_path.values():
            for op in ops.values():
                if op.key not in placed:
                    self.routes.append(self._other(op))
        self.routes.sort(key=lambda r: (-r.literals, r.op.path, r.op.method))

    def _collection(self, path: str, items: list[str], placed: set[str]):
        spec = self.spec
        here = self._by_path.get(path, {})
        item_path = max(
            items,
            key=lambda p: (len(self._by_path[p]), "GET" in self._by_path[p], norm(p).endswith("id")),
            default=None,
        )
        there = self._by_path.get(item_path, {}) if item_path else {}
        param = segments(item_path)[-1][1:-1] if item_path else None
        retrieve = there.get("GET")
        creates = [here[m] for m in ("POST", "PUT") if m in here]
        name = segments(path)[-1]

        found = find_resource(spec, retrieve.success()[1], param) if retrieve else None
        if found is None:
            for op in creates:
                found = find_resource(spec, op.success()[1], param)
                if found:
                    break
        listing = None
        if "GET" in here:
            listing = find_list(spec, here["GET"].success()[1], name, found.id_field if found else None)
        if found is None and listing and creates:
            inner = spec.object_variant(listing[1])
            got = id_field(spec, inner[1], param)
            if got:
                found = Found(None, listing[1], inner[0], inner[1], *got)
        if found is None or not (retrieve or (listing and creates)):
            return

        collection = Collection(
            path=path,
            item_path=item_path,
            id_param=param,
            id_field=found.id_field,
            table=found.ref or path,
            resource=found.node,
            name=name,
        )
        named = collection.named
        collection.parents = [named[i][1:-1] for i, part in enumerate(segments(path)) if is_param(part)]
        override = (self.hints.get("collections") or {}).get(path) or {}
        if override.get("id_field"):
            collection.id_field = override["id_field"]

        def add(op: Operation, kind: str, **more):
            route = Route(op, kind, STATEFUL, collection, **more)
            content, _ = op.body()
            if kind in ("create", "update") and content and "json" not in content and "form-urlencoded" not in content:
                route.mode, route.note = REFUSED, f"the request body is {content}, which the sandbox does not read"
            elif op.success()[2]:
                route.mode, route.note = REFUSED, "the response is not JSON"
            else:
                collection.kinds.add(kind)
            self.routes.append(route)
            placed.add(op.key)

        if retrieve:
            add(retrieve, "retrieve", wrap=found.wrap)
        if listing and "GET" in here:
            inner = spec.object_variant(listing[1])
            if collection.id_field in (inner[1].get("properties") or {}):
                add(here["GET"], "list", items_key=listing[0], items=listing[1])
        for op in creates:
            status, schema, _ = op.success()
            made = find_resource(spec, schema, param) if schema else None
            if schema is None or (made and made.id_field == collection.id_field):
                add(op, "create", wrap=made.wrap if made else None, unwrap=self._unwrap(op, made))
        for method in ("POST", "PUT", "PATCH"):
            op = there.get(method)
            if op is None:
                continue
            status, schema, _ = op.success()
            made = find_resource(spec, schema, param) if schema else None
            if schema is None or (made and made.id_field == collection.id_field):
                add(op, "update", wrap=made.wrap if made else None, unwrap=self._unwrap(op, made))
        if "DELETE" in there:
            op = there["DELETE"]
            made = find_resource(spec, op.success()[1], param)
            add(op, "delete", wrap=made.wrap if made else None)
        self.collections[path] = collection

    def _unwrap(self, op: Operation, made: Found | None) -> tuple[str, bool] | None:
        """Whether the request carries the record one property down, as its response does."""
        _, schema = op.body()
        if not schema:
            return None
        top = self.spec.object_variant(schema)
        if top is None:
            return None
        properties = top[1].get("properties") or {}
        if made and made.wrap and made.wrap[0] in properties:
            key = made.wrap[0]
            return key, self.spec.items_of(properties[key]) is not None
        if len(properties) == 1:
            ((key, sub),) = properties.items()
            if self.spec.items_of(sub) is None and self.spec.object_variant(sub):
                inner = self.spec.object_variant(sub)[1]
                if inner.get("properties") and norm(key) in ("data", "body", "record", "attributes"):
                    return key, False
        return None

    def _other(self, op: Operation) -> Route:
        """An operation that is not create, read, change or delete on a collection."""
        status, schema, not_json = op.success()
        owner = self._owner(op.path)
        if not_json:
            return Route(op, "other", REFUSED, note="the response is not JSON")
        if owner and op.method != "GET":
            made = find_resource(self.spec, schema, owner.id_param) if schema else None
            same = made is not None and (made.ref or op.path) == owner.table
            if same or (schema is None and (self.hints.get("effects") or {}).get(op.key)):
                return Route(
                    op,
                    "action",
                    ECHO,
                    owner,
                    wrap=made.wrap if made else None,
                    note="returns the stored record; what the action changes is not in the spec",
                )
        return Route(op, "other", CANNED, note="answers from the response schema and keeps nothing")

    def _owner(self, path: str) -> Collection | None:
        """The collection whose record a longer path acts on: /invoices/{id}/pay acts on /invoices."""
        parts = segments(path)
        for cut in range(len(parts) - 1, 0, -1):
            collection = self._by_item.get(shape("/" + "/".join(parts[:cut])))
            if collection is not None and collection.kinds:
                return collection
        return None

    # -- lookups ---------------------------------------------------------------------------------

    def match(self, method: str, path: str) -> tuple[Route | None, dict[str, str], bool]:
        """The route for a request, its path values, and whether the path exists under another method."""
        known = False
        for route in self.routes:
            hit = route.regex.fullmatch(path)
            if not hit:
                continue
            known = True
            if route.op.method == method:
                return route, {route.names[k]: v for k, v in hit.groupdict().items()}, True
        return None, {}, known

    def parent_of(self, collection: Collection, param: str) -> Collection | None:
        """The collection a path value names: {customer} in /customers/{customer}/tax_ids."""
        named = collection.named
        if "{" + param + "}" not in named:
            return None
        prefix = "/" + "/".join(named[: named.index("{" + param + "}") + 1])
        other = self._by_item.get(shape(prefix))
        return other if other is not collection else None

    def counts(self) -> dict[str, int]:
        out = {STATEFUL: 0, ECHO: 0, CANNED: 0, REFUSED: 0}
        for route in self.routes:
            out[route.mode] += 1
        return out
