import json
import threading
import urllib.error
import urllib.request

import pytest
from conftest import KEY

from spec_sandbox.server import make


@pytest.fixture
def base(app):
    server = make(app, "127.0.0.1", 0, quiet=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def call(base, method, path, body=None, key=KEY):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {key}"}
    if data:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            raw = reply.read()
            return reply.status, json.loads(raw) if raw else None, dict(reply.headers)
    except urllib.error.HTTPError as error:
        raw = error.read()
        return error.code, json.loads(raw) if raw else None, dict(error.headers)


def test_a_record_survives_between_two_http_requests(base):
    status, made, headers = call(base, "POST", "/v2/customers", {"name": "Ada"})
    assert status == 201 and headers["Content-Type"] == "application/json" and headers["Sandbox-Mode"] == "stateful"
    status, read, _ = call(base, "GET", f"/v2/customers/{made['id']}")
    assert (status, read) == (200, made)


def test_no_content_is_sent_without_a_body(base):
    _, made, _ = call(base, "POST", "/customers", {"name": "Ada"})
    status, body, headers = call(base, "DELETE", f"/customers/{made['id']}")
    assert (status, body, headers["Content-Length"]) == (204, None, "0")
    assert "Content-Type" not in headers


def test_errors_and_controls_travel_over_http(base):
    status, body, headers = call(base, "GET", "/customers", key="guess")
    assert status == 401 and body["error"]["code"] == "unauthorized" and headers["WWW-Authenticate"] == "Bearer"
    status, about, _ = call(base, "GET", "/_sandbox")
    assert status == 200 and about["spec"]["title"] == "Ledgerly"


def test_many_clients_at_once_each_get_their_own_record(base):
    made: list[str] = []

    def create(n):
        made.append(call(base, "POST", "/customers", {"name": f"c{n}"})[1]["id"])

    threads = [threading.Thread(target=create, args=(n,)) for n in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(set(made)) == 20
    assert len(call(base, "GET", "/customers?limit=100")[1]["data"]) == 20


def test_a_body_sent_in_chunks_is_read(base):
    import http.client

    host, port = base.removeprefix("http://").split(":")
    connection = http.client.HTTPConnection(host, int(port), timeout=10)
    headers = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json", "Transfer-Encoding": "chunked"}
    connection.request("POST", "/customers", body=iter([b'{"name":', b' "Ada"}']), headers=headers, encode_chunked=True)
    reply = connection.getresponse()
    assert (reply.status, json.loads(reply.read())["name"]) == (201, "Ada")
    connection.close()


def test_a_request_whose_length_cannot_be_read_gets_a_400(base):
    import socket

    host, port = base.removeprefix("http://").split(":")
    with socket.create_connection((host, int(port)), timeout=10) as raw:
        raw.sendall(b"POST /customers HTTP/1.1\r\nHost: sandbox\r\nContent-Length: lots\r\n\r\n")
        answer = ""
        while chunk := raw.recv(4096):  # the sandbox closes the connection after this reply
            answer += chunk.decode()
    assert answer.startswith("HTTP/1.1 400 ") and "The request's length could not be read." in answer


def test_a_failure_inside_the_sandbox_is_reported_as_one(base, app, monkeypatch, capsys):
    def broken(request):
        raise RuntimeError("boom")

    monkeypatch.setattr(app, "handle", broken)
    status, body, headers = call(base, "GET", "/customers")
    assert (status, headers["Sandbox-Mode"]) == (500, "failed")
    assert body == {"error": "The sandbox failed on this request: RuntimeError: boom"}
    assert "RuntimeError: boom" in capsys.readouterr().err
