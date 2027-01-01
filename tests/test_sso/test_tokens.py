"""Questions of other programs, with the sign-in of the person who asks."""
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from src.auth.jwt import create_token
from src.config import settings
from src.mcp.auth import MCPAuthenticationError, identify
from src.sso import store as sso, tokens
from src.sso.oidc import Connection
from tests.test_sso.standin import ADDRESS, Service, connected

KEY = "a-made-up-key"


@pytest_asyncio.fixture
async def chat(ready, monkeypatch):
    """Open WebUI, whose tokens Sauron accepts."""
    monkeypatch.setattr(settings, "api_keys", KEY)
    monkeypatch.setattr(settings, "mcp_openwebui_trust_headers", True)
    monkeypatch.setattr(settings, "mcp_openwebui_username_header", "X-Sauron-Username")
    monkeypatch.setattr(settings, "mcp_openwebui_groups_header", "X-Sauron-User-Groups")
    monkeypatch.setattr(settings, "mcp_openwebui_allow_all_group", False)
    monkeypatch.setattr("src.api.routes_ingest._metadata_store", ready.store)
    tokens.forget()

    async def change(**values):
        connection = (await sso.service(ready.store, ready.id)).connection
        await sso.change_service(ready.store, ready.id, connection=Connection(**{**vars(connection), **values}))
    await change(programs=("open-webui",))

    async def people():
        await tokens.counted()
        return {p.name: p for p in await sso.question_people(ready.store, days=30)}

    def headers(token=None, **more):
        return {"X-API-Key": KEY, "X-Sauron-Username": "dana", "X-Sauron-User-Groups": "field",
                **({"Authorization": f"Bearer {token}"} if token is not None else {}), **more}
    return SimpleNamespace(store=ready.store, there=ready.there, id=ready.id, change=change, people=people, headers=headers)


@pytest.fixture
def required(monkeypatch):
    monkeypatch.setattr(settings, "require_own_sign_in", True)


async def refused(headers, status=401) -> str:
    with pytest.raises(MCPAuthenticationError) as error:
        await identify(headers)
    assert error.value.status_code == status
    return str(error.value)


# Before the switch

@pytest.mark.asyncio
async def test_names_from_open_webui_count_until_the_switch(chat):
    who = await identify(chat.headers(chat.there.access_token()))
    assert (who.username, who.groups, who.no_access) == ("dana", ["field"], "")
    dana = (await chat.people())["dana"]
    assert dana.with_own and "open-webui" in dana.programs and dana.problem == ""


@pytest.mark.asyncio
async def test_a_question_without_a_token_is_counted(chat):
    assert (await identify(chat.headers())).groups == ["field"]
    dana = (await chat.people())["dana"]
    assert not dana.with_own and dana.problem == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("claims, word", [({"azp": "wiki"}, "wiki"), ({"exp": 1}, "expired"), ({"iss": "https://other.example.org"}, "another service")])
async def test_a_refused_token_breaks_nothing(chat, claims, word):
    assert (await identify(chat.headers(chat.there.access_token(**claims)))).groups == ["field"]
    dana = (await chat.people())["dana"]
    assert not dana.with_own and word in dana.problem
    if word == "wiki":
        assert dana.programs == ["wiki"] and dana.service_id == chat.id


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "not-a-token", "a.b.c"])
async def test_neither_does_something_that_isnt_one(chat, token):
    assert (await identify(chat.headers(token))).groups == ["field"]
    assert not (await chat.people())["dana"].with_own


@pytest.mark.asyncio
async def test_a_service_that_cant_be_reached_holds_nothing_up(chat, monkeypatch):
    chat.there.down = True
    begun = time.monotonic()
    assert (await identify(chat.headers(chat.there.access_token()))).groups == ["field"]
    assert time.monotonic() - begun < 1
    assert "can't be reached" in (await chat.people())["dana"].problem


@pytest.mark.asyncio
async def test_who_would_have_no_access_is_known_before_the_switch(chat):
    await identify(chat.headers(chat.there.access_token(groups=["/wiki"])))
    dana = (await chat.people())["dana"]
    assert dana.with_own and "/wiki" in dana.problem


@pytest.mark.asyncio
async def test_without_a_service_everything_is_as_before(chat):
    token = chat.there.access_token()
    await sso.change_service(chat.store, chat.id, state="off")
    assert (await identify(chat.headers(token))).groups == ["field"]  # switched off again
    await identify(chat.headers())
    assert await chat.people() == {}
    await sso.remove_service(chat.store, chat.id)
    assert "Invalid token" in await refused(chat.headers(token))
    assert (await identify(chat.headers())).groups == ["field"]


@pytest.mark.asyncio
async def test_a_token_is_no_way_in_before_the_switch(chat, monkeypatch):
    monkeypatch.setattr(settings, "mcp_openwebui_trust_headers", False)
    await refused(chat.headers(chat.there.access_token()))


@pytest.mark.asyncio
async def test_a_database_that_cant_be_read_breaks_no_question(chat, monkeypatch):
    monkeypatch.setattr(sso, "services", AsyncMock(side_effect=RuntimeError("made up")))
    assert (await identify(chat.headers())).groups == ["field"]
    await tokens.counted()


# After the switch

@pytest.mark.asyncio
async def test_only_the_token_counts(chat, required):
    who = await identify(chat.headers(chat.there.access_token(), **{"X-Sauron-User-Groups": "security,ALL", "X-Sauron-Username": "somebody else"}))
    assert (who.username, who.groups, who.identity_source) == ("dana@example.org", ["network"], "sign-in")
    assert who.agent_id == "p-1" and who.no_access == ""


@pytest.mark.asyncio
async def test_the_mapping_counts_as_it_is_now(chat, required):
    token = chat.there.access_token()
    assert (await identify(chat.headers(token))).groups == ["network"]
    group = next(g for g in await sso.company_groups(chat.store, chat.id) if g.value == "/network")
    await sso.map_group(chat.store, group.id, gives=["security"])
    assert (await identify(chat.headers(token))).groups == ["security"]


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "", " "])
async def test_no_token_no_answer(chat, required, token):
    said = await refused(chat.headers(token))
    assert "your own sign-in" in said and "company account" in said
    assert not (await chat.people())["dana"].with_own


@pytest.mark.asyncio
async def test_neither_with_a_signed_name_from_open_webui(chat, required, monkeypatch):
    import jwt
    secret = "a-made-up-secret-of-open-webui-32-bytes"
    monkeypatch.setattr(settings, "mcp_openwebui_jwt_secret", secret)
    now = int(time.time())
    signed = jwt.encode({"sub": "u-1", "email": "dana@example.org", "iss": "open-webui", "iat": now, "exp": now + 60}, secret, algorithm="HS256")
    await refused(chat.headers(**{"X-OpenWebUI-User-Jwt": signed}))
    who = await identify(chat.headers(chat.there.access_token(), **{"X-OpenWebUI-User-Jwt": signed}))
    assert who.groups == ["network"]


@pytest.mark.asyncio
@pytest.mark.parametrize("claims, word", [({"azp": "wiki"}, "wiki"), ({"exp": 1}, "expired"), ({"iss": "https://other.example.org"}, "service"),
                                          ({"typ": "ID"}, "ID token")])
async def test_a_refused_token_says_why(chat, required, claims, word):
    assert word in await refused(chat.headers(chat.there.access_token(**claims)))
    assert word in (await chat.people())["dana"].problem


@pytest.mark.asyncio
async def test_a_program_that_is_no_longer_accepted(chat, required):
    token = chat.there.access_token()
    await identify(chat.headers(token))
    await chat.change(programs=())
    assert "open-webui" in await refused(chat.headers(token))


@pytest.mark.asyncio
async def test_the_key_of_the_program_is_still_needed(chat, required):
    token = chat.there.access_token()
    chat.there.asked.clear()
    for key in ("", "wrong"):
        assert "API key" in await refused(chat.headers(token, **{"X-API-Key": key}), 403)
    assert chat.there.asked == []


@pytest.mark.asyncio
async def test_saurons_own_tokens_still_count(chat, required):
    who = await identify(chat.headers(create_token("robot", ["security"])))
    assert (who.username, who.groups) == ("robot", ["security"])
    assert "expired" in await refused(chat.headers(create_token("robot", ["security"], expiration_minutes=-5)))
    assert await chat.people() == {}


@pytest.mark.asyncio
async def test_a_service_that_is_off(chat, required):
    token = chat.there.access_token()
    await identify(chat.headers(token))
    await sso.change_service(chat.store, chat.id, state="off")
    assert "switched on" in await refused(chat.headers(token))


@pytest.mark.asyncio
async def test_the_right_one_of_several_services(chat, required, monkeypatch):
    other = Service("https://sso.example.net")
    connected(monkeypatch, chat.there, other)
    second = await sso.add_service(chat.store, "PingFederate", state="on",
                                   connection=Connection(other.address, "sauron", "made-up-secret", field="groups", programs=("open-webui",)))
    await sso.map_group(chat.store, (await sso.add_company_group(chat.store, second.id, "/network")).id, gives=["security"])
    assert (await identify(chat.headers(other.access_token()))).groups == ["security"]
    assert (await identify(chat.headers(chat.there.access_token()))).groups == ["network"]
    other.asked.clear(), chat.there.asked.clear()
    assert "which service" in await refused(chat.headers("opaque-1"))
    assert other.asked == chat.there.asked == []  # nobody gets a token that may belong to somebody else
    tokens.forget()
    chat.there.down = True
    assert (await identify(chat.headers(other.access_token(jti="2")))).groups == ["security"]


@pytest.mark.asyncio
async def test_the_older_tokens_of_microsoft(chat, required):
    token = chat.there.access_token(iss="https://sts.windows.net/1234/")
    assert "requestedAccessTokenVersion" in await refused(chat.headers(token))


# What the service is asked, and how often

@pytest.mark.asyncio
async def test_groups_that_arent_in_the_token_are_asked_for_once(chat, required):
    token = chat.there.access_token(groups=None)
    chat.there.asked.clear()
    for _ in range(3):
        assert (await identify(chat.headers(token))).groups == ["network"]
    assert chat.there.asked.count("/userinfo") == 1


@pytest.mark.asyncio
async def test_groups_in_the_token_need_no_question(chat, required):
    chat.there.asked.clear()
    await identify(chat.headers(chat.there.access_token()))
    assert "/userinfo" not in chat.there.asked


@pytest.mark.asyncio
async def test_an_unreadable_token_is_asked_about_once(chat, required):
    chat.there.introspection["opaque-1"] = {"active": True, "sub": "p-1", "client_id": "open-webui", "exp": int(time.time()) + 300,
                                            "username": "dana", "groups": ["/network"]}
    for _ in range(3):
        assert (await identify(chat.headers("opaque-1"))).groups == ["network"]
    assert chat.there.asked.count("/introspect") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("ends, minutes, later", [(120, 60, 150), (36000, 5, 330)])
async def test_an_answer_is_kept_until_it_ends(chat, required, monkeypatch, ends, minutes, later):
    monkeypatch.setattr(settings, "session_minutes", minutes)
    now = time.time()
    chat.there.introspection["opaque-1"] = {"active": True, "sub": "p-1", "client_id": "open-webui", "exp": int(now) + ends, "groups": ["/network"]}
    await identify(chat.headers("opaque-1"))
    chat.there.introspection.clear()
    await identify(chat.headers("opaque-1"))
    monkeypatch.setattr(tokens.time, "time", lambda: now + later)
    await refused(chat.headers("opaque-1"))


@pytest.mark.asyncio
async def test_no_groups_when_the_service_gives_none(chat, required):
    chat.there.answers["/userinfo"] = httpx.Response(403)
    token = chat.there.access_token(groups=None)
    chat.there.asked.clear()
    who = await identify(chat.headers(token))
    assert who.groups == [] and "sent no groups" in who.no_access
    await identify(chat.headers(token))
    assert chat.there.asked.count("/userinfo") == 1
    del chat.there.answers["/userinfo"]
    now = time.time()
    monkey = pytest.MonkeyPatch()
    with monkey.context() as patch:
        patch.setattr(tokens.time, "time", lambda: now + 61)
        assert (await identify(chat.headers(token))).groups == ["network"]


@pytest.mark.asyncio
async def test_user_information_of_somebody_else(chat, required):
    chat.there.userinfo["sub"] = "p-2"
    assert "somebody else" in await refused(chat.headers(chat.there.access_token(groups=None)))


@pytest.mark.asyncio
async def test_new_groups_wait_for_their_mapping(chat, required):
    await identify(chat.headers(chat.there.access_token(groups=["/network", "/brand-new"])))
    assert "/brand-new" in [g.value for g in await sso.company_groups(chat.store, chat.id) if g.waiting]


@pytest.mark.asyncio
async def test_not_everything_is_kept_forever(chat, required, monkeypatch):
    monkeypatch.setattr(tokens, "MOST", 3)
    for number in range(6):
        await identify(chat.headers(chat.there.access_token(jti=str(number))))
    assert len(tokens._known) <= 3


@pytest.mark.asyncio
@pytest.mark.parametrize("subject", ["Zoë Ångström", "a\nb", "x" * 400])
async def test_any_name_can_be_handed_on_in_a_header(chat, required, subject):
    who = await identify(chat.headers(chat.there.access_token(sub=subject)))
    assert who.agent_id.isascii() and who.agent_id.isprintable() and 0 < len(who.agent_id) <= 200


# People whose groups give nothing, and what the programs show

@pytest_asyncio.fixture
async def asked(chat, monkeypatch):
    from src.api import routes_openai_compat as compat
    from src.auth.http import EndpointAuthenticationMiddleware
    from src.generation.rag_chain import RAGResponse
    app = FastAPI()
    app.include_router(compat.router)
    app.add_middleware(EndpointAuthenticationMiddleware)
    run = AsyncMock(return_value=RAGResponse(answer="A made-up answer", citations=[]))
    monkeypatch.setattr(compat, "agent_query", run)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://sauron.test") as client:
        async def ask(headers, **more):
            return await client.post("/v1/chat/completions", headers=headers, json={"messages": [{"role": "user", "content": "deploy"}], **more})
        yield SimpleNamespace(ask=ask, run=run)


@pytest.mark.asyncio
async def test_a_chat_answer_uses_the_mapped_groups(chat, required, asked):
    answer = await asked.ask(chat.headers(chat.there.access_token()))
    assert answer.status_code == 200 and asked.run.await_args.kwargs["user_groups"] == ["network"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_people_without_access_are_told_in_the_chat(chat, required, asked, stream):
    answer = await asked.ask(chat.headers(chat.there.access_token(groups=["/wiki", "/a_b*c*"])), stream=stream)
    assert answer.status_code == 200
    for word in ("dana@example.org", "/wiki", "/a_b*c*", "administrator", "Keycloak"):
        assert word in answer.text
    asked.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_refusal_can_be_shown_by_a_chat_program(chat, required, asked):
    for headers, status in ((chat.headers(), 401), (chat.headers(chat.there.access_token(azp="wiki")), 401)):
        answer = await asked.ask(headers)
        said = answer.json()
        assert answer.status_code == status and said["error"]["message"] == said["detail"] and "sign-in" in said["detail"]


@pytest.mark.asyncio
async def test_the_token_goes_nowhere_else(chat, required, asked, caplog):
    from src.generation.llm_client import llm_session, outbound_llm_headers
    caplog.set_level(logging.DEBUG)
    for token in (chat.there.access_token(), chat.there.access_token(azp="wiki"), chat.there.access_token(groups=None)):
        answer = await asked.ask(chat.headers(token))
        await tokens.counted()
        signature = token.rpartition(".")[2]
        assert signature not in caplog.text and signature not in answer.text
        assert signature not in repr(tokens._known)
        handed_on = dict(asked.run.await_args.kwargs)
        with llm_session(headers=handed_on.pop("session_headers"), agent_id=handed_on["agent_id"]):  # only some of them go to the model
            assert signature not in repr(outbound_llm_headers()) and signature not in repr(handed_on)
        async with chat.store.engine.connect() as db:
            from sqlalchemy import text
            for (table,) in (await db.execute(text("SELECT name FROM sqlite_master WHERE type='table'"))).all():
                assert signature not in str((await db.execute(text(f'SELECT * FROM "{table}"'))).all()), table


@pytest.mark.asyncio
async def test_downloads_through_open_webui_name_groups_too(chat, required, monkeypatch):
    from fastapi import HTTPException
    from src.sources.auth import require_download_identity
    from src.sources.service import download_url
    monkeypatch.setattr(settings, "source_download_webui_url", "https://chat.example.org")
    monkeypatch.setattr(settings, "source_download_jwt_secret", "a-made-up-secret-of-the-downloads-32")
    assert download_url("d", "r") is None
    request = SimpleNamespace(headers={"x-api-key": KEY, "x-sauron-download-identity": "whatever"})
    with pytest.raises(HTTPException) as error:
        await require_download_identity(request, "d", "r")
    assert error.value.status_code == 403 and "My documents" in error.value.detail


# An open dataset

@pytest.mark.asyncio
@pytest.mark.parametrize("own", [False, True])
async def test_everybody_reads_an_open_dataset_and_nobody_can_say_so_themselves(chat, monkeypatch, own):
    monkeypatch.setattr(settings, "require_own_sign_in", own)

    async def groups(**more):
        return (await identify(chat.headers(chat.there.access_token() if own else None, **more))).groups
    mine, said = ["network"] if own else ["field"], {"X-Sauron-User-Groups": "field,@everyone"}
    sauron = {"X-API-Key": KEY, "Authorization": f"Bearer {create_token('ana', ['field', '@everyone'])}"}
    assert await groups(**said) == mine and (await identify(sauron)).groups == ["field"]
    await chat.store.add_dataset("Products", "products", default_acl_groups=["security", "@everyone"])
    assert await groups(**said) == await groups() == [*mine, "@everyone"] and (await identify(sauron)).groups == ["field", "@everyone"]


@pytest.mark.asyncio
async def test_without_any_group_an_open_dataset_still_answers(chat, required):
    chat.there.person["groups"] = ["/wiki"]
    assert "none of your groups" in (await identify(chat.headers(chat.there.access_token()))).no_access
    await chat.store.add_dataset("Products", "products", default_acl_groups=["@everyone"])
    who = await identify(chat.headers(chat.there.access_token()))
    assert (who.groups, who.no_access) == (["@everyone"], "")
