from __future__ import annotations

import json
import random
from urllib.parse import urlencode

import pytest
from ledger import document

from spec_sandbox import App, Request, Spec

KEY = "test-key"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


class Client:
    """Calls the app the way an HTTP client would, without a socket."""

    def __init__(self, app: App, key: str | None = KEY):
        self.app, self.key = app, key

    def call(self, method, target, json_body=None, form=None, headers=None):
        sent = {"Authorization": f"Bearer {self.key}"} if self.key else {}
        raw = b""
        if json_body is not None:
            raw, sent["Content-Type"] = json.dumps(json_body).encode(), "application/json"
        if form is not None:
            raw, sent["Content-Type"] = urlencode(form).encode(), "application/x-www-form-urlencoded"
        sent.update(headers or {})
        return self.app.handle(Request(method, target, sent, raw))

    def get(self, target, **more):
        return self.call("GET", target, **more)

    def post(self, target, json_body=None, **more):
        return self.call("POST", target, json_body, **more)

    def put(self, target, json_body=None, **more):
        return self.call("PUT", target, json_body, **more)

    def patch(self, target, json_body=None, **more):
        return self.call("PATCH", target, json_body, **more)

    def delete(self, target, **more):
        return self.call("DELETE", target, **more)

    def customer(self, **fields) -> dict:
        reply = self.post("/customers", {"name": "Ada", **fields})
        assert reply.status == 201, reply.body
        return reply.body


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def spec():
    return Spec(document())


@pytest.fixture
def app(spec, clock):
    return App(spec, key=KEY, clock=clock, rng=random.Random(5))


@pytest.fixture
def api(app):
    return Client(app)
