"""Credentials: the key the sandbox starts with, and OAuth 2.0 tokens it issues and lets expire."""

from __future__ import annotations

import base64
import contextlib
import random
import time
from urllib.parse import urlencode, urlsplit

from .spec import Operation, Spec

TOKEN_PATH = "/_sandbox/oauth/token"
AUTHORIZE_PATH = "/_sandbox/oauth/authorize"


class Auth:
    def __init__(
        self,
        spec: Spec,
        key: str = "sandbox-key",
        client: tuple[str, str] = ("sandbox-client", "sandbox-secret"),
        ttl: int = 3600,
        clock=time.time,
        rng: random.Random | None = None,
        always: bool = False,
    ):
        self.key = key
        self.client = client
        self.ttl = ttl
        self.clock = clock
        self.rng = rng or random.Random()
        self.always = always
        self.tokens: dict[str, dict] = {}
        self.refreshes: dict[str, str] = {}
        self.codes: dict[str, dict] = {}
        self.token_paths = {TOKEN_PATH}
        self.authorize_paths = {AUTHORIZE_PATH}
        self.api_keys: list[tuple[str, str]] = []
        self.kinds: list[str] = []
        for scheme in spec.security_schemes().values():
            kind = scheme.get("type")
            if kind == "apiKey" and scheme.get("name"):
                self.api_keys.append((str(scheme.get("in")), str(scheme["name"]).lower()))
                self.kinds.append(f"key in {scheme.get('in')} {scheme['name']}")
            elif kind == "http":
                self.kinds.append(f"http {scheme.get('scheme')}")
            elif kind == "oauth2":
                self.kinds.append("oauth2")
                for flow in (scheme.get("flows") or {}).values():
                    for name, paths in (("tokenUrl", self.token_paths), ("authorizationUrl", self.authorize_paths)):
                        path = urlsplit(str(flow.get(name) or "")).path
                        if path and path != "/":
                            paths.add(path)

    # -- checking a request ----------------------------------------------------------------------

    def presented(self, headers: dict[str, str], query: dict) -> list[str]:
        found: list[str] = []
        header = headers.get("authorization", "")
        scheme, _, rest = header.partition(" ")
        if scheme.lower() == "basic":
            try:
                user, _, password = base64.b64decode(rest.strip()).decode().partition(":")
                found += [v for v in (user, password) if v]
            except (ValueError, UnicodeDecodeError):
                pass
        elif rest.strip():
            found.append(rest.strip())
        elif header.strip():
            found.append(header.strip())
        for where, name in self.api_keys:
            value = headers.get(name) if where == "header" else None
            if where == "query":
                value = next((v for k, v in query.items() if k.lower() == name and isinstance(v, str)), None)
            if value:
                found.append(value.split(" ")[-1])
        return found

    def refuse(self, op: Operation, headers: dict[str, str], query: dict) -> str | None:
        """Why this request may not go ahead, or None when it may."""
        if not self.always and not op.security():
            return None
        presented = self.presented(headers, query)
        if not presented:
            return "No credentials were sent."
        expired = False
        for value in presented:
            if value == self.key:
                return None
            token = self.tokens.get(value)
            if token and token["expires"] > self.clock():
                return None
            expired = expired or token is not None
        if expired:
            return "The access token has expired."
        return "These credentials were not issued by this sandbox."

    def identity(self, headers: dict[str, str], query: dict) -> str:
        presented = self.presented(headers, query)
        return presented[0] if presented else "anonymous"

    # -- issuing tokens --------------------------------------------------------------------------

    def _secret(self, prefix: str) -> str:
        return prefix + "".join(self.rng.choice("0123456789abcdef") for _ in range(32))

    def _issue(self, scope: str, refresh: str | None = None) -> dict:
        access = self._secret("sbx_at_")
        refresh = refresh or self._secret("sbx_rt_")
        self.tokens[access] = {"expires": self.clock() + self.ttl, "refresh": refresh, "scope": scope}
        self.refreshes[refresh] = scope
        return {
            "access_token": access,
            "token_type": "bearer",
            "expires_in": self.ttl,
            "refresh_token": refresh,
            "scope": scope,
        }

    def authorize(self, query: dict) -> tuple[int, dict, dict]:
        """The consent step. Nobody is asked: the sandbox user always agrees."""
        target = query.get("redirect_uri")
        if not isinstance(target, str) or not target:
            return 400, {"error": "invalid_request", "error_description": "redirect_uri is required"}, {}
        if query.get("client_id") != self.client[0]:
            return 400, {"error": "invalid_client", "error_description": "unknown client_id"}, {}
        code = self._secret("sbx_code_")
        self.codes[code] = {"redirect_uri": target, "scope": str(query.get("scope") or "")}
        back = {"code": code}
        if query.get("state"):
            back["state"] = query["state"]
        joiner = "&" if "?" in target else "?"
        return 302, {}, {"Location": target + joiner + urlencode(back)}

    def token(self, form: dict, headers: dict[str, str]) -> tuple[int, dict]:
        client_id, secret = form.get("client_id"), form.get("client_secret")
        scheme, _, rest = headers.get("authorization", "").partition(" ")
        if scheme.lower() == "basic":
            with contextlib.suppress(ValueError, UnicodeDecodeError):
                client_id, _, secret = base64.b64decode(rest.strip()).decode().partition(":")
        if (client_id, secret) != self.client:
            return 401, {"error": "invalid_client", "error_description": "client_id or client_secret is wrong"}
        grant = form.get("grant_type")
        if grant == "client_credentials":
            return 200, self._issue(str(form.get("scope") or ""))
        if grant == "authorization_code":
            code = self.codes.pop(str(form.get("code") or ""), None)
            if code is None:
                return 400, {"error": "invalid_grant", "error_description": "the code is unknown or was used"}
            if form.get("redirect_uri") not in (None, code["redirect_uri"]):
                return 400, {"error": "invalid_grant", "error_description": "redirect_uri does not match"}
            return 200, self._issue(code["scope"])
        if grant == "refresh_token":
            refresh = str(form.get("refresh_token") or "")
            if refresh not in self.refreshes:
                return 400, {"error": "invalid_grant", "error_description": "the refresh token is unknown"}
            return 200, self._issue(self.refreshes[refresh], refresh)
        return 400, {"error": "unsupported_grant_type", "error_description": f"grant_type {grant!r}"}

    def expire_all(self) -> int:
        """Make every access token issued so far expired. Refresh tokens keep working."""
        now = self.clock()
        live = [t for t in self.tokens.values() if t["expires"] > now]
        for token in live:
            token["expires"] = now
        return len(live)
