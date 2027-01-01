"""OpenID Connect, as every sign-in service speaks it: what Sauron asks, and what it believes.

This module knows neither the database nor any page. Only signatures made with a private key of the
service count, whatever a token says about itself, and errors of certificates are never ignored.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import ssl
import time
from dataclasses import dataclass, field
from urllib.parse import quote_plus, urlencode, urlsplit

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from src.branding import brand

ALGORITHMS = {"RS256": "RSA", "RS384": "RSA", "RS512": "RSA", "PS256": "RSA", "PS384": "RSA", "PS512": "RSA",
              "ES256": "EC", "ES384": "EC", "ES512": "EC", "EdDSA": "OKP"}
DOCUMENT = "/.well-known/openid-configuration"
SECONDS = 10        # for one call to the service
LARGEST = 1_000_000  # bytes of one answer
LEEWAY = 60         # seconds by which two clocks may differ
KEEP = 3600         # seconds that a description and its keys are used before they are read again
KEYS_EVERY = 60     # an unknown key makes Sauron look again, at most this often
NAMES = ("email", "preferred_username", "name", "upn", "unique_name", "username")


class Problem(Exception):
    """Why a sign-in or a service can't be used, in words for people, and what helps."""

    def __init__(self, text: str, fix: str = ""):
        super().__init__(text)
        self.fix = fix


class SomebodyElse(Problem):
    pass


class UnknownKey(Problem):
    pass


class Untrusted(Problem):
    """Sauron doesn't trust the certificate of the service."""


class OtherProgram(Problem):
    """The token is fine, but was made for a program that isn't accepted."""

    service_id: int | None = None  # where it can be accepted

    def __init__(self, programs: list[str]):
        super().__init__(f"This sign-in was made for {' and '.join(programs) or 'an unnamed program'}, which {brand} doesn't accept.",
                         f"An administrator can accept it in {brand}, under Settings → Single sign-on.")
        self.programs = programs


@dataclass(frozen=True)
class Connection:
    address: str
    client_id: str = ""
    secret: str = field(default="", repr=False)
    certificate: str = ""  # PEM, if the organization issues its own
    scopes: str = "openid profile email"
    field: str = ""  # that holds the groups
    programs: tuple[str, ...] = ()  # whose tokens are accepted


@dataclass(frozen=True)
class Description:
    issuer: str
    authorize: str
    token: str
    keys: str
    userinfo: str
    introspect: str
    logout: str
    methods: tuple[str, ...]
    introspect_methods: tuple[str, ...]

    @property
    def unencrypted(self) -> bool:
        return self.issuer.startswith("http:")


@dataclass(frozen=True)
class Begun:
    url: str
    state: str
    nonce: str
    verifier: str


@dataclass
class Arrived:
    subject: str
    name: str
    fields: dict
    expires_at: int
    notes: list[str]


_descriptions: dict[tuple, tuple[float, Description]] = {}
_keys: dict[tuple, tuple[float, list[dict]]] = {}


def forget() -> None:
    """Read everything again, for example because a service was changed."""
    _descriptions.clear()
    _keys.clear()


# Calls

def client(connection: Connection) -> httpx.AsyncClient:
    bundle = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
    context = ssl.create_default_context(cafile=bundle or None)
    if connection.certificate:
        context.load_verify_locations(cadata=connection.certificate)
        # Since 3.13, Python also refuses certificates whose form is older than today's rules, as those of many
        # organizations' own authorities are. Who signed them, their dates and the name of the host are still checked.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    # Given explicitly, so that "ignore certificate errors" for model servers doesn't count here.
    return httpx.AsyncClient(verify=context, timeout=SECONDS, follow_redirects=False)


async def _call(connection: Connection, method: str, url: str, **more) -> httpx.Response:
    host = urlsplit(url).hostname
    try:
        async with asyncio.timeout(2 * SECONDS), client(connection) as http, http.stream(method, url, **more) as answer:
            body = b""
            async for piece in answer.aiter_bytes():
                body += piece
                if len(body) > LARGEST:
                    raise Problem(f"The answer of {host} is too long.", "Check that the address belongs to a sign-in service.")
            return httpx.Response(answer.status_code, content=body, headers={
                name: answer.headers[name] for name in ("content-type", "location") if name in answer.headers})
    except (TimeoutError, httpx.TimeoutException):
        raise Problem(f"{host} didn't answer within {SECONDS} seconds.", f"Check that {brand}'s server may connect to it.") from None
    except ssl.SSLError as exc:
        raise _untrusted(host, str(exc)) from None
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        if "CERTIFICATE_VERIFY_FAILED" in str(exc):
            raise _untrusted(host, str(exc)) from None
        raise Problem(f"{host} can't be reached.", f"Check the address, and that {brand}'s server may connect to it.") from None


def _untrusted(host, said: str) -> Problem:
    reason = said.partition("certificate verify failed: ")[2].partition(" (_ssl")[0] or "not trusted"
    return Untrusted(f"{brand} doesn't trust the certificate of {host}: {reason}.",
                     "If your organization issues its own certificates, add the one of its authority. If it has expired, it has to be renewed there.")


def _object(answer: httpx.Response) -> dict | None:
    try:
        found = json.loads(answer.content)
    except ValueError:
        return None
    return found if isinstance(found, dict) else None


# What a service says about itself

def address_of(typed: str) -> str:
    """The address as it was meant. Its description's own address will do as well."""
    text = typed.strip()
    text = text[:-len(DOCUMENT)] if text.endswith(DOCUMENT) else text
    fix = "It begins with https:// and has no user name and no question mark, for example https://login.example.org."
    try:
        parts = urlsplit(text)
        wrong = (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or parts.query or parts.fragment
                 or any(c.isspace() or c in "\\<>\"'" for c in text))
        parts.port
    except ValueError:
        wrong = True
    if wrong:
        raise Problem("This can't be used as an address." if text else "The address of the service is missing.", fix)
    return text


SCOPE = set(range(0x21, 0x7F)) - {ord('"'), ord("\\")}


def scopes_of(typed: str) -> str:
    scopes = typed.split()
    if "openid" not in scopes or any(ord(letter) not in SCOPE for scope in scopes for letter in scope):
        raise Problem("One of the scopes has to be openid. Put a space between them.")
    return " ".join(scopes)


def certificate_of(content: bytes) -> str:
    """The certificates in a file, without anything else that it may hold."""
    if b"PRIVATE KEY" in content:
        raise Problem(f"This file holds a private key, which nobody else should have. {brand} didn't keep it.", "Choose the file with only the certificate.")
    try:
        if len(content) > 1_000_000:
            raise ValueError
        found = x509.load_pem_x509_certificates(content) if b"-----BEGIN" in content else [x509.load_der_x509_certificate(content)]
        return "".join(c.public_bytes(Encoding.PEM).decode() for c in found)
    except ValueError:
        raise Problem("There is no certificate in this file.", "It often ends in .pem, .crt or .cer.") from None


def _place(document: dict, name: str, encrypted: bool, needed: bool) -> str:
    said = document.get(name)
    if said is None and not needed:
        return ""
    parts = urlsplit(said) if isinstance(said, str) else None
    if parts is None or parts.scheme not in ("http", "https") or not parts.hostname:
        raise Problem(f"The description of the service has no usable {name}.", "Check that the address belongs to an OpenID Connect service.")
    if encrypted and parts.scheme != "https":
        raise Problem(f"The service names an address that isn't encrypted ({name}: {said[:200]}).", "Its administrator has to correct that.")
    return said


async def describe(connection: Connection, newest: int | None = None) -> Description:
    """What the service says about itself. If it may be only ``newest`` seconds old, a service that is down is a problem."""
    address = address_of(connection.address)
    known, now = (address.rstrip("/"), connection.certificate), time.monotonic()
    read_at, there = _descriptions.get(known, (0, None))
    if there and now - read_at < (KEEP if newest is None else newest):
        return there
    try:
        found = await _describe(connection, address.rstrip("/"))
    except Problem:
        if there is None or newest is not None:
            raise
        found = there  # People who are signed in elsewhere shouldn't suffer from a short failure.
        now -= max(0, KEEP - KEYS_EVERY)
    _descriptions[known] = now, found
    return found


async def _describe(connection: Connection, address: str) -> Description:
    answer = await _call(connection, "GET", address + DOCUMENT)
    check = "Check the address with the administrator of the service. It is often called “issuer”."
    if answer.is_redirect:
        raise Problem(f"The service sends {brand} on to {answer.headers.get('location', 'nowhere')[:200]}.", check)
    if answer.status_code != 200:
        raise Problem(f"There is no OpenID Connect service at this address. It answered with {answer.status_code}.", check)
    document = _object(answer)
    if document is None:
        raise Problem("What answers at this address isn't an OpenID Connect service.", check)
    issuer = document.get("issuer")
    if not isinstance(issuer, str) or "{" in issuer:
        raise Problem("This address stands for many organizations at once.", "Use the address with your own directory ID in it.")
    if issuer.rstrip("/") != address:
        raise Problem(f"The service calls itself {issuer[:200]}.", "Enter that address, if it is the right service.")
    encrypted = issuer.startswith("https:")

    def place(name, needed=False):
        return _place(document, name, encrypted, needed)

    def methods(name) -> tuple[str, ...]:
        said = document.get(name)
        return tuple(x for x in said if isinstance(x, str)) if isinstance(said, list) else ()
    basic = methods("token_endpoint_auth_methods_supported") or ("client_secret_basic",)
    return Description(issuer, place("authorization_endpoint", True), place("token_endpoint", True), place("jwks_uri", True),
                       place("userinfo_endpoint"), place("introspection_endpoint"), place("end_session_endpoint"),
                       basic, methods("introspection_endpoint_auth_methods_supported") or basic)


async def keys(connection: Connection, description: Description, again: bool = False) -> list[dict]:
    known, now = (description.keys, connection.certificate), time.monotonic()
    read_at, there = _keys.get(known, (0, None))
    if there is not None and now - read_at < (KEYS_EVERY if again else KEEP):
        return there
    try:
        answer = await _call(connection, "GET", description.keys)
        found = (_object(answer) or {}).get("keys") if answer.status_code == 200 else None
        if not isinstance(found, list):
            raise Problem("The service's keys for checking sign-ins can't be read.", "Try again later, or ask its administrator.")
    except Problem:
        if there is None:
            raise
        found = there
    _keys[known] = now, [k for k in found if isinstance(k, dict)]
    return _keys[known][1]


# Checking what is signed

async def _key(connection: Connection, description: Description, header: dict):
    """The key of the service that signed this, or that says so."""
    alg, kid = header.get("alg"), header.get("kid")
    if alg not in ALGORITHMS:
        raise Problem(f"The sign-in is signed with {str(alg)[:20]}, which isn't safe here.", "The service has to use a modern method such as RS256.")

    def fitting(found):
        good = [k for k in found if k.get("kty") == ALGORITHMS[alg] and k.get("use", "sig") == "sig"]
        named = [k for k in good if kid is not None and k.get("kid") == kid]
        nameless = [k for k in good if kid is None or "kid" not in k]
        return named[0] if named else nameless[0] if len(nameless) == 1 else None
    chosen = fitting(await keys(connection, description)) or fitting(await keys(connection, description, again=True))
    if chosen is None:
        raise UnknownKey("The service doesn't publish the key that this was signed with.", "Try again in a minute.")
    if chosen.get("alg", alg) != alg:
        raise Problem("The signature of the sign-in doesn't fit the service's key.")
    try:
        return jwt.PyJWK(chosen, algorithm=alg)
    except (jwt.PyJWTError, ValueError, TypeError, KeyError):
        raise Problem("The service's key for checking sign-ins can't be used.", "Ask its administrator.") from None


async def _signed(connection: Connection, description: Description, token: str) -> dict:
    """What a token of this service says, if it is really from there and still valid."""
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise Problem("The sign-in can't be read.") from None
    key = await _key(connection, description, header)
    try:
        return jwt.decode(token, key, algorithms=list(ALGORITHMS), issuer=description.issuer, leeway=LEEWAY,
                          options={"require": ["exp", "iss"], "verify_aud": False, "verify_sub": False})
    except jwt.ExpiredSignatureError:
        raise Problem("The sign-in has expired.", "Sign in again. If this happens each time, the clock of one of the servers is wrong.") from None
    except jwt.ImmatureSignatureError:
        raise Problem("The sign-in isn't valid yet.", "The clock of one of the servers is wrong.") from None
    except jwt.InvalidIssuerError:
        raise Problem("The sign-in comes from another service.") from None
    except jwt.MissingRequiredClaimError as exc:
        raise Problem(f"The sign-in isn't complete: it has no {exc.claim}.", "Ask the administrator of the service.") from None
    except jwt.InvalidSignatureError:
        raise Problem("The signature of the sign-in is wrong.") from None
    except jwt.PyJWTError:
        raise Problem("The sign-in can't be read.") from None


def _texts(value) -> list[str]:
    return [x for x in (value if isinstance(value, list) else [value]) if isinstance(x, str) and x]


def _arrived(fields: dict, notes=(), ends: int | None = None) -> Arrived:
    subject = fields.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise Problem("The service doesn't say who signed in.", "It has to send the field sub.")
    name = next((x.strip() for x in (fields.get(n) for n in NAMES) if isinstance(x, str) and x.strip()), subject)
    return Arrived(subject, name[:200], fields, int(fields["exp"]) if ends is None else ends, list(notes))


# A sign-in in the browser

def begin(description: Description, connection: Connection, return_to: str, again: bool = False) -> Begun:
    """Where to send the browser. ``again`` asks for another person than the one who is signed in there."""
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    asked = {"response_type": "code", "client_id": connection.client_id, "redirect_uri": return_to, "scope": connection.scopes,
             "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256"} | ({"prompt": "login"} if again else {})
    return Begun(description.authorize + ("&" if "?" in description.authorize else "?") + urlencode(asked), state, nonce, verifier)


def _as_client(connection: Connection, methods: tuple[str, ...], form: dict) -> dict:
    """How Sauron says who it is. Adds to the form, and returns the headers."""
    if not connection.secret:
        form["client_id"] = connection.client_id
        return {}
    if "client_secret_basic" in methods:
        both = f"{quote_plus(connection.client_id)}:{quote_plus(connection.secret)}"
        return {"Authorization": "Basic " + base64.b64encode(both.encode()).decode()}
    if "client_secret_post" in methods:
        form |= {"client_id": connection.client_id, "client_secret": connection.secret}
        return {}
    raise Problem("The service accepts no client secret.", f"Its administrator has to allow a client ID and secret for {brand}.")


async def finish(connection: Connection, code: str, return_to: str, nonce: str, verifier: str) -> Arrived:
    """Turn what the browser brought back into a person."""
    description = await describe(connection)
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": return_to, "code_verifier": verifier}
    headers = _as_client(connection, description.methods, form)
    answer = await _call(connection, "POST", description.token, data=form, headers=headers)
    said = _object(answer) or {}
    if answer.status_code != 200:
        if said.get("error") in ("invalid_client", "unauthorized_client"):
            raise Problem(f"The service doesn't accept {brand}'s client ID or secret.", "Check both with the administrator of the service.")
        reason = said.get("error_description") or said.get("error")
        raise Problem(f"The service refused the sign-in: {reason[:300]}" if isinstance(reason, str) else
                      f"The service answered with an error ({answer.status_code}).", "Sign in again.")
    if not isinstance(said.get("id_token"), str):
        raise Problem(f"The service sent no sign-in that {brand} can check (ID token).", f"Its administrator has to allow the scope openid for {brand}.")
    claims = await _signed(connection, description, said["id_token"])
    audience, party = _texts(claims.get("aud")), claims.get("azp")
    if connection.client_id not in audience or (party or len(audience) > 1) and party != connection.client_id:
        raise Problem("The sign-in was made for another program.")
    if not isinstance(claims.get("nonce"), str) or not hmac.compare_digest(claims["nonce"].encode(), nonce.encode()):
        raise Problem("This sign-in doesn't belong to the one that was begun here.", "Sign in again.")
    person, notes, more = _arrived(claims), [], {}
    if description.userinfo:
        try:
            if not isinstance(said.get("access_token"), str):
                raise Problem("no access token came with the sign-in")
            more = await userinfo(connection, said["access_token"], person.subject)
        except SomebodyElse:
            raise
        except Problem as problem:
            notes = [f"The user information couldn't be used: {problem}"]
    return _arrived({**more, **claims}, notes)


async def userinfo(connection: Connection, token: str, subject: str) -> dict:
    """What the service tells about the person of an access token."""
    description = await describe(connection)
    if not description.userinfo:
        raise Problem("The service offers no user information.")
    answer = await _call(connection, "GET", description.userinfo, headers={"Authorization": f"Bearer {token}"})
    found = _object(answer) if answer.status_code == 200 else None
    if found is None:
        raise Problem(f"The service answered with {answer.status_code}." if answer.status_code != 200 else
                      f"It came in a form that {brand} can't read.")
    if found.get("sub") != subject:
        raise SomebodyElse("The user information belongs to somebody else.")
    return found


# A person's token that another program hands on

def programs_of(fields: dict) -> list[str]:
    """The program that asked for a token. Only without that the ones it is meant for, because some services
    write the same there for all programs: whoever accepts one of them would accept them all."""
    asked = dict.fromkeys(text for name in ("azp", "client_id", "appid") for text in _texts(fields.get(name)))
    return list(asked or dict.fromkeys(_texts(fields.get("aud"))))


def issuer_of(token: str) -> str | None:
    """Who a token says that it is from, or nothing if it can't be read. Nothing is checked here."""
    try:
        said = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except (jwt.PyJWTError, UnicodeError, ValueError):
        return None
    return said if isinstance(said, str) else ""


async def read_token(connection: Connection, token: str) -> Arrived:
    description = await describe(connection)
    try:
        jwt.get_unverified_header(token)
        claims = await _signed(connection, description, token)
    except (jwt.PyJWTError, UnicodeError, binascii.Error):
        claims = await _ask_about(connection, description, token)
    except UnknownKey:
        if (issuer_of(token) or description.issuer) != description.issuer:
            raise Problem("The sign-in comes from another service.") from None  # which this one shouldn't get to see
        if not description.introspect:
            raise
        claims = await _ask_about(connection, description, token)
    kind = claims.get("typ")
    if kind in ("ID", "Refresh", "Logout") or "nonce" in claims and kind != "Bearer" and not {"scope", "scp"} & set(claims):
        raise Problem("This is an ID token, not an access token.", "The program has to hand on the access token.")
    own = {connection.client_id, f"api://{connection.client_id}"} if connection.client_id else set()
    programs = programs_of(claims)
    if not own & set(_texts(claims.get("aud"))) and not set(connection.programs) & set(programs):
        raise OtherProgram(programs)
    return _arrived(claims, ends=int(claims.get("exp") or time.time() + 300))


async def _ask_about(connection: Connection, description: Description, token: str) -> dict:
    if not description.introspect:
        raise Problem("This sign-in can't be read, and the service can't be asked about it.",
                      "Its administrator can have it send readable access tokens (JWT).")
    form = {"token": token, "token_type_hint": "access_token"}
    headers = _as_client(connection, description.introspect_methods, form)
    answer = await _call(connection, "POST", description.introspect, data=form, headers=headers)
    said = _object(answer)
    if answer.status_code != 200 or said is None:
        raise Problem(f"The service didn't say whether the sign-in is valid ({answer.status_code}).", f"Its administrator has to allow {brand} to ask.")
    if not isinstance(said.get("exp"), (int, float)):
        said.pop("exp", None)
    if said.get("active") is not True or said.get("exp", time.time()) + LEEWAY < time.time():
        raise Problem("This sign-in is no longer valid.", "Sign in again.")
    if said.get("iss", description.issuer) != description.issuer:
        raise Problem("The sign-in comes from another service.")
    return said
