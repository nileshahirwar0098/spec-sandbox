import importlib.util

import pytest
from ledger import document

from spec_sandbox.check import Validator, kept, run, to_form
from spec_sandbox.spec import Spec

needs_library = pytest.mark.skipif(
    importlib.util.find_spec("openapi_schema_validator") is None, reason="needs the check extra"
)


def test_every_collection_of_the_made_up_api_passes(spec):
    report = run(spec)
    assert {r.collection: r.steps for r in report.results if not r.passed} == {}
    totals = report.totals()
    assert (totals["collections"], totals["passed"]) == (6, 6)
    assert totals["steps"] == {
        "create": {"ok": 5, "ran": 5},
        "retrieve": {"ok": 6, "ran": 6},
        "update": {"ok": 4, "ran": 4},
        "list": {"ok": 5, "ran": 5},
        "delete": {"ok": 3, "ran": 3},
    }
    assert totals["replies_checked"] == totals["replies_valid"] > 15


def test_the_check_counts_what_was_written_and_read_back(spec):
    report = run(spec)
    by_path = {r.collection: r for r in report.results}
    assert by_path["/customers"].sent == by_path["/customers"].echoed == 5
    assert by_path["/invoices"].lost == ["due"]  # the request takes "now", the record holds a number
    assert report.totals()["fields_sent"] - report.totals()["fields_read_back"] == 1


def test_two_runs_report_the_same(spec):
    assert run(spec).as_dict() == run(Spec(document())).as_dict()


@needs_library
def test_the_check_reports_a_reply_that_breaks_the_spec():
    doc = document()
    doc["components"]["schemas"]["Note"]["properties"]["text"]["pattern"] = "^never-matches$"
    report = run(Spec(doc))
    failed = {r.collection: r.steps for r in report.results if not r.passed}
    assert list(failed) == ["/customers/{customer_id}/notes"]
    assert failed["/customers/{customer_id}/notes"]["create"].startswith("reply does not fit its schema: text:")


@needs_library
def test_the_check_names_a_oneof_no_value_can_satisfy():
    doc = document()
    doc["components"]["schemas"]["Task"]["allOf"][1]["properties"]["assignee"] = {
        "oneOf": [{"$ref": "#/components/schemas/UserCompact"}, {"$ref": "#/components/schemas/TaskCompact"}]
    }
    doc["components"]["schemas"]["TaskWrite"]["required"] = ["assignee"]
    report = run(Spec(doc))
    steps = next(r.steps for r in report.results if r.collection == "/tasks")
    assert steps["create"] == (
        "reply does not fit its schema: data.assignee: the spec says oneOf and the value fits more than one of its alternatives"
    )


def test_the_built_in_validator_is_used_when_asked(spec):
    report = run(spec, independent=False)
    assert report.validator == "built-in" and report.totals()["passed"] == 6


@needs_library
def test_the_independent_validator_is_named_with_its_version(spec):
    assert Validator(spec).name.startswith("openapi-schema-validator ")


def test_without_the_library_the_check_says_it_used_its_own_validator(spec, monkeypatch):
    monkeypatch.setitem(__import__("sys").modules, "openapi_schema_validator", None)
    report = run(spec)
    assert report.validator == "built-in" and report.totals()["passed"] == 6


@needs_library
def test_a_schema_the_library_cannot_read_is_checked_with_the_built_in_validator():
    doc = document()
    doc["components"]["schemas"]["Note"]["properties"]["text"] = {"anyOf": [{"type": "null"}, {"type": "string"}]}
    report = run(Spec(doc))  # "null" is not a type in OpenAPI 3.0, and specs use it all the same
    assert report.totals()["passed"] == 6
    assert report.unreadable == 3 and report.totals()["replies_checked_built_in"] == 3


def test_a_record_whose_id_is_one_of_a_few_named_values(clock):
    from conftest import KEY, Client
    from ledger import path_param, ref, reply

    from spec_sandbox import App

    doc = document()
    doc["components"]["schemas"]["Score"] = {
        "type": "object",
        "properties": {"kind": {"type": "string", "enum": ["service", "team"]}, "score": {"type": "integer"}},
    }
    doc["paths"]["/scores/{kind}"] = {
        "parameters": [path_param("kind")],
        "get": {"responses": {"200": reply(ref("Score"))}},
    }
    spec = Spec(doc)
    assert run(spec).totals()["passed"] == 7
    api = Client(App(spec, key=KEY, clock=clock, seed={"/scores": [{"score": 3}, {"score": 5}]}))
    assert api.get("/scores/service").body == {"kind": "service", "score": 3}
    assert api.get("/scores/team").body == {"kind": "team", "score": 5}


def test_a_request_the_check_cannot_write_is_told_apart_from_a_failure():
    doc = document()
    doc["components"]["schemas"]["Note"]["properties"]["text"] = {"type": "string"}
    write = doc["paths"]["/customers/{customer_id}/notes"]["post"]["requestBody"]["content"]["application/json"]
    write["schema"] = {
        "type": "object",
        "properties": {"text": {"type": "string", "pattern": "^(?=never)x$"}},  # nothing the check writes fits
        "required": ["text"],
    }
    report = run(Spec(doc), independent=False)
    result = next(r for r in report.results if r.collection == "/customers/{customer_id}/notes")
    assert result.steps["create"] == "the sandbox refused the request the check built: text must match ^(?=never)x$."
    assert result.unbuilt and not result.passed
    assert (report.totals()["passed"], report.totals()["check_could_not_ask"]) == (5, 1)


def test_the_built_in_validator_also_catches_a_reply_that_breaks_the_spec():
    doc = document()
    doc["components"]["schemas"]["Note"]["properties"]["text"]["pattern"] = "^never-matches$"
    report = run(Spec(doc), independent=False)
    steps = next(r.steps for r in report.results if not r.passed)
    assert steps["create"] == "reply does not fit its schema: text must match ^never-matches$"


def test_kept_compares_what_was_written_with_what_was_read():
    assert kept("u1", {"gid": "u1", "name": "Uma"})
    assert kept(["u1"], [{"gid": "u1"}]) and not kept(["u1"], [])
    assert kept({"a": "b"}, {"a": "b", "c": "d"}) and not kept({"a": "b"}, {"a": "x"})
    assert not kept("now", 99)


def test_nested_data_is_written_as_a_form():
    assert to_form({"a": {"b": 1}, "c": ["x", True], "d": None}) == [
        ("a[b]", "1"),
        ("c[0]", "x"),
        ("c[1]", "true"),
        ("d", ""),
    ]
