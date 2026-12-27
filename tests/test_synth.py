import datetime as dt
import random

import pytest
from ledger import ref

from spec_sandbox.synth import MISSING, Builder, from_pattern, literal_of
from spec_sandbox.validate import form, problems, typed


@pytest.fixture
def builder(spec, clock):
    return Builder(spec, clock, random.Random(3))


def test_a_record_keeps_what_was_written_and_fills_the_rest(builder, clock):
    record = builder.record(ref("Customer"), {"id": "c1", "name": "Ada", "balance": 40, "metadata": {"a": "b"}})
    now = dt.datetime.fromtimestamp(clock.now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert record == {
        "id": "c1",
        "object": "customer",  # the one value the schema allows
        "name": "Ada",
        "email": None,  # required and may be null
        "balance": 40,
        "active": True,  # the schema's default
        "metadata": {"a": "b"},
        "created_at": now,
        "updated_at": now,
    }


def test_a_field_the_record_does_not_have_is_dropped(builder):
    assert "coupon" not in builder.record(ref("Customer"), {"id": "c1", "name": "Ada", "coupon": "X"})


def test_a_value_of_the_wrong_type_is_not_stored(builder):
    record = builder.record(ref("Customer"), {"id": "c1", "name": "Ada", "balance": "lots", "tier": "gold"})
    assert record["balance"] == 0 and "tier" not in record


def test_a_change_keeps_the_rest_and_moves_the_updated_time(builder, clock):
    old = builder.record(ref("Customer"), {"id": "c1", "name": "Ada", "balance": 40})
    clock.now += 60
    new = builder.record(ref("Customer"), {"name": "Ada L"}, old=old)
    assert (new["name"], new["balance"], new["created_at"]) == ("Ada L", 40, old["created_at"])
    assert new["updated_at"] > old["updated_at"]


def test_a_change_the_record_has_no_place_for_leaves_the_stored_value(builder):
    old = builder.record(ref("Invoice"), {"id": "i1", "customer": "c1", "amount": 5, "due": 99})
    new = builder.record(ref("Invoice"), {"due": "now"}, old=old)
    assert new["due"] == 99


def test_a_bare_id_is_kept_as_the_object_the_record_holds_for_it(builder):
    record = builder.record(ref("Task"), {"gid": "t1", "assignee": "u7", "followers": ["u7", "u8"]})
    assert record["assignee"] == {"gid": "u7", "resource_type": "user"}
    assert [f["gid"] for f in record["followers"]] == ["u7", "u8"]


def test_that_object_is_filled_from_the_stored_record_when_there_is_one(builder):
    builder.lookup = lambda key: {"gid": key, "name": "Uma", "email": "uma@example.com"} if key == "u7" else None
    record = builder.record(ref("Task"), {"gid": "t1", "assignee": "u7"})
    assert record["assignee"] == {"gid": "u7", "resource_type": "user", "name": "Uma"}


def test_a_number_and_its_text_count_as_one_value(builder):
    assert builder.take({"type": "string"}, 1001) == "1001"
    assert builder.take({"type": "integer"}, "1001") == 1001
    assert builder.take({"type": "number"}, "2.5") == 2.5
    assert builder.take({"type": "integer"}, "ten") is MISSING
    assert builder.take({"type": "string", "enum": ["a"]}, 5) is MISSING
    assert builder.take({"type": "boolean"}, "true") is MISSING


def test_a_field_the_schema_requires_and_does_not_describe_is_kept(builder):
    schema = {"type": "object", "required": ["id", "stats"], "properties": {"id": {"type": "string"}}}
    assert builder.object(schema, {"id": "a", "stats": {"views": 3}, "other": 1}) == {"id": "a", "stats": {"views": 3}}
    assert builder.object(schema, {"id": "a"}) == {"id": "a", "stats": None}


def test_a_field_is_not_left_null_where_null_does_not_fit(builder, spec):
    spec.doc["components"]["schemas"]["Ref"] = {"type": "object", "properties": {"id": {"type": "string"}}}
    owner = {"type": "object", "nullable": True, "allOf": [{"$ref": "#/components/schemas/Ref"}]}
    assert builder.fill(owner) == {}
    assert builder.fill({"type": "object", "nullable": True, "properties": {}}) is None


def test_take_says_when_the_schema_has_no_place_for_a_value(builder):
    assert builder.take({"type": "integer"}, "x") is MISSING
    assert builder.take({"type": "integer", "nullable": True}, None) is None
    assert builder.take({"type": "string", "enum": ["a"]}, "b") is MISSING
    assert builder.take({"type": "number"}, 3) == 3


def test_fill_gives_the_least_a_schema_allows(builder):
    assert builder.fill({"type": "string", "minLength": 3}) == "xxx"
    assert builder.fill({"type": "integer", "minimum": 5}) == 5
    assert builder.fill({"type": "array", "items": {"type": "string"}}) == []
    assert builder.fill({"anyOf": [{"type": "object", "properties": {}}, {"type": "string"}]}) == ""
    assert builder.fill({"type": "string", "pattern": "^/v1/customers"}) == "/v1/customers"
    assert builder.fill({"type": "string", "format": "email"}) == "sandbox@example.com"
    assert builder.fill({"type": "string", "format": "decimal"}) == "0"
    assert builder.probe({"type": "string", "format": "decimal"}, "unit_amount_decimal") == "1.5"


def test_ids_take_the_type_the_id_field_asks_for(builder):
    assert builder.new_id({"type": "integer"}, 3) == 1003
    assert len(builder.new_id({"type": "string", "format": "uuid"}, 1)) == 36
    made = builder.new_id({"type": "string"}, 1, "cus_")
    assert made.startswith("cus_") and len(made) == 20
    kinds = {"type": "string", "enum": ["service", "team"]}
    assert [builder.new_id(kinds, n) for n in (1, 2, 3)] == ["service", "team", "service"]


def test_text_is_made_to_fit_a_simple_pattern():
    rng = random.Random(4)
    sid = from_pattern("^AC[0-9a-fA-F]{32}$", rng)
    assert sid.startswith("AC") and len(sid) == 34
    assert from_pattern(r"^\d{3}-[A-Z]{2}$", rng)[3] == "-"
    assert from_pattern("^[a-z0-9_]+$", rng) != "" and len(from_pattern("^[a-z0-9_]+$", rng, roomy=True)) == 16
    assert len(from_pattern("^[a-z]{2,40}$", rng)) == 2 and len(from_pattern("^[a-z]{2,40}$", rng, roomy=True)) == 16
    assert from_pattern("^(SM|MM)[0-9a-fA-F]{32}$", rng).startswith("SM")
    assert from_pattern("^(a|b)+$", rng) is None  # not read, so the caller falls back
    assert from_pattern("^(a(b)|c)$", rng) is None
    assert from_pattern("^[^/]+$", rng) is None


def test_an_id_fits_the_pattern_and_the_lengths_its_schema_gives(builder):
    sid = builder.new_id({"type": "string", "minLength": 34, "maxLength": 34, "pattern": "^AC[0-9a-fA-F]{32}$"}, 1)
    assert sid.startswith("AC") and len(sid) == 34
    assert len(builder.new_id({"type": "string", "minLength": 24}, 1)) == 24
    assert len(builder.new_id({"type": "string", "maxLength": 8}, 1)) == 8
    assert builder.fill({"type": "string", "pattern": "^[A-Z]{2}[0-9]{4}$"})[:2].isupper()


def test_a_pattern_that_pins_down_plain_text_is_read():
    assert literal_of("^/v1/customers") == "/v1/customers"
    assert literal_of("^[a-z]+$") is None


def test_a_probe_is_valid_for_its_schema_and_survives_a_form(builder, spec):
    schema = ref("InvoiceWrite")
    sent = {
        "customer": builder.probe({"type": "string"}, "customer"),
        "lines": builder.probe(spec.schema(schema)["properties"]["lines"], "lines"),
    }
    assert sent == {"customer": "check-customer", "lines": [{"description": "check-description"}]}
    assert builder.probe({"anyOf": [{"type": "string", "enum": ["", "exempt"]}]}) == "exempt"
    assert builder.probe({"type": "object", "additionalProperties": {"type": "string"}}) == {
        "check_field": "check-check_field"
    }


def test_a_sample_uses_the_spec_example_when_it_has_one(builder):
    assert builder.sample({"type": "object", "example": {"a": 1}}) == {"a": 1}
    assert builder.sample({"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}) == {"n": 0}


def test_problems_name_the_field_and_the_fault(spec):
    schema = {"allOf": [ref("CustomerWrite"), {"type": "object", "required": ["name"]}]}
    assert problems(spec, schema, {"name": "Ada", "balance": 3}) == []
    assert problems(spec, schema, {}) == [("name", "is required")]
    assert problems(spec, schema, {"name": "Ada", "emial": "x"}) == [("emial", "is not a field this operation takes")]
    assert problems(spec, schema, {"nmae": "Ada"}) == [
        ("nmae", "is not a field this operation takes"),
        ("name", "is required"),
    ]
    assert problems(spec, schema, {"name": "Ada", "balance": "3"}) == [("balance", "must be integer, got string")]
    assert problems(spec, schema, {"name": "Ada", "tier": "gold"}) == [("tier", "must be one of: free, paid")]
    assert problems(spec, schema, {"name": "", "balance": -1}) == [
        ("name", "must be at least 1 characters"),
        ("balance", "must be at least 0"),
    ]
    assert problems(spec, schema, {"name": "Ada", "email": None}) == []


def test_problems_follow_arrays_and_alternatives(spec):
    schema = ref("InvoiceWrite")
    assert problems(spec, schema, {"lines": [{"quantity": "two"}]}) == [
        ("lines[0].quantity", "must be integer, got string")
    ]
    assert problems(spec, schema, {"due": "now"}) == [] and problems(spec, schema, {"due": 5}) == []
    assert problems(spec, schema, {"due": "later"}) == [("due", "must be one of: now")]


def test_a_form_body_becomes_nested_data():
    assert form("a[b]=1&c[]=x&c[]=y&d[0][e]=y&d[1][e]=z&plain=p&m[k]=") == {
        "a": {"b": "1"},
        "c": ["x", "y"],
        "d": [{"e": "y"}, {"e": "z"}],
        "plain": "p",
        "m": {"k": ""},
    }


def test_form_text_is_turned_into_the_types_the_schema_asks_for(spec):
    raw = form("customer=c1&amount=250&lines[0][description]=Setup&lines[0][quantity]=2&due=now")
    assert typed(spec, ref("InvoiceWrite"), raw) == {
        "customer": "c1",
        "amount": 250,
        "lines": [{"description": "Setup", "quantity": 2}],
        "due": "now",
    }
    assert typed(spec, {"type": "boolean"}, "true") is True
    assert typed(spec, {"type": "integer"}, "12a") == "12a"
    assert typed(spec, {"type": "array", "items": {"type": "integer"}}, "1,2") == [1, 2]
