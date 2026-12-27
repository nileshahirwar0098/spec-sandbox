import pytest

from spec_sandbox import paging as pages
from spec_sandbox.infer import Plan


def route(spec, key):
    return next(r for r in Plan(spec).routes if r.op.key == key)


def test_each_list_is_read_for_how_it_pages(spec):
    customers = pages.read(spec, route(spec, "GET /customers"))
    assert (customers.style, customers.cursor, customers.before, customers.size, customers.default) == (
        "after_id", "starting_after", "ending_before", "limit", 10,
    )  # fmt: skip
    assert customers.more_at == ["has_more"]
    invoices = pages.read(spec, route(spec, "GET /invoices"))
    assert (invoices.style, invoices.cursor, invoices.size, invoices.next_at, invoices.total_at) == (
        "token", "cursor", "page_size", ["next_cursor"], ["total"],
    )  # fmt: skip
    vendors = pages.read(spec, route(spec, "GET /vendors"))
    assert (vendors.style, vendors.cursor, vendors.size, vendors.total_at) == (
        "page",
        "page",
        "per_page",
        ["total_count"],
    )
    tasks = pages.read(spec, route(spec, "GET /tasks"))
    assert (tasks.style, tasks.cursor, tasks.size) == ("offset", "offset", "limit")
    assert pages.read(spec, route(spec, "GET /customers/{customer_id}/notes")).style == "none"


def test_paging_is_described_in_words(spec):
    text = pages.read(spec, route(spec, "GET /customers")).describe()
    assert text == "starting_after takes the id of the last record seen; page size in limit"


def test_a_cursor_token_round_trips_and_a_made_up_one_is_refused():
    assert pages.decode(pages.encode(40)) == 40
    with pytest.raises(pages.BadCursor):
        pages.decode("not-a-token")


def names(reply, key="data", field="name"):
    return [record[field] for record in reply.body[key]]


def test_paging_by_the_id_of_the_last_record(api):
    made = [api.customer(name=f"c{i}")["id"] for i in range(5)]
    first = api.get("/customers?limit=2")
    assert names(first) == ["c0", "c1"] and first.body["has_more"] is True
    assert first.body["object"] == "list" and first.body["url"] == "/customers"
    second = api.get(f"/customers?limit=2&starting_after={made[1]}")
    assert names(second) == ["c2", "c3"] and second.body["has_more"] is True
    last = api.get(f"/customers?limit=2&starting_after={made[3]}")
    assert names(last) == ["c4"] and last.body["has_more"] is False
    assert names(api.get(f"/customers?limit=2&ending_before={made[3]}")) == ["c1", "c2"]


def test_the_page_size_has_the_default_and_the_limits_the_spec_gives(api):
    for i in range(12):
        api.customer(name=f"c{i}")
    assert len(api.get("/customers").body["data"]) == 10
    too_many = api.get("/customers?limit=101")
    assert too_many.status == 400 and too_many.body["error"] == {
        "code": "invalid_request", "message": "limit must be at most 100.", "field": "limit",
    }  # fmt: skip
    assert api.get("/customers?limit=ten").status == 400


def test_a_cursor_for_a_record_that_is_not_there_is_refused(api):
    reply = api.get("/customers?starting_after=ghost")
    assert reply.status == 400 and reply.body["error"]["field"] == "starting_after"


def test_paging_by_token(api):
    customer = api.customer()["id"]
    for amount in range(1, 6):
        api.post("/invoices", form={"customer": customer, "amount": str(amount)})
    seen, cursor = [], None
    for _ in range(5):
        reply = api.get("/invoices" + (f"?cursor={cursor}" if cursor else ""))
        assert reply.body["total"] == 5
        seen.append([i["amount"] for i in reply.body["items"]])
        cursor = reply.body.get("next_cursor")
        if cursor is None:
            break
    assert seen == [[1, 2], [3, 4], [5]]
    assert api.get("/invoices?cursor=made-up").status == 400


def test_paging_by_page_number(api):
    api.put("/vendors", {"Vendors": [{"Name": n} for n in "abc"]})
    assert names(api.get("/vendors"), "Vendors", "Name") == ["a", "b"]
    second = api.get("/vendors?page=2&per_page=2")
    assert names(second, "Vendors", "Name") == ["c"] and second.body["total_count"] == 3


def test_paging_by_offset(api):
    for name in "abc":
        api.post("/tasks", {"data": {"name": name}})
    assert names(api.get("/tasks?limit=2&offset=1")) == ["b", "c"]
    assert names(api.get("/tasks")) == ["a", "b", "c"]
