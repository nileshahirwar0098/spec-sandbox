"""Drive a Stripe API address with Stripe's own Python library and print which expectations held.

    python demo/stripe_sdk.py http://127.0.0.1:4010 sk_test_sandbox
    python demo/stripe_sdk.py http://127.0.0.1:4010 sk_test_sandbox --effects

Each expectation is written from Stripe's documentation of its API. The script reads and writes only
through the library. It was run against the sandbox and against stripe-mock, and it was not run against
Stripe itself. With --effects it also checks what finalizing and paying an invoice do. Stripe's OpenAPI
spec does not state those two effects, so the sandbox needs examples/stripe.hints.json for them.
"""

from __future__ import annotations

import sys
import uuid

import stripe


def main(base: str, key: str, effects: bool = False) -> int:
    client = stripe.StripeClient(key, base_addresses={"api": base}, max_network_retries=0)
    tag = uuid.uuid4().hex[:8]
    email = f"ada-{tag}@example.com"
    results: list[tuple[bool, str, str]] = []
    state: dict = {}

    def expect(label: str):
        def wrap(step):
            try:
                held, detail = step()
            except Exception as error:  # the point is to report, whatever went wrong
                held, detail = False, f"{type(error).__name__}: {str(error)[:90]}"
            results.append((bool(held), label, detail))
            return step

        return wrap

    @expect("a new customer comes back with the email it was given")
    def _():
        params = {"email": email, "name": "Ada", "metadata": {"tier": "gold"}}
        state["customer"] = made = client.v1.customers.create(params=params)
        return made.email == email, f"email {made.email!r}"

    @expect("reading the customer returns what was written")
    def _():
        read = client.v1.customers.retrieve(state["customer"].id)
        held = (read.id, read.email, read.name) == (state["customer"].id, email, "Ada")
        return held, f"name {read.name!r}, email {read.email!r}"

    @expect("a change is there on the next read, and metadata keys merge")
    def _():
        client.v1.customers.update(state["customer"].id, params={"name": "Ada Lovelace", "metadata": {"plan": "pro"}})
        read = client.v1.customers.retrieve(state["customer"].id)
        metadata = read.metadata.to_dict()
        held = read.name == "Ada Lovelace" and metadata == {"tier": "gold", "plan": "pro"}
        return held, f"name {read.name!r}, metadata {metadata}"

    @expect("five more customers, read two at a time, all come back once")
    def _():
        made = {client.v1.customers.create(params={"email": f"c{i}-{tag}@example.com"}).id for i in range(5)}
        seen = [c.id for c in client.v1.customers.list(params={"limit": 2}).auto_paging_iter()]
        wanted = made | {state["customer"].id}
        held = wanted <= set(seen) and len(seen) == len(set(seen))
        return held, f"{len(wanted & set(seen))} of {len(wanted)} found in {len(seen)} listed"

    @expect("listing by email finds that one customer")
    def _():
        found = client.v1.customers.list(params={"email": email}).data
        return [c.id for c in found] == [state["customer"].id], f"{len(found)} found"

    @expect("an id that was never created is refused")
    def _():
        try:
            client.v1.customers.retrieve("cus_never_created")
        except stripe.InvalidRequestError as error:
            return error.http_status == 404, f"HTTP {error.http_status}"
        return False, "answered with a customer"

    @expect("a misspelt parameter is refused")
    def _():
        try:
            client.v1.customers.create(params={"emial": email})
        except stripe.InvalidRequestError as error:
            return error.http_status == 400, f"HTTP {error.http_status}: {str(error)[:60]}"
        return False, "accepted"

    @expect("a price belongs to the product it was created for")
    def _():
        product = client.v1.products.create(params={"name": f"Plan {tag}"})
        price = client.v1.prices.create(params={"product": product.id, "unit_amount": 1200, "currency": "usd"})
        listed = client.v1.prices.list(params={"product": product.id}).data
        held = price.product == product.id and [p.id for p in listed] == [price.id]
        return held, f"product {price.product!r}, {len(listed)} listed for it"

    @expect("a tax id added under the customer reads back under the customer")
    def _():
        customer = state["customer"].id
        made = client.v1.customers.tax_ids.create(customer, params={"type": "eu_vat", "value": "DE999888777"})
        read = client.v1.customers.tax_ids.retrieve(customer, made.id)
        held = read.value == "DE999888777" and read.customer == customer
        return held, f"value {read.value!r}, customer {read.customer!r}"

    @expect("an invoice for a customer that does not exist is refused")
    def _():
        try:
            client.v1.invoices.create(params={"customer": f"cus_missing_{tag}"})
        except stripe.InvalidRequestError as error:
            return error.http_status == 400, f"HTTP {error.http_status}: {str(error)[:60]}"
        return False, "accepted"

    @expect("a create repeated with the same idempotency key makes one record")
    def _():
        again = f"once-{tag}@example.com"
        options = {"idempotency_key": f"key-{tag}"}
        first = client.v1.customers.create(params={"email": again}, options=options)
        second = client.v1.customers.create(params={"email": again}, options=options)
        count = len(client.v1.customers.list(params={"email": again}).data)
        return first.id == second.id and count == 1, f"same id: {first.id == second.id}, {count} with that email"

    if effects:

        @expect("an invoice with a line on it is open once it is finalized")
        def _():
            customer = state["customer"].id
            state["invoice"] = invoice = client.v1.invoices.create(params={"customer": customer})
            line = {"customer": customer, "invoice": invoice.id, "amount": 1500, "currency": "usd"}
            client.v1.invoice_items.create(params=line)
            client.v1.invoices.finalize_invoice(invoice.id)
            read = client.v1.invoices.retrieve(invoice.id)
            return read.status == "open", f"status {read.status!r}"

        @expect("an invoice marked as paid outside Stripe is paid")
        def _():
            client.v1.invoices.pay(state["invoice"].id, params={"paid_out_of_band": True})
            read = client.v1.invoices.retrieve(state["invoice"].id)
            return read.status == "paid", f"status {read.status!r}"

    @expect("a deleted customer is gone")
    def _():
        gone = client.v1.customers.delete(state["customer"].id)
        still = [c.id for c in client.v1.customers.list(params={"email": email}).data]
        return bool(gone.deleted) and not still, f"deleted {gone.deleted}, {len(still)} still listed"

    for held, label, detail in results:
        print(f"{'ok ' if held else 'NO '} {label}  [{detail}]")
    held = sum(1 for r in results if r[0])
    print(f"{held} of {len(results)} held at {base} (stripe library {stripe.VERSION})")
    return 0 if held == len(results) else 1


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a != "--effects"]
    if len(args) != 2:
        sys.exit(__doc__)
    sys.exit(main(args[0], args[1], effects="--effects" in sys.argv[1:]))
