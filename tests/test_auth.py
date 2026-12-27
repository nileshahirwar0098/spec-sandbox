import base64
from urllib.parse import parse_qs, urlsplit

from conftest import KEY, Client

from spec_sandbox import App


def basic(user: str, password: str = "") -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}


def test_a_request_without_credentials_is_refused_in_the_spec_error_shape(app):
    reply = Client(app, key=None).get("/customers")
    assert reply.status == 401 and reply.headers["WWW-Authenticate"] == "Bearer"
    assert reply.body == {"error": {"code": "unauthorized", "message": "No credentials were sent."}}


def test_the_key_is_accepted_as_bearer_as_basic_and_in_the_header_the_spec_names(app):
    anonymous = Client(app, key=None)
    assert Client(app).get("/customers").status == 200
    assert anonymous.get("/customers", headers=basic(KEY)).status == 200
    assert anonymous.get("/customers", headers={"X-Api-Key": KEY}).status == 200
    wrong = anonymous.get("/customers", headers={"X-Api-Key": "guess"})
    assert (
        wrong.status == 401 and wrong.body["error"]["message"] == "These credentials were not issued by this sandbox."
    )


def test_an_operation_the_spec_leaves_open_needs_nothing(app):
    assert Client(app, key=None).get("/ping").status == 200


def test_every_operation_can_be_made_to_ask(spec):
    strict = App(spec, key=KEY, always_auth=True)
    assert Client(strict, key=None).get("/ping").status == 401


def token(api, **form):
    return api.call("POST", "/oauth/token", form=form, headers={"Authorization": ""})


def test_the_token_endpoint_is_served_at_the_path_the_spec_gives(app):
    assert "/oauth/token" in app.auth.token_paths and "/oauth/authorize" in app.auth.authorize_paths
    assert app.auth.kinds == ["http bearer", "key in header X-Api-Key", "oauth2"]


def test_client_credentials_give_a_token_that_works(app, api):
    reply = token(
        api, grant_type="client_credentials", client_id="sandbox-client", client_secret="sandbox-secret", scope="write"
    )
    assert reply.status == 200 and reply.headers["Cache-Control"] == "no-store"
    assert reply.body["token_type"] == "bearer" and reply.body["expires_in"] == 3600 and reply.body["scope"] == "write"
    assert Client(app, key=reply.body["access_token"]).get("/customers").status == 200


def test_the_client_may_sign_in_with_basic(api):
    reply = api.call(
        "POST",
        "/_sandbox/oauth/token",
        form={"grant_type": "client_credentials"},
        headers=basic("sandbox-client", "sandbox-secret"),
    )
    assert reply.status == 200


def test_a_wrong_secret_and_an_unknown_grant_are_refused(api):
    wrong = token(api, grant_type="client_credentials", client_id="sandbox-client", client_secret="guess")
    assert (wrong.status, wrong.body["error"]) == (401, "invalid_client")
    odd = token(api, grant_type="password", client_id="sandbox-client", client_secret="sandbox-secret")
    assert (odd.status, odd.body["error"]) == (400, "unsupported_grant_type")


def test_a_token_expires_and_a_refresh_gives_a_new_one(app, api, clock):
    first = token(api, grant_type="client_credentials", client_id="sandbox-client", client_secret="sandbox-secret").body
    clock.now += 3601
    late = Client(app, key=first["access_token"]).get("/customers")
    assert late.status == 401 and late.body["error"]["message"] == "The access token has expired."
    again = token(
        api,
        grant_type="refresh_token",
        refresh_token=first["refresh_token"],
        client_id="sandbox-client",
        client_secret="sandbox-secret",
    )
    assert again.status == 200 and again.body["access_token"] != first["access_token"]
    assert again.body["refresh_token"] == first["refresh_token"]
    assert Client(app, key=again.body["access_token"]).get("/customers").status == 200
    unknown = token(
        api,
        grant_type="refresh_token",
        refresh_token="guess",
        client_id="sandbox-client",
        client_secret="sandbox-secret",
    )
    assert (unknown.status, unknown.body["error"]) == (400, "invalid_grant")


def test_a_test_can_expire_every_token_at_once(app, api):
    first = token(api, grant_type="client_credentials", client_id="sandbox-client", client_secret="sandbox-secret").body
    assert api.post("/_sandbox/tokens/expire").body == {"expired": 1}
    assert Client(app, key=first["access_token"]).get("/customers").status == 401
    assert api.get("/customers").status == 200  # the starting key does not expire


def test_the_authorization_code_flow(app, api):
    target = "/oauth/authorize?response_type=code&client_id=sandbox-client&redirect_uri=https%3A%2F%2Fapp.example%2Fcb&state=xyz&scope=write"
    consent = api.get(target)
    assert consent.status == 302
    back = urlsplit(consent.headers["Location"])
    params = parse_qs(back.query)
    assert (back.netloc, params["state"]) == ("app.example", ["xyz"])
    code = params["code"][0]
    exchange = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "https://app.example/cb",
        "client_id": "sandbox-client",
        "client_secret": "sandbox-secret",
    }
    reply = token(api, **exchange)
    assert reply.status == 200 and reply.body["scope"] == "write"
    assert Client(app, key=reply.body["access_token"]).get("/customers").status == 200
    assert token(api, **exchange).body["error"] == "invalid_grant"  # a code works once


def test_the_consent_step_checks_what_it_is_given(api):
    assert api.get("/oauth/authorize?client_id=sandbox-client").status == 400
    assert (
        api.get("/oauth/authorize?client_id=other&redirect_uri=https%3A%2F%2Fapp.example").body["error"]
        == "invalid_client"
    )
