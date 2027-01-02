"""The protocol: what Sauron asks a sign-in service, and what it believes."""
import base64
import contextlib
import datetime
import hashlib
import http.server
import json
import ssl
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import NameOID

from src.config import settings
from src.sso import oidc
from src.sso.oidc import Connection, Problem
from tests.test_sso.standin import ADDRESS, Service, connected, key, public

BACK = "https://sauron.example.org/admin/signed-in"


@pytest.fixture
def service(monkeypatch):
    return connected(monkeypatch, Service())


def connection(**changes):
    return Connection(**{"address": ADDRESS, "client_id": "sauron", "secret": "made-up-secret", **changes})


async def sign_in(service, **changes):
    """The whole way: there, sign in, and back."""
    to = connection(**changes)
    begun = oidc.begin(await oidc.describe(to), to, BACK)
    back = service.sign_in(begun.url)
    assert back["state"] == begun.state
    return await oidc.finish(to, back["code"], BACK, begun.nonce, begun.verifier)


async def refused(what, *words):
    with pytest.raises(Problem) as caught:
        await what
    said = f"{caught.value} {caught.value.fix}"
    for word in words:
        assert word in said, said
    return said


# A sign-in

@pytest.mark.asyncio
async def test_a_sign_in_brings_name_id_and_fields(service):
    arrived = await sign_in(service)
    assert (arrived.subject, arrived.name) == ("p-1", "dana@example.org")
    assert arrived.fields["groups"] == ["/network"] and arrived.notes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("person, name", [
    ({"email": None, "preferred_username": "dana"}, "dana"),
    ({"email": None}, "Dana Reyes"),
    ({"email": None, "name": None, "upn": "dana@corp.example.org"}, "dana@corp.example.org"),
    ({"email": None, "name": None}, "p-1"),
    ({"email": ["odd"], "name": "  "}, "p-1"),
])
async def test_the_name_is_the_best_there_is(service, person, name):
    service.person |= person
    assert (await sign_in(service)).name == name


@pytest.mark.asyncio
async def test_the_way_there_has_pkce_state_and_nonce(service):
    description = await oidc.describe(connection())
    one, two = (oidc.begin(description, connection(), BACK) for _ in range(2))
    asked = {k: v[0] for k, v in parse_qs(urlsplit(one.url).query).items()}
    assert asked["redirect_uri"] == BACK and asked["scope"] == "openid profile email" and asked["code_challenge_method"] == "S256"
    assert asked["code_challenge"] == base64.urlsafe_b64encode(hashlib.sha256(one.verifier.encode()).digest()).decode().rstrip("=")
    assert len({one.state, two.state, one.nonce, two.nonce, one.verifier, two.verifier}) == 6
    assert "prompt" not in asked
    assert "prompt=login" in oidc.begin(description, connection(), BACK, again=True).url


@pytest.mark.asyncio
async def test_an_address_with_a_question_mark_keeps_what_it_has(service):
    service.document["authorization_endpoint"] = ADDRESS + "/authorize?tenant=a"
    url = oidc.begin(await oidc.describe(connection()), connection(), BACK).url
    assert url.count("?") == 1 and "tenant=a&" in url


@pytest.mark.asyncio
@pytest.mark.parametrize("claims, word", [
    ({"iss": "https://other.example.org"}, "another service"),
    ({"aud": "other"}, "another program"),
    ({"aud": ["sauron", "other"], "azp": "other"}, "another program"),
    ({"aud": ["sauron", "other"]}, "another program"),
    ({"exp": int(time.time()) - 600}, "clock"),
    ({"iat": int(time.time()) + 600}, "clock"),
    ({"nonce": "other"}, "belong"),
    ({"nonce": None}, "belong"),
    ({"sub": None}, "who"),
    ({"sub": ""}, "who"),
    ({"exp": None}, "complete"),
])
async def test_a_sign_in_that_isnt_right_is_refused(service, claims, word):
    service.id_token = claims
    await refused(sign_in(service), word)


@pytest.mark.asyncio
async def test_several_audiences_are_fine_if_sauron_asked(service):
    service.id_token = {"aud": ["sauron", "other"], "azp": "sauron"}
    assert (await sign_in(service)).subject == "p-1"


@pytest.mark.asyncio
async def test_unsigned_and_wrongly_signed_ones_are_refused(service, monkeypatch):
    whole = service.token
    made = {}
    monkeypatch.setattr(service, "token", lambda claims, **how: made["by"](claims))
    pem = key("k1").public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def with_public_key(claims):  # the usual trick: the public key as a shared secret
        import hmac
        head, body = (base64.urlsafe_b64encode(json.dumps(x).encode()).decode().rstrip("=") for x in ({"alg": "HS256", "kid": "k1"}, claims))
        sign = hmac.new(pem, f"{head}.{body}".encode(), hashlib.sha256).digest()
        return f"{head}.{body}.{base64.urlsafe_b64encode(sign).decode().rstrip('=')}"

    made["by"] = lambda claims: jwt.encode(claims, None, algorithm="none")
    await refused(sign_in(service), "none")
    made["by"] = with_public_key
    await refused(sign_in(service), "HS256")
    made["by"] = lambda claims: whole(claims, key_name="k9", headers={"kid": "k1"})
    await refused(sign_in(service), "signature")
    made["by"] = lambda claims: whole(claims)[:-6] + "AAAAAA"
    await refused(sign_in(service), "signature")
    made["by"] = lambda claims: "nonsense"
    await refused(sign_in(service), "read")


@pytest.mark.asyncio
@pytest.mark.parametrize("name, alg", [("k1", "RS512"), ("k1", "PS256"), ("ec1", "ES256")])
async def test_other_modern_signatures_work(service, name, alg):
    service.key, service.alg, service.keys = name, alg, [public(name)]
    assert (await sign_in(service)).subject == "p-1"


@pytest.mark.asyncio
async def test_a_key_counts_only_for_what_it_is_for(service):
    service.keys = [public("k1", use="enc")]
    await refused(sign_in(service), "key")
    oidc.forget()
    service.keys = [public("k1", alg="PS256")]
    await refused(sign_in(service), "signature")


@pytest.mark.asyncio
async def test_one_key_without_a_name_is_enough(service):
    service.keys = [{k: v for k, v in public("k1").items() if k != "kid"}]
    assert (await sign_in(service)).subject == "p-1"


@pytest.mark.asyncio
async def test_new_keys_are_fetched_once(service):
    service.document["introspection_endpoint"] = None
    await sign_in(service)
    service.rotate()
    oidc.KEYS_EVERY, before = 0, oidc.KEYS_EVERY
    try:
        assert (await sign_in(service)).subject == "p-1"
    finally:
        oidc.KEYS_EVERY = before
    service.asked.clear()
    for number in range(20):
        await refused(oidc.read_token(connection(programs=("open-webui",)), service.token({}, headers={"kid": f"made-up-{number}"})), "key")
    assert service.asked.count("/keys") <= 1


# The user information

@pytest.mark.asyncio
async def test_userinfo_fills_what_the_id_token_leaves_out(service):
    service.id_token = {"groups": None, "email": "from-the-id-token@example.org"}
    arrived = await sign_in(service)
    assert arrived.fields["groups"] == ["/network"] and arrived.fields["email"] == "from-the-id-token@example.org"


@pytest.mark.asyncio
async def test_userinfo_of_somebody_else_is_refused(service):
    service.userinfo = {"sub": "p-2"}
    await refused(sign_in(service), "somebody else")


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [httpx.Response(500), httpx.Response(200, text="<html>"), httpx.Response(200, json=[1]),
                                    httpx.Response(200, text="a.b.c", headers={"content-type": "application/jwt"})])
async def test_userinfo_that_fails_is_noted(service, answer):
    service.answers["/userinfo"] = answer
    arrived = await sign_in(service)
    assert arrived.subject == "p-1" and len(arrived.notes) == 1 and "user information" in arrived.notes[0]


@pytest.mark.asyncio
async def test_a_service_without_userinfo_is_fine(service):
    service.document["userinfo_endpoint"] = None
    arrived = await sign_in(service)
    assert arrived.fields["groups"] == ["/network"] and arrived.notes == []


# How Sauron proves who it is

@pytest.mark.asyncio
@pytest.mark.parametrize("methods", [None, ["client_secret_basic"], ["client_secret_post"], ["private_key_jwt", "client_secret_post"]])
async def test_id_and_secret_go_the_way_the_service_wants(service, methods):
    service.methods = methods
    service.client_id, service.secret = "sauron:a b", "s%c+r&t é"
    assert (await sign_in(service, client_id=service.client_id, secret=service.secret)).subject == "p-1"


@pytest.mark.asyncio
async def test_a_client_without_a_secret(service):
    service.secret = ""
    assert (await sign_in(service, secret="")).subject == "p-1"


@pytest.mark.asyncio
async def test_what_the_service_says_about_a_wrong_secret(service):
    said = await refused(sign_in(service, secret="wrong"), "client ID or secret")
    assert "wrong" not in said.replace("wrongly", "")


@pytest.mark.asyncio
async def test_other_refusals_are_named(service):
    service.answers["/token"] = httpx.Response(400, json={"error": "invalid_grant", "error_description": "Code not valid"})
    await refused(sign_in(service), "Code not valid")
    service.answers["/token"] = httpx.Response(200, json={"access_token": "x"})
    await refused(sign_in(service), "openid")
    service.answers["/token"] = httpx.Response(502, text="<html>")
    await refused(sign_in(service), "502")


# The public description

@pytest.mark.asyncio
@pytest.mark.parametrize("typed", [ADDRESS, ADDRESS + "/", ADDRESS + "/.well-known/openid-configuration", f"  {ADDRESS} "])
async def test_the_address_is_understood(service, typed):
    description = await oidc.describe(connection(address=typed))
    assert description.issuer == ADDRESS and description.token == ADDRESS + "/token" and not description.unencrypted


@pytest.mark.asyncio
async def test_a_final_slash_can_belong_to_the_address(service):
    service.document["issuer"] = ADDRESS + "/"
    service.id_token = {"iss": ADDRESS + "/"}
    assert (await sign_in(service)).subject == "p-1"


@pytest.mark.asyncio
async def test_what_is_wrong_with_an_address_is_named(service):
    async def look(answer=None, **document):
        oidc.forget()
        service.answers = {"/.well-known/openid-configuration": answer} if answer else {}
        service.document = document
        return oidc.describe(connection())
    await refused(await look(issuer="https://other.example.org"), "https://other.example.org")
    await refused(await look(issuer="https://login.example.org/{tenantid}/v2.0"), "directory ID")
    await refused(await look(httpx.Response(200, text="<html>")), "OpenID Connect")
    await refused(await look(httpx.Response(200, json=[])), "OpenID Connect")
    await refused(await look(httpx.Response(404)), "404")
    await refused(await look(httpx.Response(302, headers={"location": "https://elsewhere.example.org/x"})), "https://elsewhere.example.org/x")
    await refused(await look(httpx.Response(200, content=b"{" + b" " * 2_000_000)), "too long")
    await refused(await look(token_endpoint=None), "token_endpoint")
    await refused(await look(token_endpoint="http://login.example.org/token"), "encrypted")
    await refused(await look(jwks_uri="javascript:alert(1)"), "jwks_uri")
    service.down = True
    await refused(await look(), "can't be reached")


@pytest.mark.asyncio
@pytest.mark.parametrize("address", ["", "login.example.org", "ftp://login.example.org", "https://a:b@login.example.org", "https://login.example.org/?a=b", "https://"])
async def test_what_isnt_an_address(service, address):
    await refused(oidc.describe(connection(address=address)), "address")
    assert service.asked == []


@pytest.mark.asyncio
async def test_plain_http_is_marked(monkeypatch):
    connected(monkeypatch, Service("http://login.example.org"))
    assert (await oidc.describe(connection(address="http://login.example.org"))).unencrypted


@pytest.mark.asyncio
async def test_the_description_is_kept_and_an_old_one_helps_out(service, monkeypatch):
    await oidc.describe(connection())
    await oidc.describe(connection())
    assert service.asked == ["/.well-known/openid-configuration"]
    await oidc.describe(connection(), newest=0)
    assert len(service.asked) == 2
    service.down = True
    monkeypatch.setattr(oidc, "KEEP", 0)
    assert (await oidc.describe(connection())).issuer == ADDRESS
    await refused(oidc.describe(connection(), newest=0), "can't be reached")


# Certificates

def certificate(name, by=None, authority=False, old=False):
    """``old`` leaves out what newer rules ask for, as many organizations' own authorities do."""
    own = key("tls-" + name)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    made = (x509.CertificateBuilder().subject_name(subject).issuer_name(by[0].subject if by else subject).public_key(own.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=30))
            .add_extension(x509.BasicConstraints(ca=authority, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False))
    if old:
        return made.sign(by[1] if by else own, hashes.SHA256()), own
    if authority:
        made = made.add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
    made = (made.add_extension(x509.SubjectKeyIdentifier.from_public_key(own.public_key()), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key((by[1] if by else own).public_key()), critical=False)
            .sign(by[1] if by else own, hashes.SHA256()))
    return made, own


@contextlib.contextmanager
def serving(folder, old=False):
    root = certificate("Example Organization Root CA", authority=True, old=old)
    own, private = certificate("localhost", by=root, old=old)
    pem = own.public_bytes(serialization.Encoding.PEM) + private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    (folder / "server.pem").write_bytes(pem)

    class Answer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            at = f"https://localhost:{self.server.server_port}"
            body = json.dumps({"issuer": at, "authorization_endpoint": at + "/a", "token_endpoint": at + "/t", "jwks_uri": at + "/k"}).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Answer)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "server.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"https://localhost:{server.server_port}", root[0].public_bytes(serialization.Encoding.PEM).decode()
    server.shutdown()


@pytest.fixture(scope="module")
def https_server(tmp_path_factory):
    """A real server on this computer, with a certificate that only a made-up authority vouches for."""
    with serving(tmp_path_factory.mktemp("tls")) as there:
        yield there


@pytest.mark.asyncio
async def test_own_certificate(https_server):
    address, root = https_server
    oidc.forget()
    await refused(oidc.describe(connection(address=address)), "certificate")
    assert (await oidc.describe(connection(address=address, certificate=root))).issuer == address


@pytest.mark.asyncio
async def test_certificates_of_an_older_authority(tmp_path, monkeypatch):
    """Python 3.13 and later refuse them for their form alone, although browsers don't."""
    def strict(*args, before=ssl.create_default_context, **more):
        context = before(*args, **more)
        context.verify_flags |= ssl.VERIFY_X509_STRICT
        return context
    monkeypatch.setattr(ssl, "create_default_context", strict)
    oidc.forget()
    with serving(tmp_path, old=True) as (address, root):
        assert (await oidc.describe(connection(address=address, certificate=root))).issuer == address
        oidc.forget()
        other = certificate("Another Root CA", authority=True)[0].public_bytes(serialization.Encoding.PEM).decode()
        await refused(oidc.describe(connection(address=address, certificate=other)), "certificate")
        await refused(oidc.describe(connection(address=address.replace("localhost", "127.0.0.1"), certificate=root)), "certificate")


@pytest.mark.asyncio
async def test_certificate_errors_cant_be_ignored(https_server, monkeypatch):
    from src.ssl_config import apply_ssl_verify_setting
    monkeypatch.setattr(settings, "ssl_verify", False)
    apply_ssl_verify_setting()
    oidc.forget()
    await refused(oidc.describe(connection(address=https_server[0])), "certificate")


# Access tokens, which other programs hand on

@pytest.mark.asyncio
async def test_a_token_for_an_accepted_program(service):
    arrived = await oidc.read_token(connection(programs=("open-webui",)), service.access_token())
    assert arrived.subject == "p-1" and arrived.fields["groups"] == ["/network"] and arrived.expires_at > time.time()


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [{"aud": "sauron"}, {"aud": ["x", "sauron"]}, {"aud": "api://sauron"}])
async def test_a_token_made_for_sauron_needs_no_listed_program(service, claims):
    assert (await oidc.read_token(connection(), service.access_token(**claims))).subject == "p-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [{"nonce": "n"}, {"typ": None, "nonce": "n", "scope": "openid"}])
async def test_older_services_put_the_nonce_into_access_tokens_too(service, claims):
    assert (await oidc.read_token(connection(), service.access_token(aud="sauron", **claims))).subject == "p-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["client_id", "appid"])
async def test_other_names_for_the_program(service, name):
    token = service.access_token(**{"azp": None, name: "open-webui"})
    assert (await oidc.read_token(connection(programs=("open-webui",)), token)).subject == "p-1"


@pytest.mark.asyncio
async def test_what_every_token_is_meant_for_is_no_program(service):
    """Keycloak writes "account" into the tokens of all programs. Whoever accepts that would accept each of them."""
    with pytest.raises(oidc.OtherProgram) as error:
        await oidc.read_token(connection(programs=("account",)), service.access_token(azp="wiki", aud="account"))
    assert error.value.programs == ["wiki"]


@pytest.mark.asyncio
@pytest.mark.parametrize("claims, word", [
    ({}, "open-webui"), ({"azp": None, "aud": "graph"}, "graph"), ({"aud": "sauron", "typ": "ID"}, "ID token"), ({"aud": "sauron", "typ": None, "nonce": "n"}, "ID token"),
    ({"aud": "sauron", "exp": int(time.time()) - 600}, "expired"), ({"aud": "sauron", "iss": "https://other.example.org"}, "another service"),
    ({"aud": "sauron", "sub": None}, "who"),
])
async def test_tokens_that_dont_count(service, claims, word):
    await refused(oidc.read_token(connection(), service.access_token(**claims)), word)


@pytest.mark.asyncio
async def test_a_token_of_another_service_is_shown_to_nobody(service):
    """Whoever gets a token could use it, so this service must not see those of others."""
    foreign = service.token({"iss": "https://other.example.org", "sub": "p-1", "aud": "sauron", "exp": int(time.time()) + 300}, key_name="foreign")
    await refused(oidc.read_token(connection(), foreign), "another service")
    assert "/introspect" not in service.asked


@pytest.mark.asyncio
async def test_sauron_asks_about_tokens_it_cant_read(service):
    ends = int(time.time()) + 300
    service.introspection["opaque-1"] = {"active": True, "sub": "p-1", "client_id": "open-webui", "exp": ends, "username": "dana", "groups": ["/network"]}
    arrived = await oidc.read_token(connection(programs=("open-webui",)), "opaque-1")
    assert (arrived.subject, arrived.expires_at) == ("p-1", ends) and arrived.fields["groups"] == ["/network"]
    await refused(oidc.read_token(connection(), "opaque-1"), "open-webui")
    await refused(oidc.read_token(connection(programs=("open-webui",)), "opaque-2"), "no longer")
    service.introspection["opaque-3"] = {"active": True, "sub": "p-1", "client_id": "open-webui", "iss": "https://other.example.org"}
    await refused(oidc.read_token(connection(programs=("open-webui",)), "opaque-3"), "another service")
    service.introspection["opaque-4"] = {"active": "true", "sub": "p-1", "client_id": "open-webui"}
    await refused(oidc.read_token(connection(programs=("open-webui",)), "opaque-4"), "no longer")
    service.introspection["opaque-5"] = {"active": True, "sub": "p-1", "client_id": "open-webui", "exp": "soon"}
    assert (await oidc.read_token(connection(programs=("open-webui",)), "opaque-5")).expires_at <= time.time() + 301
    service.introspection["opaque-6"] = {"active": True, "sub": "p-1", "client_id": "open-webui", "exp": time.time() - 600}
    await refused(oidc.read_token(connection(programs=("open-webui",)), "opaque-6"), "no longer")
    oidc.forget()
    service.document["introspection_endpoint"] = None
    await refused(oidc.read_token(connection(programs=("open-webui",)), "opaque-1"), "can't be asked")


@pytest.mark.asyncio
async def test_sauron_asks_about_tokens_signed_with_a_key_that_isnt_published(service):
    token = service.token({"sub": "p-1"}, key_name="k7")
    await refused(oidc.read_token(connection(programs=("open-webui",)), token), "no longer")
    service.introspection[token] = {"active": True, "sub": "p-1", "client_id": "open-webui"}
    assert (await oidc.read_token(connection(programs=("open-webui",)), token)).subject == "p-1"


@pytest.mark.asyncio
async def test_userinfo_of_a_token(service):
    fields = await oidc.userinfo(connection(), "made-up-access-token", "p-1")
    assert fields["groups"] == ["/network"]
    await refused(oidc.userinfo(connection(), "made-up-access-token", "p-2"), "somebody else")


def test_the_secret_isnt_shown():
    assert "made-up-secret" not in repr(connection()) and "made-up-secret" not in str(connection())
