# spec-sandbox

`spec-sandbox` turns an OpenAPI 3 spec into a sandbox that keeps state. A record a client creates is there on the next read, in the list, under a filter and under the parent it was created for. A write that breaks the spec is refused in the error shape the spec documents. There is no code for any one app.

Unofficial. Not affiliated with Refold or with any vendor whose spec is named here. Built with Claude Code.

## The problem

Refold tests a workflow's write actions on a sandbox instead of a live account, for apps that have a sandbox image. From Refold's docs, read on 27 December 2026:

> **Sandbox Only Where an Image Exists**: Sandbox test runs offer a sandbox profile only for apps that have a sandbox image.

([December 2026 changelog](https://docs.refold.ai/v3/changelog/2026/december))

> `There is no sandbox image for <app> yet, so it can't be tested on sandbox. Run it without sandbox instead.`

([Workflow Testing](https://docs.refold.ai/v3/workflows/testing))

For an app with no image, a write is tested on the live account. The build-connector skill in [Refold's plugin](https://github.com/gocobalt/refold-official-plugin/blob/main/skills/build-connector/SKILL.md) says what that means: "a create, update, delete or attach test writes real records to it, and they stay there". Without the user's yes, the skill tests "only read actions" and reports "the write actions as untested". The changelog adds that when a user skips the credentials form, the Workflow Agent "continues with a mock from the app's response schema and says the workflow is untested against that app".

Refold's [Universal Connector](https://docs.refold.ai/v3/connectors/universal-connector) already takes an OpenAPI spec ("One `.json` or `.yaml` file, or the URL it's published at") to build a connector's actions. `spec-sandbox` reads the same file and builds a sandbox for that app.

Refold's public docs do not say how its sandbox images are made, so this may repeat work Refold has done. Nothing here was run against Refold.

## Quick start

```
git clone https://github.com/nileshahirwar0098/spec-sandbox
cd spec-sandbox
pip install ".[yaml,check]"
spec-sandbox serve examples/ledger.json
```

It needs Python 3.10 or later. The sandbox itself uses the standard library only. The `yaml` extra adds PyYAML for YAML specs, and the `check` extra adds openapi-schema-validator, which `spec-sandbox check` uses to validate replies.

`examples/ledger.json` is a made-up API (Ledgerly, 27 operations), so the sandbox can be tried without a vendor's file. A spec can also be an address:

```
spec-sandbox plan https://raw.githubusercontent.com/stripe/openapi/master/openapi/spec3.json
```

| Command | What it does |
|---|---|
| `spec-sandbox plan SPEC` | Says what the sandbox would do for each operation, without serving anything |
| `spec-sandbox check SPEC` | Runs every collection through create, read, change, list and delete, and validates each reply against the schema the spec documents |
| `spec-sandbox serve SPEC` | Serves the sandbox on `127.0.0.1:4010` |
| `spec-sandbox image SPEC --out DIR` | Writes a Docker build folder for that one app's sandbox |

## What the sandbox does with each operation

The sandbox reads the paths. `GET /customers` beside `GET /customers/{id}` is a collection of records, a `POST` on the collection creates one, and `/customers/{id}/notes` belongs to its customer. Every operation gets one of four modes, and every reply names its mode in a `Sandbox-Mode` header.

| Mode | Operations | What the sandbox does |
|---|---|---|
| `stateful` | Create, read, change, delete, list | Keeps the records. Validates the request against the spec. Pages the list the way the spec's parameters say (after an id, a cursor token, a page number or an offset). |
| `echo` | An action on one record, such as `POST /invoices/{id}/pay` | Returns the stored record. A spec does not say what an action changes, so nothing changes unless a hint names the fields to set. |
| `canned` | Everything else that answers JSON, such as search, batch and reports | Answers from the response schema or the spec's example. Keeps nothing. |
| `refused` | A multipart upload, or a reply that is not JSON | Answers 501 and changes nothing. |

`spec-sandbox plan examples/ledger.json` prints:

```
Ledgerly 2.4: 27 operations
  stateful    23  create, read, change, delete and list on records the sandbox keeps
  echo         1  an action on a record: answers with the stored record, and its effect is not modelled
  canned       2  answered from the response schema, nothing kept
  refused      1  not served: the sandbox answers 501 and changes nothing
writes among the echo and canned operations: 1 (serve --strict answers them with 501)
sign-in the spec asks for: http bearer, key in header X-Api-Key, oauth2
collections: 6, of which 5 take writes
  /customers  [create retrieve update delete list]  id in id  paging: starting_after takes the id of the last record seen; page size in limit
  /customers/{customer_id}/notes  [create retrieve delete list]  id in id  paging: all records in one reply
  /invoices  [create retrieve update list]  id in id  paging: cursor takes the token from the reply before; page size in page_size
  /tasks  [create retrieve update delete list]  id in gid  paging: offset is a count of records to skip; page size in limit
  /users  [retrieve]  id in gid
  /vendors  [create retrieve update list]  id in VendorID  paging: page is a page number; page size in per_page
```

A stored record holds every field the client sent that the response schema also has, a generated id that fits the spec's format, pattern or enum for it, timestamps, and the values the schema fixes. A field nobody wrote is null where the schema allows null and the emptiest valid value where it does not.

A test must not pass on a write that did nothing. With `serve --strict`, a write the sandbox does not model answers 501 ("The sandbox does not model what POST /invoices/{id}/pay changes. Nothing was changed.") instead of a 200. Refold's testing page describes the same split for its own sandboxes: "Some actions of an app on sandbox can't run there. A run that reaches one stops at that node, before the node sends anything to the app". `plan --all` lists every operation with its mode before any test runs.

## A session

Real output from `spec-sandbox serve examples/ledger.json`, with `B=http://127.0.0.1:4010`, `K="Authorization: Bearer sandbox-key"` and `J="Content-Type: application/json"`. Where a command uses `-i`, the header lines that are not about the sandbox are left out.

A write is kept, and a filter finds it:

```
$ curl -s -H "$K" -H "$J" -d '{"name": "Acme Traders", "email": "ap@acme.example"}' $B/v2/customers
{"id": "043ifnjhhdulkj3r", "object": "customer", "name": "Acme Traders", "email": "ap@acme.example", "balance": 0, "active": true, "created_at": "2026-12-27T17:26:31Z", "updated_at": "2026-12-27T17:26:31Z"}

$ curl -s -H "$K" "$B/v2/customers?email=ap@acme.example"
{"object": "list", "data": [{"id": "043ifnjhhdulkj3r", "object": "customer", "name": "Acme Traders", "email": "ap@acme.example", "balance": 0, "active": true, "created_at": "2026-12-27T17:26:31Z", "updated_at": "2026-12-27T17:26:31Z"}], "has_more": false, "url": "/customers"}
```

A misspelt field and a customer that does not exist are both refused with 400, in the error shape this spec documents:

```
$ curl -s -H "$K" -H "$J" -d '{"nmae": "Acme"}' $B/v2/customers
{"error": {"code": "invalid_request", "message": "nmae is not a field this operation takes.", "field": "nmae"}}

$ curl -s -H "$K" -d customer=cus_nope -d amount=250 $B/v2/invoices
{"error": {"code": "invalid_request", "message": "No such customers record: 'cus_nope'.", "field": "customer"}}
```

An invoice for the real customer (a form body, as this spec asks), then an action whose effect the spec does not state:

```
$ curl -s -H "$K" -d customer=043ifnjhhdulkj3r -d amount=250 $B/v2/invoices
{"id": "f9f66e3d-d158-484e-9b41-b9da5ce5573b", "customer": "043ifnjhhdulkj3r", "amount": 250, "status": "draft", "lines": [], "created": 1798392392}

$ curl -s -i -H "$K" -X POST $B/v2/invoices/f9f66e3d-d158-484e-9b41-b9da5ce5573b/pay
HTTP/1.1 200 OK
Sandbox-Mode: echo
{"id": "f9f66e3d-d158-484e-9b41-b9da5ce5573b", "customer": "043ifnjhhdulkj3r", "amount": 250, "status": "draft", "lines": [], "created": 1798392392}
```

The reply to a create is lost after the write lands. The retry with the same key gets the first reply and writes nothing new:

```
$ curl -s -H "$J" -d '{"status": 500, "after_write": true, "path": "createCustomer"}' $B/_sandbox/faults
{"id": 1, "status": 500, "times": 1, "method": null, "path": "createCustomer", "after_write": true, "delay_ms": 0, "retry_after": null, "body": null}

$ curl -s -i -H "$K" -H "$J" -H "Idempotency-Key: k-1" -d '{"name": "Globex"}' $B/v2/customers
HTTP/1.1 500 Internal Server Error
Sandbox-Fault: 1
{"error": {"code": "server_error", "message": "Injected fault."}}

$ curl -s -i -H "$K" -H "$J" -H "Idempotency-Key: k-1" -d '{"name": "Globex"}' $B/v2/customers
HTTP/1.1 201 Created
Idempotent-Replayed: true
{"id": "eork8q8fz6s4dfzs", "object": "customer", "name": "Globex", "email": null, "balance": 0, "active": true, "created_at": "2026-12-27T17:26:32Z", "updated_at": "2026-12-27T17:26:32Z"}
```

`GET /_sandbox/journal` holds every request with its body. These are its entries for the requests above, one per line, with the operation, the status and whether a write was applied:

```
1 POST createCustomer  201 applied
2 POST createCustomer  400 not applied          nmae is not a field this operation takes.
3 POST createInvoice   400 not applied          No such customers record: 'cus_nope'.
4 POST createInvoice   200 applied
5 POST payInvoice      200 not applied
6 POST createCustomer  500 applied     fault 1
7 POST createCustomer  201 replayed
```

Line 5 is the `echo` action, a 200 that changed nothing, and the journal says so. Line 6 is the lost reply. The client saw a 500 and the write was applied.

## Results on 12 public specs

`spec-sandbox check` ran on each spec as its publisher had it on 27 December 2026. For every collection it creates a record, reads it back, changes it, finds it in the list and deletes it, through the code the server uses. It validates each reply against the response schema in the spec with openapi-schema-validator 0.9.0.

| Spec | Operations | Stateful | Echo | Canned | Refused | Collections | Pass every step | Replies that fit the schema | Fields read back as written |
|---|---|---|---|---|---|---|---|---|---|
| [Stripe](https://github.com/stripe/openapi) 2026-09-30.endive | 612 | 419 | 88 | 103 | 2 | 126 | 123 | 447 of 447 | 369 of 374 |
| [Xero Accounting](https://github.com/XeroAPI/Xero-OpenAPI) 21.0.0 | 235 | 106 | 3 | 100 | 26 | 26 | 26 | 95 of 95 | 269 of 271 |
| [Asana](https://github.com/Asana/openapi) 1.0 | 311 | 188 | 23 | 99 | 1 | 60 | 57 | 212 of 218 | 170 of 170 |
| [HubSpot Contacts](https://github.com/HubSpot/HubSpot-public-api-spec-collection) v3 | 13 | 5 | 0 | 8 | 0 | 1 | 1 | 5 of 5 | 1 of 2 |
| [Twilio Api](https://github.com/twilio/twilio-oai) 1.0.0 | 197 | 163 | 0 | 34 | 0 | 43 | 43 | 163 of 163 | 91 of 91 |
| [Zendesk Support](https://developer.zendesk.com/zendesk/oas.yaml) 2.0.0 | 700 | 367 | 10 | 320 | 3 | 100 | 99 | 356 of 356 | 343 of 343 |
| [Intercom](https://github.com/intercom/Intercom-OpenAPI) 2.11 | 108 | 66 | 4 | 38 | 0 | 21 | 20 | 65 of 65 | 28 of 29 |
| [Jira Cloud platform](https://developer.atlassian.com/cloud/jira/platform/swagger-v3.v3.json) | 632 | 220 | 16 | 395 | 1 | 75 | 71 | 216 of 219 | 100 of 100 |
| [GitHub REST](https://github.com/github/rest-api-description) 1.1.4 | 1,307 | 555 | 10 | 737 | 5 | 179 | 156 | 446 of 451 | 185 of 191 |
| [Box Platform](https://github.com/box/box-openapi) 2024.0 | 295 | 169 | 6 | 115 | 5 | 47 | 44 | 157 of 157 | 107 of 107 |
| [PagerDuty](https://github.com/PagerDuty/api-schema) 2.0.0 | 477 | 312 | 5 | 160 | 0 | 80 | 71 | 283 of 296 | 300 of 302 |
| [Plaid](https://github.com/plaid/plaid-openapi) 2020-09-14 | 354 | 3 | 0 | 342 | 9 | 2 | 2 | 3 of 3 | 0 of 0 |
| Total | 5,241 | 2,573 | 165 | 2,451 | 52 | 760 | 713 | 2,448 of 2,475 | 1,963 of 1,980 |

None of these spec files is in this repository. `spec-sandbox check` followed by a spec's address repeats a row, as long as the publisher has not changed the file since.

How to read the table:

- 713 of 760 collections pass every step.
- 27 more could not be asked, 19 of them in GitHub's spec. The check did not manage to write a request the spec accepts, for example where a required field is nested in a way it does not fill or must match a pattern it cannot write text for. That is a limit of the check, and those operations went untested.
- 20 collections fail a step. Counted by step across the twelve specs: 17 replies or documented errors did not fit the schema, 10 replies held a value that fits more than one alternative of a `oneOf`, 3 writes read back differently because the API converts the value (Stripe turns the word `now` into a time), and 3 lists did not contain the record just made.
- 2,448 of 2,475 replies fit the schema the spec documents. The built-in validator checked 10 of them (7 in Zendesk's spec, 3 in Intercom's), because the library could not read their schemas: a `type: 'null'` in a 3.0 document, or a reference that points at nothing.
- Plaid is the kind of API this does not suit. Every call is a `POST` to an action path, so 3 of its 354 operations keep state and the rest are canned.

The first four specs were used while the code was written. The other eight were run after it. On their first run three of them crashed it (a reference that points at nothing, a reference through a list, a YAML 1.1 quirk) and Twilio passed 0 of 26 collections (ids that must match a pattern, paths that end in `.json`, path values named differently from one path to the next). The fixes are general and there is still no code for any one app, but none of the twelve is an unseen spec any more.

## Stripe's own library against the sandbox

`demo/stripe_sdk.py` drives a Stripe address with Stripe's Python library (17.2.0) and checks expectations written from Stripe's API documentation. It ran against the sandbox made from Stripe's spec with no hints, and against [stripe-mock](https://github.com/stripe/stripe-mock) 0.208.0, the mock server Stripe publishes.

| Expectation | spec-sandbox | stripe-mock |
|---|---|---|
| A new customer comes back with the email it was given | held | held |
| Reading the customer returns what was written | held | no |
| A change is there on the next read, and metadata keys merge | held | no |
| Five more customers, read two at a time, all come back once | held | no |
| Listing by email finds that one customer | held | no |
| An id that was never created is refused | held | no |
| A misspelt parameter is refused | held | held |
| A price belongs to the product it was created for | held | no |
| A tax id added under the customer reads back under the customer | held | no |
| An invoice for a customer that does not exist is refused | held | no |
| A create repeated with the same idempotency key makes one record | held | no |
| A deleted customer is gone from the list | held | no |
| Total | 12 of 12 | 2 of 12 |

stripe-mock is doing what its README says it does: "stripe-mock is stateless. Data you send on a `POST` request will be validated, but it will be completely ignored beyond that." The README also says "We are currently **not** planning to add statefulness or more sophisticated testing features to stripe-mock." The table measures the gap between a mock that keeps nothing and a sandbox that keeps state.

To repeat it, with Stripe's `openapi/spec3.json` saved as `stripe.json`:

```
pip install stripe
spec-sandbox serve stripe.json --key sk_test_sandbox
python demo/stripe_sdk.py http://127.0.0.1:4010 sk_test_sandbox

docker run --rm -p 127.0.0.1:12111:12111 stripe/stripe-mock
python demo/stripe_sdk.py http://127.0.0.1:12111 sk_test_123
```

`--effects` adds two expectations that Stripe's spec does not state: a finalized invoice is `open`, and an invoice paid outside Stripe is `paid`. With no hints the sandbox holds 12 of 14, and the two it misses are those two. With the 14 lines of `examples/stripe.hints.json` it holds 14 of 14. stripe-mock holds 2 of 14.

The script was not run against Stripe itself. The Stripe side of each expectation comes from Stripe's documentation.

## Testing what goes wrong

The controls live under `/_sandbox` and take no credentials.

| Endpoint | Use |
|---|---|
| `GET /_sandbox` | What is served, the credentials it accepts, how many records it holds |
| `GET /_sandbox/plan` | The mode of every operation |
| `GET /_sandbox/state` | Every record |
| `POST /_sandbox/seed` | Add records, as `{"/customers": [{"id": "cus_1", "name": "Seeded"}]}` |
| `POST /_sandbox/reset` | Back to the records it started with. Clears the journal, the faults and the idempotency keys. |
| `GET` or `DELETE /_sandbox/journal` | Every request: operation, status, whether a write was applied, the body that was sent |
| `GET`, `POST` or `DELETE /_sandbox/faults` | Failures to inject |
| `POST /_sandbox/tokens/expire` | Expire every OAuth access token now |
| `PUT /_sandbox/rate-limit` | `{"requests": 2, "seconds": 60}` for each credential. Over the limit, the answer is 429 with `Retry-After`. |

A fault is a JSON object with any of `status`, `times`, `method`, `path`, `after_write`, `delay_ms`, `retry_after` and `body`. `path` matches a request path, a path as the spec writes it, or an operation id. `after_write: true` applies the write and then answers with the fault, which is the case a retry has to survive. A `POST`, `PUT` or `PATCH` that repeats an `Idempotency-Key` gets the first reply again with `Idempotent-Replayed: true`. The same key on a different request gets 409.

## Signing in

The sandbox accepts one key from the start (`--key`, default `sandbox-key`) as a bearer token, as the username of basic auth, or in the header or query parameter the spec declares for an API key.

For OAuth 2.0 it serves a token endpoint at `/_sandbox/oauth/token` and at the path of the spec's own `tokenUrl`, with the client `sandbox-client` and the secret `sandbox-secret`. It takes the client credentials, authorization code and refresh token grants. The authorize endpoint redirects at once with a code. Access tokens last `--token-ttl` seconds, and `POST /_sandbox/tokens/expire` ends them early, so a test can watch a connector refresh.

An operation the spec leaves open needs no credentials. HubSpot's Contacts spec marks every operation that way, and `--require-auth` asks for credentials anyway.

## Hints

A spec leaves some things out. A hints file adds them for one app. This is `examples/stripe.hints.json`:

```json
{
  "order": "newest_first",
  "collections": {
    "/v1/customers": { "id_prefix": "cus_" },
    "/v1/products": { "id_prefix": "prod_" },
    "/v1/prices": { "id_prefix": "price_" },
    "/v1/invoices": { "id_prefix": "in_", "defaults": { "status": "draft" } }
  },
  "effects": {
    "POST /v1/invoices/{invoice}/finalize": { "set": { "status": "open" } },
    "POST /v1/invoices/{invoice}/pay": { "set": { "status": "paid" } },
    "POST /v1/invoices/{invoice}/void": { "set": { "status": "void" } }
  }
}
```

| Hint | Meaning |
|---|---|
| `order` | `oldest_first` (the default) or `newest_first`, for every list or for one collection |
| `collections.<path>.id_prefix`, `id_field` | How ids look, and which field holds them when the sandbox guesses wrong |
| `collections.<path>.defaults` | Fields a new record starts with |
| `effects.<METHOD path>.set` | The fields an action sets. This makes an `echo` operation a modelled one. |
| `references` | `strict` (the default) or `loose`. `loose` accepts a write that names a record that is not there. |

The sandbox reads the file at start and refuses a hint that names a field the record does not have, or a value the field's schema does not allow.

## One image for each app

```
spec-sandbox image stripe.json --out build/stripe --tag stripe-sandbox \
    --hints examples/stripe.hints.json --seed examples/stripe.seed.json
docker build -t stripe-sandbox build/stripe
docker run --rm -p 127.0.0.1:4010:4010 -v stripe-data:/data stripe-sandbox --key sk_test_sandbox
```

The build folder holds the spec, the hints, the seed, this package and a Dockerfile: `python:3.12-slim`, a user that is not root, a `/data` volume for the records and a health check. Arguments after the image name go to `serve`, so `--strict` and `--key` work there.

Measured for Stripe's spec on a laptop: the image is 183 MB, the first reply came 1.2 seconds after `docker run`, Stripe's library held 14 of 14 against the container, and the records that run wrote were all there after `docker restart`.

## Limits

- A spec does not state what an action changes. `echo` operations change nothing without an `effects` hint, and `--strict` refuses them.
- Values the API converts or derives are stored as written. Stripe's `now`, a total, and a status that follows from other fields are examples.
- The sandbox knows a server-side default only when the schema or a hint gives it.
- A field nobody wrote holds null, or the emptiest value its schema allows: empty text, 0, an empty list.
- A list filters by equality on the record's own top-level fields. Search, sort, expand and batch operations are canned.
- A write that names another record is checked only where the spec shows which record the field points at. Stripe's spec does that for 133 fields. The other eleven specs do it for none, so there the sandbox accepts an id that does not exist.
- A deleted record is gone. Stripe still returns a deleted customer by id, with `deleted: true`.
- There are no webhooks or events.
- Multipart bodies and replies that are not JSON are refused with 501. Swagger 2 documents are not read.
- OAuth is one client with no consent screen. Scopes are stored and not enforced, and PKCE is not checked.
- A reused idempotency key on a different request answers 409, whatever the real API answers.
- The control endpoints take no credentials, so the port belongs on localhost or a private network.
- State lives in memory and in one JSON file, in one process.

## What was checked and what was not

Checked on 27 December 2026:

- 179 tests pass on Python 3.12 on Windows and on Python 3.10 in a clean `python:3.10-slim` container. Without the two optional libraries, 173 pass and 6 are skipped.
- `ruff format` and `ruff check` are clean.
- `check` on the twelve specs in the table.
- Stripe's library against the sandbox, against the Docker image, and against stripe-mock.
- The session in this README is real output.

Not checked:

- Nothing was run against Refold. Whether an image like this fits the way Refold runs its sandboxes is not known.
- Nothing was run against Stripe, Xero, Asana, HubSpot or any other real API. The sandbox was checked against each spec, and a spec can differ from the API it describes.
- Eleven of the twelve specs were run through `check` only. Stripe's is the one spec a client library was driven against.
- Load, many clients at once, and Python versions other than 3.10 and 3.12.

## Layout

| Path | What is in it |
|---|---|
| `src/spec_sandbox/` | `spec` reads the document, `infer` finds collections and modes, `synth` builds records, `validate` checks requests, `paging`, `auth`, `store`, `app` handles a request, `check` is the self-check, `server` and `cli` |
| `tests/` | 179 tests, on a made-up spec so they need no vendor file |
| `examples/` | The made-up spec, and the hints and seed used for Stripe |
| `demo/stripe_sdk.py` | The script behind the Stripe table |

## Licence

MIT. See `LICENSE`.
