import random

import pytest
from conftest import KEY, Client
from ledger import document

from spec_sandbox import App, Spec, SpecError


def test_a_record_is_created_read_changed_listed_and_deleted(api):
    made = api.post("/customers", {"name": "Ada", "email": "ada@example.com", "balance": 40})
    assert made.status == 201 and made.headers["Sandbox-Mode"] == "stateful"
    key = made.body["id"]
    assert api.get(f"/customers/{key}").body == made.body
    changed = api.patch(f"/customers/{key}", {"balance": 55})
    assert (changed.status, changed.body["balance"], changed.body["name"]) == (200, 55, "Ada")
    assert [c["id"] for c in api.get("/customers").body["data"]] == [key]
    gone = api.delete(f"/customers/{key}")
    assert (gone.status, gone.body) == (204, None)
    assert api.get(f"/customers/{key}").status == 404
    assert api.get("/customers").body["data"] == []


def test_the_path_clients_put_first_is_accepted_too(api):
    key = api.post("/v2/customers", {"name": "Ada"}).body["id"]
    assert api.get(f"/v2/customers/{key}").status == 200
    assert api.get(f"/customers/{key}").status == 200


def test_a_bad_request_is_refused_in_the_shape_the_spec_documents(api):
    reply = api.post("/customers", {"balance": 5})
    assert reply.status == 400
    assert reply.body == {"error": {"code": "invalid_request", "message": "name is required.", "field": "name"}}
    typo = api.post("/customers", {"nmae": "Ada"})
    assert typo.body["error"] == {
        "code": "invalid_request",
        "message": "nmae is not a field this operation takes.",
        "field": "nmae",
    }
    assert api.get("/customers").body["data"] == []


def test_the_status_for_a_bad_request_is_the_one_the_operation_documents(api):
    key = api.customer()["id"]
    assert api.patch(f"/customers/{key}", {"balance": "lots"}).status == 422


def test_a_body_that_is_not_json_is_refused(api):
    reply = api.call("POST", "/customers", headers={"Content-Type": "application/json"}, form=None, json_body=None)
    assert reply.status == 400 and reply.body["error"]["message"] == "name is required."
    broken = api.app.handle(
        __import__("spec_sandbox").Request("POST", "/customers", {"Authorization": f"Bearer {KEY}"}, b"{not json")
    )
    assert (broken.status, broken.body["error"]["message"]) == (400, "The body is not valid JSON.")


def test_a_missing_record_is_a_404_that_names_the_id(api):
    reply = api.get("/customers/nope")
    assert reply.status == 404
    assert reply.body == {
        "error": {"code": "not_found", "message": "No customers record has id 'nope'.", "field": "id"}
    }


def test_an_unknown_path_and_a_wrong_method_are_told_apart(api):
    assert api.get("/nothing").status == 404
    assert api.delete("/invoices/abc").status == 405


def test_a_client_may_choose_the_id_where_the_request_takes_one(api):
    assert api.post("/customers", {"id": "acme", "name": "Acme"}).body["id"] == "acme"
    again = api.post("/customers", {"id": "acme", "name": "Acme again"})
    assert again.status == 409 and again.body["error"]["code"] == "conflict"
    assert api.get("/customers/acme").body["name"] == "Acme"


def test_maps_merge_on_patch(api):
    key = api.customer(metadata={"tier": "gold"})["id"]
    assert api.patch(f"/customers/{key}", {"metadata": {"plan": "pro"}}).body["metadata"] == {
        "tier": "gold",
        "plan": "pro",
    }


def test_a_nested_record_belongs_to_its_parent(api):
    one, two = api.customer()["id"], api.customer(name="Bo")["id"]
    note = api.post(f"/customers/{one}/notes", {"text": "call back"})
    assert note.status == 201 and note.body == {
        "id": 1001,
        "customer_id": one,
        "text": "call back",
        "created": 1_800_000_000,
    }
    assert api.get(f"/customers/{one}/notes").body == [note.body]
    assert api.get(f"/customers/{two}/notes").body == []
    assert api.get(f"/customers/{two}/notes/1001").status == 404
    assert api.delete(f"/customers/{one}/notes/1001").status == 204


def test_a_nested_write_needs_its_parent(api):
    reply = api.post("/customers/ghost/notes", {"text": "x"})
    assert reply.status == 404 and reply.body["error"]["message"] == "No customers record has id 'ghost'."


def test_a_form_body_is_read_with_the_types_the_schema_gives(api):
    customer = api.customer()["id"]
    form = {"customer": customer, "amount": "250", "lines[0][description]": "Setup", "lines[0][quantity]": "2"}
    made = api.post("/invoices", form=form)
    assert made.status == 200
    assert made.body["amount"] == 250 and made.body["lines"] == [{"description": "Setup", "quantity": 2}]
    assert made.body["status"] == "draft" and "memo" not in made.body and len(made.body["id"]) == 36


def test_an_empty_form_value_clears_a_field_that_may_be_null(api):
    customer = api.customer()["id"]
    key = api.post("/invoices", form={"customer": customer, "amount": "5", "memo": "first"}).body["id"]
    assert api.get(f"/invoices/{key}").body["memo"] == "first"
    cleared = api.call("PUT", f"/invoices/{key}", form={"memo": ""})
    assert (cleared.status, cleared.body["memo"]) == (200, None)
    assert api.get(f"/invoices/{key}").body["memo"] is None


def test_a_write_that_names_a_record_that_does_not_exist_is_refused(api):
    reply = api.post("/invoices", form={"customer": "ghost", "amount": "5"})
    assert reply.status == 400
    assert reply.body["error"] == {
        "code": "invalid_request",
        "message": "No such customers record: 'ghost'.",
        "field": "customer",
    }
    assert api.get("/invoices").body["items"] == []


def test_the_reference_check_can_be_switched_off(spec, clock):
    loose = Client(App(spec, key=KEY, clock=clock, rng=random.Random(5), loose_refs=True))
    assert loose.post("/invoices", form={"customer": "ghost", "amount": "5"}).status == 200


def test_a_field_is_matched_to_the_record_however_the_request_spells_it(clock):
    doc = document()
    write = doc["components"]["schemas"]["CustomerWrite"]["properties"]
    write["Name"], write["EMail"] = (
        write.pop("name"),
        write.pop("email"),
    )  # as Twilio does: FriendlyName in, friendly_name out
    doc["components"]["schemas"]["CustomerWrite"].pop("required", None)
    doc["paths"]["/customers"]["post"]["requestBody"]["content"]["application/json"]["schema"] = {
        "$ref": "#/components/schemas/CustomerWrite"
    }
    doc["paths"]["/customers"]["get"]["parameters"].append(
        {"name": "Name", "in": "query", "schema": {"type": "string"}}
    )
    api = Client(App(Spec(doc), key=KEY, clock=clock))
    made = api.post("/customers", {"Name": "Ada", "EMail": "ada@example.com"})
    assert (made.status, made.body["name"], made.body["email"]) == (201, "Ada", "ada@example.com")
    api.post("/customers", {"Name": "Bo"})
    assert [c["name"] for c in api.get("/customers?Name=Bo").body["data"]] == ["Bo"]
    changed = api.patch(f"/customers/{made.body['id']}", {"Name": "Ada L"})
    assert (changed.body["name"], changed.body["email"]) == ("Ada L", "ada@example.com")


def test_a_list_can_be_filtered_by_a_field_the_spec_lists_as_a_query(api):
    api.customer(email="a@example.com")
    api.customer(name="Bo", email="b@example.com", active=False)
    assert [c["name"] for c in api.get("/customers?email=b%40example.com").body["data"]] == ["Bo"]
    assert [c["name"] for c in api.get("/customers?active=true").body["data"]] == ["Ada"]


def test_a_filter_on_a_reference_matches_the_id(api):
    one, two = api.customer()["id"], api.customer(name="Bo")["id"]
    api.post("/invoices", form={"customer": one, "amount": "5"})
    api.post("/invoices", form={"customer": two, "amount": "7"})
    assert [i["amount"] for i in api.get(f"/invoices?customer={two}").body["items"]] == [7]


def test_records_inside_an_array_go_in_and_come_out_that_way(api):
    made = api.put("/vendors", {"Vendors": [{"Name": "Inkwell"}, {"Name": "Paperly", "Status": "ARCHIVED"}]})
    assert made.status == 200 and [v["Name"] for v in made.body["Vendors"]] == ["Inkwell", "Paperly"]
    key = made.body["Vendors"][1]["VendorID"]
    assert api.get(f"/vendors/{key}").body["Vendors"] == [made.body["Vendors"][1]]
    changed = api.post(f"/vendors/{key}", {"Vendors": [{"Name": "Paperly Ltd"}]})
    assert changed.body["Vendors"][0]["Name"] == "Paperly Ltd" and changed.body["Vendors"][0]["Status"] == "ARCHIVED"


def test_records_inside_data_go_in_and_come_out_that_way(api):
    made = api.post("/tasks", {"data": {"name": "Ship", "assignee": "u1", "followers": ["u1", "u2"]}})
    assert made.status == 201
    task = made.body["data"]
    assert task["assignee"] == {"gid": "u1", "resource_type": "user"} and task["resource_type"] == "task"
    assert api.put(f"/tasks/{task['gid']}", {"data": {"completed": True}}).body["data"]["completed"] is True
    listed = api.get("/tasks?assignee=u1").body["data"]
    assert listed == [{"gid": task["gid"], "name": "Ship"}]  # the list documents the short form
    assert api.get("/tasks?assignee=u9").body["data"] == []
    assert api.delete(f"/tasks/{task['gid']}").body == {}


def test_an_id_is_filled_out_from_a_seeded_record(spec, clock):
    seeded = Client(
        App(spec, key=KEY, clock=clock, seed={"/users": [{"gid": "u1", "name": "Uma", "email": "uma@example.com"}]})
    )
    task = seeded.post("/tasks", {"data": {"name": "Ship", "assignee": "u1"}}).body["data"]
    assert task["assignee"] == {"gid": "u1", "resource_type": "user", "name": "Uma"}
    assert seeded.get("/users/u1").body["data"]["email"] == "uma@example.com"


def test_an_action_answers_with_the_stored_record_and_changes_nothing(api):
    customer = api.customer()["id"]
    key = api.post("/invoices", form={"customer": customer, "amount": "5"}).body["id"]
    paid = api.post(f"/invoices/{key}/pay")
    assert (paid.status, paid.headers["Sandbox-Mode"], paid.body["status"]) == (200, "echo", "draft")
    assert api.post("/invoices/ghost/pay").status == 404


def test_a_hint_gives_an_action_its_effect(spec, clock):
    hints = {"effects": {"POST /invoices/{id}/pay": {"set": {"status": "paid"}}}}
    hinted = Client(App(spec, hints, key=KEY, clock=clock))
    customer = hinted.customer()["id"]
    key = hinted.post("/invoices", form={"customer": customer, "amount": "5"}).body["id"]
    paid = hinted.post(f"/invoices/{key}/pay")
    assert (paid.body["status"], paid.headers["Sandbox-Effect"]) == ("paid", "hint")
    assert hinted.get(f"/invoices/{key}").body["status"] == "paid"


def test_a_hint_gives_new_records_their_starting_values(spec, clock):
    hints = {"collections": {"/invoices": {"defaults": {"status": "open", "memo": "net 30"}}}}
    hinted = Client(App(spec, hints, key=KEY, clock=clock))
    customer = hinted.customer()["id"]
    made = hinted.post("/invoices", form={"customer": customer, "amount": "5"}).body
    assert (made["status"], made["memo"]) == ("open", "net 30")
    own = hinted.post("/invoices", form={"customer": customer, "amount": "5", "memo": "due now"}).body
    assert own["memo"] == "due now"  # what the client sends wins


@pytest.mark.parametrize(
    ("hints", "message"),
    [
        ({"colections": {}}, "unknown hint 'colections': the hints are collections, effects, order, references"),
        ({"order": "random"}, "hint order must be one of: oldest_first, newest_first"),
        ({"references": "off"}, "hint references must be strict or loose"),
        ({"collections": {"/invoice": {}}}, "hint for /invoice: the spec has no collection at that path"),
        ({"collections": {"/invoices": {"prefix": "in_"}}}, "hint for /invoices: unknown setting 'prefix'"),
        (
            {"collections": {"/invoices": {"defaults": {"state": "open"}}}},
            "hint for /invoices: defaults names 'state', which invoices records do not have",
        ),
        (
            {"collections": {"/invoices": {"defaults": {"status": "sent"}}}},
            "hint for /invoices: defaults gives 'status' a value its schema does not allow",
        ),
        (
            {"effects": {"POST /invoices/{id}/send": {"set": {}}}},
            "effect hint for POST /invoices/{id}/send: the spec has no such operation",
        ),
        (
            {"effects": {"POST /invoices": {"set": {"status": "paid"}}}},
            "effect hint for POST /invoices: only an action on a record takes one, and this is stateful",
        ),
        (
            {"effects": {"POST /invoices/{id}/pay": {"status": "paid"}}},
            'effect hint for POST /invoices/{id}/pay: write it as {"set": {field: value}}',
        ),
        (
            {"effects": {"POST /invoices/{id}/pay": {"set": {"paid": True}}}},
            "effect hint for POST /invoices/{id}/pay: set names 'paid', which invoices records do not have",
        ),
    ],
)
def test_a_hint_that_names_nothing_in_the_spec_stops_the_sandbox(spec, hints, message):
    with pytest.raises(SpecError) as error:
        App(spec, hints)
    assert str(error.value) == message


def test_strict_refuses_a_write_the_sandbox_does_not_model(spec, clock):
    strict = Client(App(spec, key=KEY, clock=clock, strict=True))
    customer = strict.customer()["id"]
    key = strict.post("/invoices", form={"customer": customer, "amount": "5"}).body["id"]
    refused = strict.post(f"/invoices/{key}/pay")
    assert refused.status == 501
    assert refused.body["error"]["message"] == (
        "The sandbox does not model what POST /invoices/{id}/pay changes. Nothing was changed."
    )
    last = strict.get("/_sandbox/journal").body["entries"][-1]
    assert (last["status"], last["applied"], last["error"]) == (501, False, refused.body["error"]["message"])
    assert strict.get("/reports/summary").status == 200  # reads are still answered from the spec
    assert strict.get("/_sandbox").body["writes_not_modelled"] == 1


def test_strict_lets_an_action_through_once_a_hint_gives_its_effect(spec, clock):
    hints = {"effects": {"POST /invoices/{id}/pay": {"set": {"status": "paid"}}}}
    strict = Client(App(spec, hints, key=KEY, clock=clock, strict=True))
    customer = strict.customer()["id"]
    key = strict.post("/invoices", form={"customer": customer, "amount": "5"}).body["id"]
    assert strict.post(f"/invoices/{key}/pay").body["status"] == "paid"
    assert strict.get("/_sandbox").body["writes_not_modelled"] == 0


def test_an_operation_with_no_records_behind_it_answers_from_the_spec(api):
    summary = api.get("/reports/summary")
    assert (summary.status, summary.body, summary.headers["Sandbox-Mode"]) == (200, {"open": 3}, "canned")
    assert api.get("/ping").body == {"ok": False, "region": "eu"}


def test_what_the_sandbox_cannot_serve_it_refuses_plainly(api):
    reply = api.get("/invoices/abc/pdf")
    assert reply.status == 501
    assert reply.body["error"]["message"] == (
        "The sandbox does not serve GET /invoices/{id}/pdf: the response is not JSON. Nothing was changed."
    )


def test_a_hint_orders_a_list_newest_first(clock):
    newest = Client(App(Spec(document()), {"order": "newest_first"}, key=KEY, clock=clock))
    newest.customer(name="first")
    newest.customer(name="second")
    assert [c["name"] for c in newest.get("/customers").body["data"]] == ["second", "first"]


def test_a_hint_gives_ids_a_prefix(clock):
    hinted = Client(App(Spec(document()), {"collections": {"/customers": {"id_prefix": "cus_"}}}, key=KEY, clock=clock))
    assert hinted.customer()["id"].startswith("cus_")
