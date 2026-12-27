"""How a list operation pages, read from its query parameters and its response schema."""

from __future__ import annotations

import base64
from dataclasses import dataclass

from .infer import Route, norm
from .spec import Spec, types_of

SIZE = {"limit", "perpage", "pagesize", "size", "maxresults", "top", "first", "take", "pagelimit"}
AFTER_ID = {"startingafter", "sinceid"}
BEFORE_ID = {"endingbefore"}
TOKEN = {
    "cursor", "after", "pagetoken", "nexttoken", "nextpagetoken", "continuationtoken", "marker",
    "startcursor", "pagecursor", "nextcursor", "continuation",
}  # fmt: skip
PAGE = {"page", "pagenumber", "pagenum", "pageno"}
OFFSET = {"offset", "skip", "start", "startat", "startindex"}
HAS_MORE = {"hasmore", "more", "hasnextpage", "hasnext"}
TOTAL = {"total", "totalcount", "totalresults", "totalitems", "totalsize", "totalrecords"}
NEXT_TOKEN = ("nextcursor", "nextpagetoken", "nexttoken", "nextoffset", "nextmarker")


@dataclass
class Paging:
    style: str = "none"
    size: str | None = None
    default: int | None = None
    cursor: str | None = None
    before: str | None = None
    first_page: int = 1
    next_at: list[str] | None = None
    more_at: list[str] | None = None
    total_at: list[str] | None = None

    @property
    def names(self) -> set[str]:
        return {n for n in (self.size, self.cursor, self.before) if n}

    def describe(self) -> str:
        if self.style == "none":
            return "all records in one reply"
        how = {
            "after_id": f"{self.cursor} takes the id of the last record seen",
            "token": f"{self.cursor} takes the token from the reply before",
            "page": f"{self.cursor} is a page number",
            "offset": f"{self.cursor} is a count of records to skip",
        }[self.style]
        return f"{how}; page size in {self.size}" if self.size else how


def _kinds(spec: Spec, node) -> set[str]:
    out: set[str] = set()
    for variant in spec.variants(spec.schema(node)):
        out |= types_of(variant)
    return out


def _field(spec: Spec, node, names, kinds: set[str], depth: int = 0) -> list[str] | None:
    """The path to the first property, at most two objects down, with one of these names and types."""
    top = spec.object_variant(node)
    if top is None:
        return None
    properties = top[1].get("properties") or {}
    for name, sub in properties.items():
        if norm(name) in names and _kinds(spec, sub) & kinds:
            return [name]
    if depth < 2:
        for name, sub in properties.items():
            if spec.items_of(sub) is None:
                found = _field(spec, sub, names, kinds, depth + 1)
                if found:
                    return [name, *found]
    return None


def read(spec: Spec, route: Route) -> Paging:
    paging = Paging()
    by_kind: dict[str, tuple[str, dict]] = {}
    for name, param in route.op.query().items():
        schema = spec.schema(param.get("schema") or {})
        kinds = _kinds(spec, schema)
        key = norm(name)
        if key in SIZE:
            by_kind.setdefault("size", (name, schema))
        elif key in AFTER_ID:
            by_kind.setdefault("after_id", (name, schema))
        elif key in BEFORE_ID:
            by_kind.setdefault("before", (name, schema))
        elif key in TOKEN or (key in OFFSET and "string" in kinds and "integer" not in kinds):
            by_kind.setdefault("token", (name, schema))
        elif key in PAGE:
            by_kind.setdefault("page", (name, schema))
        elif key in OFFSET:
            by_kind.setdefault("offset", (name, schema))
    if "size" in by_kind:
        paging.size, schema = by_kind["size"]
        if isinstance(schema.get("default"), int):
            paging.default = schema["default"]
    for style in ("after_id", "token", "page", "offset"):
        if style in by_kind:
            paging.style, paging.cursor = style, by_kind[style][0]
            if style == "page" and by_kind[style][1].get("minimum") == 0:
                paging.first_page = 0
            break
    if "before" in by_kind and paging.style == "after_id":
        paging.before = by_kind["before"][0]
    if paging.style == "none" and paging.size:
        paging.style = "offset"
    reply = route.op.success()[1]
    if reply is not None and route.items_key is not None:
        paging.more_at = _field(spec, reply, HAS_MORE, {"boolean"})
        paging.total_at = _field(spec, reply, TOTAL, {"integer", "number"})
        if paging.style == "token":
            cursor = norm(paging.cursor)
            for names in (("next" + cursor,), NEXT_TOKEN, (cursor,), ("next",)):
                paging.next_at = _field(spec, reply, set(names), {"string"})
                if paging.next_at:
                    break
    return paging


class BadCursor(Exception):
    pass


def encode(offset: int) -> str:
    return base64.urlsafe_b64encode(f"o{offset}".encode()).decode().rstrip("=")


def decode(token: str) -> int:
    try:
        text = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        if not text.startswith("o"):
            raise ValueError
        return int(text[1:])
    except (ValueError, UnicodeDecodeError) as error:
        raise BadCursor(f"{token!r} is not a cursor this sandbox gave out") from error


def cut(paging: Paging, rows: list, query: dict, key_of) -> tuple[list, dict[tuple, object]]:
    """One page of rows, and the paging fields to put in the reply, keyed by their path."""
    size = query.get(paging.size) if paging.size else None
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        size = paging.default
    start = 0
    given = query.get(paging.cursor) if paging.cursor else None
    if paging.style == "after_id":
        keys = [key_of(row) for row in rows]
        before = query.get(paging.before) if paging.before else None
        if given is not None:
            if str(given) not in keys:
                raise BadCursor(f"No such record: {given!r}")
            start = keys.index(str(given)) + 1
        elif before is not None:
            if str(before) not in keys:
                raise BadCursor(f"No such record: {before!r}")
            end = keys.index(str(before))
            start = max(0, end - size) if size else 0
            chosen = rows[start:end]
            extras: dict[tuple, object] = {}
            if paging.more_at:
                extras[tuple(paging.more_at)] = start > 0
            return chosen, extras
    elif paging.style == "token" and given is not None:
        start = decode(str(given))
    elif paging.style == "page" and isinstance(given, int):
        start = max(0, given - paging.first_page) * (size or 0)
    elif paging.style == "offset" and isinstance(given, int):
        start = max(0, given)
    chosen = rows[start : start + size] if size else rows[start:]
    more = start + len(chosen) < len(rows)
    extras = {}
    if paging.more_at:
        extras[tuple(paging.more_at)] = more
    if paging.total_at:
        extras[tuple(paging.total_at)] = len(rows)
    if paging.next_at and more:
        extras[tuple(paging.next_at)] = encode(start + len(chosen))
    return chosen, extras
