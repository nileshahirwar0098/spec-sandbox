import pytest
from ledger import document, path_param, ref, reply

from spec_sandbox.infer import CANNED, ECHO, REFUSED, STATEFUL, Plan
from spec_sandbox.spec import Spec


@pytest.fixture
def plan(spec):
    return Plan(spec)


def route(plan, key):
    return next(r for r in plan.routes if r.op.key == key)


def test_the_collections_found(plan):
    assert set(plan.collections) == {
        "/customers", "/customers/{customer_id}/notes", "/invoices", "/vendors", "/tasks", "/users",
    }  # fmt: skip


def test_what_each_collection_can_do(plan):
    kinds = {path: sorted(c.kinds) for path, c in plan.collections.items()}
    assert kinds == {
        "/customers": ["create", "delete", "list", "retrieve", "update"],
        "/customers/{customer_id}/notes": ["create", "delete", "list", "retrieve"],
        "/invoices": ["create", "list", "retrieve", "update"],
        "/vendors": ["create", "list", "retrieve", "update"],
        "/tasks": ["create", "delete", "list", "retrieve", "update"],
        "/users": ["retrieve"],
    }
    assert not plan.collections["/users"].writable


def test_the_id_field_is_found_by_name_by_suffix_and_by_custom(plan):
    ids = {path: c.id_field for path, c in plan.collections.items()}
    assert ids["/customers"] == "id"  # {customer_id} ends in id
    assert ids["/vendors"] == "VendorID"  # same name as the path value
    assert ids["/tasks"] == "gid"  # {task_gid} ends in gid
    assert ids["/customers/{customer_id}/notes"] == "id"


def test_a_table_is_named_by_the_record_schema(plan):
    assert plan.collections["/customers"].table == "#/components/schemas/Customer"


def test_records_that_travel_inside_another_object(plan):
    assert route(plan, "GET /vendors/{VendorID}").wrap == ("Vendors", True)
    assert route(plan, "PUT /vendors").unwrap == ("Vendors", True)
    assert route(plan, "POST /tasks").wrap == ("data", False)
    assert route(plan, "POST /tasks").unwrap == ("data", False)
    assert route(plan, "GET /customers/{customer_id}").wrap is None


def test_where_a_list_keeps_its_records(plan):
    assert route(plan, "GET /customers").items_key == "data"
    assert route(plan, "GET /invoices").items_key == "items"
    assert route(plan, "GET /vendors").items_key == "Vendors"
    assert route(plan, "GET /customers/{customer_id}/notes").items_key is None


def test_a_nested_collection_knows_its_parent(plan):
    notes = plan.collections["/customers/{customer_id}/notes"]
    assert notes.parents == ["customer_id"]
    assert plan.parent_of(notes, "customer_id") is plan.collections["/customers"]


def test_what_is_not_a_record_operation(plan):
    assert route(plan, "POST /invoices/{id}/pay").mode == ECHO
    assert route(plan, "GET /invoices/{id}/pdf").mode == REFUSED
    assert route(plan, "GET /reports/summary").mode == CANNED
    assert route(plan, "GET /ping").mode == CANNED


def test_every_operation_is_counted_once(plan):
    assert plan.counts() == {STATEFUL: 23, ECHO: 1, CANNED: 2, REFUSED: 1}
    assert len(plan.routes) == len(plan.spec.operations()) == 27


def test_a_literal_segment_beats_a_path_value(spec):
    doc = document()
    doc["paths"]["/customers/search"] = {"get": {"responses": {"200": reply(ref("CustomerList"))}}}
    found, params, known = Plan(Spec(doc)).match("GET", "/customers/search")
    assert (found.op.path, params, known) == ("/customers/search", {}, True)


def test_a_match_returns_the_path_values(plan):
    found, params, _ = plan.match("GET", "/customers/c1/notes/7")
    assert (found.kind, params) == ("retrieve", {"customer_id": "c1", "note_id": "7"})


def test_a_known_path_under_another_method_is_told_apart_from_an_unknown_one(plan):
    assert plan.match("DELETE", "/invoices/abc") == (None, {}, True)
    assert plan.match("GET", "/nothing/here") == (None, {}, False)


def test_of_two_item_paths_the_one_with_more_operations_is_the_collection():
    doc = document()
    contact = {"type": "object", "properties": {"ContactID": {"type": "string"}, "ContactNumber": {"type": "string"}}}
    doc["components"]["schemas"]["Contact"] = contact
    doc["paths"]["/contacts/{ContactNumber}"] = {
        "parameters": [path_param("ContactNumber")],
        "get": {"responses": {"200": reply(ref("Contact"))}},
    }
    doc["paths"]["/contacts/{ContactID}"] = {
        "parameters": [path_param("ContactID")],
        "get": {"responses": {"200": reply(ref("Contact"))}},
        "post": {"responses": {"200": reply(ref("Contact"))}},
    }
    plan = Plan(Spec(doc))
    assert plan.collections["/contacts"].id_field == "ContactID"
    assert route(plan, "GET /contacts/{ContactNumber}").mode == CANNED


def test_a_record_without_an_id_is_not_a_collection():
    doc = document()
    doc["paths"]["/settings/{name}"] = {
        "parameters": [path_param("name")],
        "get": {"responses": {"200": reply({"type": "object", "properties": {"value": {"type": "string"}}})}},
    }
    plan = Plan(Spec(doc))
    assert "/settings" not in plan.collections
    assert route(plan, "GET /settings/{name}").mode == CANNED


def test_a_write_that_takes_only_a_file_is_refused():
    doc = document()
    doc["paths"]["/customers"]["post"]["requestBody"] = {
        "content": {"multipart/form-data": {"schema": {"type": "object"}}}
    }
    plan = Plan(Spec(doc))
    assert route(plan, "POST /customers").mode == REFUSED
    assert "create" not in plan.collections["/customers"].kinds


def test_a_hint_can_name_the_id_field(spec):
    plan = Plan(spec, {"collections": {"/customers": {"id_field": "email"}}})
    assert plan.collections["/customers"].id_field == "email"


def test_paths_are_linked_by_their_structure_not_by_the_names_of_their_values(clock):
    from conftest import KEY, Client

    from spec_sandbox import App

    doc = document()
    paths = doc["paths"]
    # one customer, named three ways: {customer_id}, {cid} and {customer}
    paths["/customers/{cid}/notes"] = paths.pop("/customers/{customer_id}/notes")
    paths["/customers/{customer}/notes/{note_id}"] = paths.pop("/customers/{customer_id}/notes/{note_id}")
    for item, name in (("/customers/{cid}/notes", "cid"), ("/customers/{customer}/notes/{note_id}", "customer")):
        paths[item]["parameters"] = [path_param(name)] + paths[item]["parameters"][1:]
    plan = Plan(Spec(doc))
    notes = plan.collections["/customers/{cid}/notes"]
    assert sorted(notes.kinds) == ["create", "delete", "list", "retrieve"]
    assert notes.parents == ["customer"]  # the name the path of one note uses
    assert plan.parent_of(notes, "customer") is plan.collections["/customers"]
    for method, path in (("GET", "/customers/c1/notes/7"), ("POST", "/customers/c1/notes")):
        found, params, _ = plan.match(method, path)
        assert params["customer"] == "c1"  # whatever the path of the operation calls it
    assert route(plan, "POST /customers/{cid}/notes").address({"customer": "c1"}) == "/customers/c1/notes"
    assert notes.by_stored_names({"cid": "c1"}) == {"customer": "c1"}

    api = Client(App(Spec(doc), key=KEY, clock=clock))
    customer = api.customer()["id"]
    note = api.post(f"/customers/{customer}/notes", {"text": "call back"}).body
    assert api.get(f"/customers/{customer}/notes/{note['id']}").body == note
    assert api.get(f"/customers/ghost/notes/{note['id']}").status == 404
    assert api.delete(f"/customers/{customer}/notes/{note['id']}").status == 204
    assert (
        api.post(
            "/_sandbox/seed", {"/customers/{cid}/notes": [{"text": "seeded", "_parents": {"cid": customer}}]}
        ).status
        == 200
    )
    assert [n["text"] for n in api.get(f"/customers/{customer}/notes").body] == ["seeded"]


def test_an_action_finds_its_record_under_another_name_for_the_id(clock):
    from conftest import KEY, Client

    from spec_sandbox import App

    doc = document()
    doc["paths"]["/invoices/{invoice_id}/pay"] = doc["paths"].pop("/invoices/{id}/pay")
    doc["paths"]["/invoices/{invoice_id}/pay"]["parameters"] = [path_param("invoice_id")]
    spec = Spec(doc)
    assert route(Plan(spec), "POST /invoices/{invoice_id}/pay").mode == ECHO
    api = Client(App(spec, key=KEY, clock=clock))
    customer = api.customer()["id"]
    key = api.post("/invoices", form={"customer": customer, "amount": "5"}).body["id"]
    assert api.post(f"/invoices/{key}/pay").body["id"] == key


def test_a_json_ending_on_every_path_does_not_hide_the_collections(clock):
    from conftest import KEY, Client

    from spec_sandbox import App

    doc = document()
    paths = doc["paths"]
    paths["/customers.json"] = paths.pop("/customers")
    paths["/customers/{customer_id}.json"] = paths.pop("/customers/{customer_id}")
    paths["/customers/{customer_id}/notes.json"] = paths.pop("/customers/{customer_id}/notes")
    paths["/customers/{customer_id}/notes/{note_id}.json"] = paths.pop("/customers/{customer_id}/notes/{note_id}")
    plan = Plan(Spec(doc))
    customers = plan.collections["/customers.json"]
    assert (customers.name, customers.item_path, customers.id_param) == (
        "customers",
        "/customers/{customer_id}.json",
        "customer_id",
    )
    assert sorted(customers.kinds) == ["create", "delete", "list", "retrieve", "update"]
    assert plan.parent_of(plan.collections["/customers/{customer_id}/notes.json"], "customer_id") is customers

    api = Client(App(Spec(doc), key=KEY, clock=clock))
    made = api.post("/customers.json", {"name": "Ada"}).body
    assert api.get(f"/customers/{made['id']}.json").body == made
    assert api.get(f"/customers/{made['id']}").status == 404  # the spec has no such path
    note = api.post(f"/customers/{made['id']}/notes.json", {"text": "x"}).body
    assert api.get(f"/customers/{made['id']}/notes/{note['id']}.json").body == note


def test_a_fragment_in_a_path_is_not_part_of_the_address():
    doc = document()
    doc["paths"]["/customers/{customer_id}#share"] = {
        "parameters": [path_param("customer_id")],
        "put": {"operationId": "shareCustomer", "responses": {"200": reply(ref("Customer"))}},
    }
    plan = Plan(Spec(doc))
    found, params, _ = plan.match("PUT", "/customers/c1")
    assert (found.op.operation_id, params) == ("shareCustomer", {"customer_id": "c1"})
