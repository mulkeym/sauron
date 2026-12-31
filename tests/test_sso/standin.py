"""A made-up sign-in service, for tests. It keeps to OpenID Connect unless it is told to misbehave."""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from functools import lru_cache
from urllib.parse import parse_qs, unquote_plus, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import ec, rsa

ADDRESS = "https://login.example.org/realms/company"


@lru_cache
def key(name: str):
    return ec.generate_private_key(ec.SECP256R1()) if name.startswith("ec") else rsa.generate_private_key(65537, 2048)


def public(name: str, **more) -> dict:
    kind = jwt.algorithms.ECAlgorithm if name.startswith("ec") else jwt.algorithms.RSAAlgorithm
    return {**json.loads(kind.to_jwk(key(name).public_key())), "kid": name, "use": "sig", **more}


class Service:
    def __init__(self, address: str = ADDRESS):
        self.address, self.client_id, self.secret = address, "sauron", "made-up-secret"
        self.person = {"sub": "p-1", "email": "dana@example.org", "name": "Dana Reyes", "groups": ["/network"]}
        self.id_token = {}        # what differs in the ID token; None leaves a field out
        self.userinfo = {}        # the same for the user information
        self.document = {}        # and for the public description
        self.key, self.alg, self.keys = "k1", "RS256", [public("k1")]
        self.methods = None       # how a client may prove who it is; None leaves it out, which means "basic"
        self.down = False
        self.answers = {}         # path: an httpx.Response instead of the usual one
        self.introspection = {}   # token: what the service says about it
        self.asked: list[str] = []
        self.codes: dict[str, dict] = {}

    # What a browser does

    def sign_in(self, url: str) -> dict:
        """Go where Sauron sends people, sign in there, and come back with this."""
        parts = urlsplit(url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == self.address + "/authorize"
        asked = {name: values[0] for name, values in parse_qs(parts.query).items()}
        assert asked["response_type"] == "code" and asked["client_id"] == self.client_id and "openid" in asked["scope"].split()
        assert asked["code_challenge_method"] == "S256" and len(asked["state"]) > 30 and len(asked["nonce"]) > 30
        code = secrets.token_urlsafe(16)
        self.codes[code] = asked
        return {"code": code, "state": asked["state"], "iss": self.address}

    # What it signs

    def token(self, claims: dict, *, key_name: str | None = None, alg: str | None = None, headers: dict | None = None) -> str:
        name = key_name or self.key
        return jwt.encode({k: v for k, v in claims.items() if v is not None}, key(name), algorithm=alg or self.alg,
                          headers={"kid": name, **(headers or {})})

    def access_token(self, **changes) -> str:
        now = int(time.time())
        return self.token({"iss": self.address, "aud": "account", "azp": "open-webui", "typ": "Bearer", "iat": now, "exp": now + 300,
                           **self.person, **changes})

    def rotate(self, name: str = "k2"):
        self.key, self.keys = name, [public(name)]

    # What it answers

    def describe(self) -> dict:
        at = self.address
        said = {"issuer": at, "authorization_endpoint": at + "/authorize", "token_endpoint": at + "/token", "jwks_uri": at + "/keys",
                "userinfo_endpoint": at + "/userinfo", "introspection_endpoint": at + "/introspect", "end_session_endpoint": at + "/logout",
                "token_endpoint_auth_methods_supported": self.methods, **self.document}
        return {k: v for k, v in said.items() if v is not None}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = str(request.url).split("?")[0].removeprefix(self.address)
        self.asked.append(path)
        if self.down:
            raise httpx.ConnectError("made-up failure", request=request)
        if path in self.answers:
            return self.answers[path]
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json=self.describe())
        if path == "/keys":
            return httpx.Response(200, json={"keys": self.keys})
        if path == "/token":
            return self._token(request)
        if path == "/userinfo":
            assert request.headers["authorization"].startswith("Bearer ")
            return httpx.Response(200, json={k: v for k, v in {**self.person, **self.userinfo}.items() if v is not None})
        if path == "/introspect":
            self._client(request)
            said = self.introspection.get(parse_qs(request.content.decode())["token"][0])
            return httpx.Response(200, json=said or {"active": False})
        return httpx.Response(404)

    def _client(self, request) -> str:
        """Who calls, in the way that this service accepts."""
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        allowed = self.methods or ["client_secret_basic"]
        if "authorization" in request.headers:
            assert "client_secret_basic" in allowed
            name, _, secret = base64.b64decode(request.headers["authorization"].removeprefix("Basic ")).decode().partition(":")
            assert "client_secret" not in form
            who = unquote_plus(name), unquote_plus(secret)
        elif "client_secret" in form:
            assert "client_secret_post" in allowed
            who = form["client_id"], form["client_secret"]
        else:
            who = form["client_id"], ""
        return "" if who == (self.client_id, self.secret) else "invalid_client"

    def _token(self, request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if wrong := self._client(request):
            return httpx.Response(401, json={"error": wrong})
        asked = self.codes.pop(form.get("code"), None)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).decode().rstrip("=")
        if (form["grant_type"] != "authorization_code" or asked is None or challenge != asked["code_challenge"]
                or form["redirect_uri"] != asked["redirect_uri"]):
            return httpx.Response(400, json={"error": "invalid_grant"})
        now = int(time.time())
        claims = {"iss": self.address, "aud": self.client_id, "iat": now, "exp": now + 300, "nonce": asked["nonce"], **self.person, **self.id_token}
        return httpx.Response(200, json={"token_type": "Bearer", "access_token": "made-up-access-token", "id_token": self.token(claims)})


def connected(monkeypatch, *services: Service):
    """Sauron's calls to these addresses reach the made-up services, and nothing else is reachable."""
    from src.sso import oidc

    def handle(request):
        for service in services:
            if str(request.url).startswith(service.address):
                return service.handle(request)
        raise httpx.ConnectError(f"nothing answers at {request.url.host}", request=request)
    monkeypatch.setattr(oidc, "client", lambda connection: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    oidc.forget()
    return services[0]
