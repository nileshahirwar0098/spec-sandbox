import json

import pytest
from ledger import document

from spec_sandbox.spec import Spec, SpecError, types_of


def op(spec, key):
    return next(o for o in spec.operations() if o.key == key)


def test_reads_title_version_and_the_path_clients_put_first(spec):
    assert (spec.title, spec.version, spec.base_path) == ("Ledgerly", "2.4", "/v2")


def test_swagger_2_is_refused_by_name():
    with pytest.raises(SpecError, match="swagger 2.0"):
        Spec({"swagger": "2.0", "paths": {}})


def test_a_document_without_paths_is_refused():
    with pytest.raises(SpecError, match="no paths"):
        Spec({"openapi": "3.0.0"})


def test_allof_parts_are_merged(spec):
    task = spec.schema({"$ref": "#/components/schemas/Task"})
    assert set(task["properties"]) == {"gid", "name", "resource_type", "completed", "assignee", "followers"}


def test_a_nullable_wrapper_around_a_typed_schema_keeps_its_fields_and_does_not_take_null(spec):
    assignee = spec.schema(spec.schema({"$ref": "#/components/schemas/Task"})["properties"]["assignee"])
    assert "gid" in assignee["properties"] and not spec.nullable(assignee)


def test_null_fits_only_where_openapi_says_it_does(spec):
    thing = {"type": "object", "properties": {"id": {"type": "string"}}}
    doc = document()
    doc["components"]["schemas"]["Thing"] = thing
    strict = Spec(doc)
    ref_thing = {"$ref": "#/components/schemas/Thing"}
    assert strict.nullable({"type": "string", "nullable": True})
    assert strict.nullable({"anyOf": [{"type": "string", "nullable": True}, ref_thing]})
    assert not strict.nullable({"nullable": True, "anyOf": [ref_thing]})  # GitHub writes this
    assert not strict.nullable({"type": "string", "enum": ["a"], "nullable": True})
    assert not strict.nullable({"type": "string"})
    merged = strict.schema({"type": "object", "nullable": True, "allOf": [ref_thing]})  # Intercom writes this
    assert not strict.nullable(merged) and "id" in merged["properties"]
    assert strict.nullable(strict.schema({"allOf": [{"type": "object", "nullable": True, "properties": {}}]}))


def test_parameters_on_the_path_reach_each_operation(spec):
    assert [p["name"] for p in op(spec, "GET /customers/{customer_id}").params] == ["customer_id"]


def test_success_is_the_lowest_2xx_with_its_schema(spec):
    status, schema, other = op(spec, "POST /customers").success()
    assert (status, schema, other) == (201, {"$ref": "#/components/schemas/Customer"}, False)


def test_a_reply_that_is_not_json_is_flagged(spec):
    assert op(spec, "GET /invoices/{id}/pdf").success() == (200, None, True)


def test_no_content_is_a_success_without_a_schema(spec):
    assert op(spec, "DELETE /customers/{customer_id}").success() == (204, None, False)


def test_security_can_be_switched_off_for_one_operation(spec):
    assert op(spec, "GET /ping").security() == []
    assert len(op(spec, "GET /customers").security()) == 3


def test_the_body_schema_prefers_json_and_knows_forms(spec):
    assert op(spec, "POST /customers").body()[0] == "application/json"
    assert op(spec, "POST /invoices").body()[0] == "application/x-www-form-urlencoded"
    assert op(spec, "GET /customers").body() == (None, None)


def test_error_schema_falls_back_to_default(spec):
    assert op(spec, "POST /customers").error_schema(400) == {"$ref": "#/components/schemas/Error"}
    assert op(spec, "GET /vendors").error_schema(400) is None


def test_the_spec_example_of_a_reply_is_found(spec):
    assert op(spec, "GET /reports/summary").example() == {"open": 3}
    assert op(spec, "GET /ping").example() is None


def test_types_of_reads_nullable_and_implied_types():
    assert types_of({"type": "string", "nullable": True}) == {"string", "null"}
    assert types_of({"properties": {}}) == {"object"}
    assert types_of({"type": ["integer", "null"]}) == {"integer", "null"}


def test_a_reference_that_cannot_be_followed_reads_as_any_value(spec):
    assert spec.pointer("other.yaml#/components/schemas/X") == {}
    assert spec.schema({"$ref": "#/components/schemas/Missing"}) == {}
    assert spec.unresolved == {"other.yaml#/components/schemas/X", "#/components/schemas/Missing"}


def test_a_reference_may_pass_through_a_list_and_an_encoded_path(spec):
    assert spec.pointer("#/paths/~1customers~1{customer_id}/parameters/0")["name"] == "customer_id"
    assert spec.pointer("#/paths/~1customers~1%7Bcustomer_id%7D/parameters/0")["name"] == "customer_id"
    assert spec.unresolved == set()


def test_a_reference_that_leads_back_to_itself_does_not_hang():
    doc = document()
    doc["components"]["schemas"]["A"] = {"$ref": "#/components/schemas/B"}
    doc["components"]["schemas"]["B"] = {"$ref": "#/components/schemas/A"}
    looped = Spec(doc)
    assert looped.schema({"$ref": "#/components/schemas/A"}) == {}
    assert looped.scan() == {"#/components/schemas/A", "#/components/schemas/B"}


def test_the_made_up_api_has_no_reference_that_cannot_be_followed(spec):
    assert spec.scan() == set()


def test_yaml_is_read_as_openapi_means_it(tmp_path):
    pytest.importorskip("yaml")
    path = tmp_path / "words.yaml"
    path.write_text(
        "openapi: 3.0.0\ninfo: {title: Words, version: 1.10}\npaths: {}\n"
        "x-values: [yes, no, on, off, NO, true, False, =, 1:30, 010, 12, 1.5, 1e3, 2024-01-31, ~, null, 0x1F, -7]\n",
        encoding="utf-8",
    )
    values = Spec.load(str(path)).doc["x-values"]
    assert values == [
        "yes",
        "no",
        "on",
        "off",
        "NO",
        True,
        False,
        "=",
        "1:30",
        10,
        12,
        1.5,
        1000.0,
        "2024-01-31",
        None,
        None,
        31,
        -7,
    ]


def test_a_json_file_is_read(tmp_path):
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps(document()), encoding="utf-8")
    assert Spec.load(str(path)).title == "Ledgerly"


def test_a_spec_is_read_from_an_address(tmp_path):
    import functools
    import http.server
    import threading

    (tmp_path / "ledger.json").write_text(json.dumps(document()), encoding="utf-8")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(tmp_path))
    handler.log_message = lambda *args: None
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert Spec.load(f"http://127.0.0.1:{server.server_address[1]}/ledger.json").title == "Ledgerly"
    finally:
        server.shutdown()
        server.server_close()


def test_a_yaml_spec_without_the_yaml_library_says_what_to_install(tmp_path, monkeypatch):
    path = tmp_path / "tiny.yaml"
    path.write_text("openapi: 3.0.0\npaths: {}\n", encoding="utf-8")
    monkeypatch.setitem(__import__("sys").modules, "yaml", None)
    with pytest.raises(SpecError, match="this spec is YAML: install PyYAML"):
        Spec.load(str(path))


def test_yaml_numbers_and_dates_become_text(tmp_path):
    pytest.importorskip("yaml")
    path = tmp_path / "tiny.yaml"
    path.write_text(
        "openapi: 3.0.0\ninfo: {title: Tiny, version: 1}\npaths:\n  /things:\n    get:\n      responses:\n"
        "        200:\n          description: ok\n          content:\n            application/json:\n"
        "              schema: {type: object, properties: {day: {type: string, example: 2024-01-31}}}\n",
        encoding="utf-8",
    )
    spec = Spec.load(str(path))
    reply = spec.doc["paths"]["/things"]["get"]["responses"]
    assert list(reply) == ["200"]
    assert reply["200"]["content"]["application/json"]["schema"]["properties"]["day"]["example"] == "2024-01-31"
    assert spec.version == "1"
