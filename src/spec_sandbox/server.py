"""Serve the sandbox over HTTP with the standard library."""

from __future__ import annotations

import json
import sys
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .app import App, Request, Response

LARGEST_BODY = 16 * 1024 * 1024


class BadRequest(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def handler_for(app: App, quiet: bool = False):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "spec-sandbox"

        def _chunked(self) -> bytes:
            body = b""
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline().strip():  # trailers, then the blank line
                        pass
                    return body
                if len(body) + size > LARGEST_BODY:
                    raise BadRequest(413, "The request body is larger than the sandbox reads.")
                body += self.rfile.read(size)
                self.rfile.readline()

        def _body(self) -> bytes:
            try:
                if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                    return self._chunked()
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise BadRequest(400, "The request's length could not be read.") from None
            if length < 0:
                raise BadRequest(400, "The request's length could not be read.")
            if length > LARGEST_BODY:
                raise BadRequest(413, "The request body is larger than the sandbox reads.")
            return self.rfile.read(length) if length else b""

        def _serve(self):
            try:
                reply = app.handle(Request(self.command, self.path, dict(self.headers.items()), self._body()))
            except BadRequest as bad:
                self.close_connection = True  # what is left of the body was not read
                reply = Response(bad.status, {"error": bad.message})
            except Exception as error:  # say so, where a dropped connection would look like the network
                traceback.print_exc(file=sys.stderr)
                reply = Response(500, {"error": f"The sandbox failed on this request: {type(error).__name__}: {error}"})
                reply.headers["Sandbox-Mode"] = "failed"
            if reply.delay:
                time.sleep(reply.delay)
            payload = b"" if reply.body is None else json.dumps(reply.body).encode("utf-8")
            self.send_response(reply.status)
            for name, value in reply.headers.items():
                self.send_header(name, value)
            if reply.body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)
            if not quiet:
                mode = reply.headers.get("Sandbox-Mode", "control")
                print(f"{self.command} {self.path} {reply.status} {mode}", file=sys.stderr, flush=True)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _serve

        def log_message(self, *args):
            pass

    return Handler


def make(app: App, host: str = "127.0.0.1", port: int = 4010, quiet: bool = False) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), handler_for(app, quiet))
    server.daemon_threads = True
    return server
