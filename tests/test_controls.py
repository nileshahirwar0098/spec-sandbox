import json
import random

from conftest import KEY, Client

from spec_sandbox import App


def entries(api):
    return api.get("/_sandbox/journal").body["entries"]


def test_the_journal_lists_every_write_and_says_whether_it_changed_anything(api):
    key = api.customer()["id"]
    api.post("/customers", {"nmae": "typo"})
    api.get(f"/customers/{key}")
    api.delete(f"/customers/{key}")
    log = entries(api)
    assert [(e["n"], e["method"], e["path"], e["status"], e["applied"]) for e in log] == [
        (1, "POST", "/customers", 201, True),
        (2, "POST", "/customers", 400, False),
        (3, "DELETE", f"/customers/{key}", 204, True),
    ]
    assert log[0]["operation"] == "createCustomer" and log[0]["request"] == {"name": "Ada"}
    assert log[1]["error"] == "nmae is not a field this operation takes." and log[1]["request"] == {"nmae": "typo"}
    assert api.delete("/_sandbox/journal").body == {"entries": []} and entries(api) == []


def test_the_journal_tells_a_write_that_kept_nothing_from_one_that_did(api):
    customer = api.customer()["id"]
    key = api.post("/invoices", form={"customer": customer, "amount": "5"}).body["id"]
    api.post(f"/invoices/{key}/pay")
    last = entries(api)[-1]
    assert (last["mode"], last["applied"], last["status"]) == ("echo", False, 200)


def test_an_injected_fault_answers_in_place_of_the_operation(api):
    made = api.post(
        "/_sandbox/faults", {"status": 503, "times": 2, "method": "POST", "path": "/customers", "retry_after": 1}
    )
    assert made.status == 201 and made.body["id"] == 1
    first = api.post("/customers", {"name": "Ada"})
    assert (first.status, first.headers["Retry-After"], first.headers["Sandbox-Fault"]) == (503, "1", "1")
    assert first.body == {"error": {"code": "server_error", "message": "Injected fault."}}
    assert api.get("/customers").status == 200  # the fault is for POST only
    assert api.post("/customers", {"name": "Ada"}).status == 503
    assert api.post("/customers", {"name": "Ada"}).status == 201  # twice, as asked
    assert api.get("/_sandbox/faults").body == {"faults": []}
    assert [c["name"] for c in api.get("/customers").body["data"]] == ["Ada"]


def test_a_fault_can_match_an_operation_by_name_and_carry_its_own_body(api):
    api.post("/_sandbox/faults", {"status": 429, "path": "listCustomers", "body": {"slow": "down"}})
    assert (api.get("/customers").status, api.get("/customers").status) == (429, 200)
    api.post("/_sandbox/faults", {"status": 500, "path": "/customers/{customer_id}"})
    assert api.get("/customers/anything").status == 500


def test_a_lost_reply_the_write_lands_and_the_client_sees_a_failure(api):
    api.post("/_sandbox/faults", {"status": 500, "after_write": True, "path": "createCustomer"})
    lost = api.post("/customers", {"name": "Ada"}, headers={"Idempotency-Key": "k1"})
    assert lost.status == 500
    assert [c["name"] for c in api.get("/customers").body["data"]] == ["Ada"]  # it was written
    retry = api.post("/customers", {"name": "Ada"}, headers={"Idempotency-Key": "k1"})
    assert (retry.status, retry.headers["Idempotent-Replayed"]) == (201, "true")
    assert len(api.get("/customers").body["data"]) == 1  # and the retry did not write it twice
    log = entries(api)
    assert [(e["status"], e["applied"], e["replayed"], e["fault"]) for e in log] == [
        (500, True, False, 1),
        (201, False, True, None),
    ]


def test_without_an_idempotency_key_the_same_retry_writes_twice(api):
    api.post("/_sandbox/faults", {"status": 500, "after_write": True})
    assert api.post("/customers", {"name": "Ada"}).status == 500
    assert api.post("/customers", {"name": "Ada"}).status == 201
    assert len(api.get("/customers").body["data"]) == 2


def test_an_idempotency_key_reused_for_another_request_is_refused(api):
    api.post("/customers", {"name": "Ada"}, headers={"Idempotency-Key": "k1"})
    other = api.post("/customers", {"name": "Bo"}, headers={"Idempotency-Key": "k1"})
    assert other.status == 409 and "Idempotency-Key" in other.body["error"]["message"]
    assert len(api.get("/customers").body["data"]) == 1


def test_a_slow_reply_is_asked_for_with_a_delay_alone(api):
    api.post("/_sandbox/faults", {"delay_ms": 250})
    slow = api.get("/customers")
    assert (slow.status, slow.delay) == (200, 0.25)
    assert api.get("/customers").delay == 0


def test_a_fault_that_makes_no_sense_is_refused(api):
    assert api.post("/_sandbox/faults", {"status": 99}).body == {"error": "status must be an HTTP status"}
    assert api.post("/_sandbox/faults", {"stauts": 500}).body == {"error": "unknown fault field: stauts"}
    assert api.post("/_sandbox/faults", {"times": 0}).status == 400
    assert api.post("/_sandbox/faults", {"delay_ms": 5, "after_write": True}).status == 400


def test_a_request_limit_answers_429_with_the_wait_and_then_lifts(api, clock):
    assert api.put("/_sandbox/rate-limit", {"requests": 2, "seconds": 10}).body == {
        "limit": {"requests": 2, "seconds": 10.0}
    }
    assert [api.get("/customers").status for _ in range(3)] == [200, 200, 429]
    limited = api.get("/customers")
    assert limited.headers["Retry-After"] == "10" and limited.body["error"]["code"] == "rate_limited"
    clock.now += 4
    assert api.get("/customers").headers["Retry-After"] == "6"
    clock.now += 6
    assert api.get("/customers").status == 200
    assert api.put("/_sandbox/rate-limit", None).body == {"limit": None}
    assert api.put("/_sandbox/rate-limit", {"requests": 0}).status == 400


def test_the_limit_is_counted_for_each_credential(app, api):
    api.put("/_sandbox/rate-limit", {"requests": 1, "seconds": 60})
    assert [api.get("/customers").status, api.get("/customers").status] == [200, 429]
    assert Client(app, key=None).get("/customers", headers={"X-Api-Key": KEY}).status == 429  # the same key
    token = api.call(
        "POST",
        "/oauth/token",
        form={"grant_type": "client_credentials", "client_id": "sandbox-client", "client_secret": "sandbox-secret"},
    ).body
    assert Client(app, key=token["access_token"]).get("/customers").status == 200


def test_reset_goes_back_to_the_seed(spec, clock):
    seeded = Client(App(spec, key=KEY, clock=clock, seed={"/customers": [{"id": "acme", "name": "Acme"}]}))
    seeded.customer()
    seeded.delete("/customers/acme")
    seeded.post("/_sandbox/faults", {"status": 500, "times": 9})
    assert seeded.post("/_sandbox/reset").body == {"reset": True, "records": 1}
    assert [c["id"] for c in seeded.get("/customers").body["data"]] == ["acme"]
    assert seeded.get("/_sandbox/journal").body == {"entries": []}


def test_records_can_be_added_while_it_runs(api):
    customer = api.customer()["id"]
    added = api.post(
        "/_sandbox/seed",
        {"/customers/{customer_id}/notes": [{"text": "seeded", "_parents": {"customer_id": customer}}]},
    )
    assert added.body == {"added": {"/customers/{customer_id}/notes": 1}}
    assert [n["text"] for n in api.get(f"/customers/{customer}/notes").body] == ["seeded"]
    assert api.post("/_sandbox/seed", {"/nowhere": []}).body == {"error": "no collection at /nowhere"}


def test_a_seed_may_name_a_record_that_comes_later_in_the_file(spec, clock):
    seed = {"/invoices": [{"customer": "acme", "amount": 5}], "/customers": [{"id": "acme", "name": "Acme"}]}
    seeded = Client(App(spec, key=KEY, clock=clock, seed=seed))
    assert seeded.get("/invoices?customer=acme").body["total"] == 1


def test_the_state_shows_every_record_by_kind(api):
    key = api.customer()["id"]
    api.post(f"/customers/{key}/notes", {"text": "x"})
    state = api.get("/_sandbox/state").body
    assert state["counts"] == {"Customer": 1, "Note": 1}
    assert state["records"]["Customer"][0]["id"] == key


def test_about_and_plan_describe_the_sandbox(api):
    about = api.get("/_sandbox").body
    assert about["spec"] == {"title": "Ledgerly", "version": "2.4", "base_path": "/v2"}
    assert about["operations"] == {"stateful": 23, "echo": 1, "canned": 2, "refused": 1}
    assert about["credentials"]["key"] == KEY and "/oauth/token" in about["credentials"]["token_paths"]
    plan = {e["operation"]: e for e in api.get("/_sandbox/plan").body["operations"]}
    assert plan["GET /customers"]["paging"].startswith("starting_after takes the id")
    assert plan["POST /invoices/{id}/pay"] == {
        "operation": "POST /invoices/{id}/pay", "id": "payInvoice", "mode": "echo", "kind": "action",
        "collection": "/invoices", "note": "returns the stored record; what the action changes is not in the spec",
    }  # fmt: skip
    assert api.get("/_sandbox/nothing").status == 404


def test_records_are_kept_in_a_file_between_runs(spec, clock, tmp_path):
    path = str(tmp_path / "ledger.state.json")
    first = Client(App(spec, key=KEY, clock=clock, rng=random.Random(1), state=path))
    key = first.customer()["id"]
    first.post(f"/customers/{key}/notes", {"text": "kept"})
    assert json.loads((tmp_path / "ledger.state.json").read_text(encoding="utf-8"))["seq"] == 2
    second = Client(App(spec, key=KEY, clock=clock, rng=random.Random(2), state=path))
    assert second.get(f"/customers/{key}").body["name"] == "Ada"
    assert [n["text"] for n in second.get(f"/customers/{key}/notes").body] == ["kept"]
    assert second.post(f"/customers/{key}/notes", {"text": "next"}).body["id"] == 1002  # numbering goes on
    assert len(second.get("/_sandbox/journal").body["entries"]) == 3
