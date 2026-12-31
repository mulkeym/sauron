"""Signing in to the control panel, from the first page to the last."""
import re
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio

from src.admin import routes, sign_in_routes
from src.auth import emergency
from src.config import settings
from src.sso import sign_in, store as sso
from src.sso.oidc import Connection
from tests.test_admin.test_dataset_page import words
from tests.test_sso.conftest import ready, store  # noqa: F401
from tests.test_sso.standin import ADDRESS

pytestmark = pytest.mark.asyncio
HERE = "https://sauron.example.org"


@pytest_asyncio.fixture
async def panel(ready, monkeypatch):  # noqa: F811
    from src.main import create_app
    monkeypatch.setattr(routes, "get_metadata_store", lambda: ready.store)
    monkeypatch.setattr("src.api.routes_ingest._metadata_store", ready.store)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_password", "right horse")
    monkeypatch.setattr(settings, "emergency_account", True)
    emergency.forget()
    app = create_app()

    def browser(base=HERE):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base, follow_redirects=False)
    ready.browser = browser
    async with browser() as client:
        ready.client = client

        async def come_back(response, **changes):
            """The person signs in at the service and is sent back."""
            assert response.status_code == 302 and response.headers["location"].startswith(ADDRESS), response.headers.get("location")
            return await client.get("/admin/signed-in", params={**ready.there.sign_in(response.headers["location"]), **changes})
        ready.come_back = come_back
        yield ready


async def follow(client, path):
    """Where a browser ends up, without leaving Sauron."""
    for _ in range(10):
        response = await client.get(path)
        if response.status_code != 302 or not response.headers["location"].startswith("/"):
            return response
        path = response.headers["location"]
    raise AssertionError("a circle")


async def test_without_a_service_it_is_as_before(panel):
    await sso.change_service(panel.store, panel.id, state="off")
    page = await follow(panel.client, "/admin/documents")
    assert page.status_code == 200 and 'type="password"' in page.text and "Sign in with" not in page.text
    came = await panel.client.post("/admin/login", data={"username": "admin", "password": "right horse", "next": "/admin/documents"})
    assert (came.status_code, came.headers["location"]) == (302, "/admin/documents")
    assert (await panel.client.get("/admin/documents")).status_code == 200


async def test_the_form_with_the_password_says_where_it_comes_from(panel):
    """With "no-referrer", browsers send "Origin: null" with a form, and Sauron refuses that."""
    for page in ("/admin/login?choose=1", "/admin/emergency"):
        assert (await panel.client.get(page)).headers["referrer-policy"] == "same-origin", page


async def test_the_whole_way(panel):
    page = await follow(panel.client, "/admin/documents?q=a%20b")
    assert page.status_code == 200 and "Sign in with Keycloak" in page.text and 'type="password"' not in page.text
    assert 'href="/admin/emergency' in page.text
    way = re.search(r'href="(/admin/sign-in/[^"]+)"', page.text)[1].replace("&amp;", "&")
    came = await panel.come_back(await panel.client.get(way))
    assert (came.status_code, came.headers["location"]) == (302, "/admin/documents?q=a%20b")
    page = await panel.client.get("/admin/documents?q=a%20b")
    assert page.status_code == 200 and "dana@example.org" in page.text.split('class="who"')[1][:200]
    assert came.headers["cache-control"] == "no-store" and came.headers["referrer-policy"] == "same-origin"


async def test_cookies(panel, monkeypatch):
    begun = await panel.client.get(f"/admin/sign-in/{panel.id}")
    came = await panel.come_back(begun)
    for response in (begun, came):
        for cookie in response.headers.get_list("set-cookie"):
            assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower() and "Secure" in cookie, cookie
    session = next(c for c in came.headers.get_list("set-cookie") if c.startswith("sauron_session="))
    assert "Max-Age=3600" in session
    monkeypatch.setattr(settings, "control_panel_address", "http://sauron.example.org")
    async with panel.browser("http://sauron.example.org") as client:
        assert "Secure" not in (await client.get(f"/admin/sign-in/{panel.id}")).headers["set-cookie"]


async def test_after_an_hour_the_next_page_goes_past_the_service(panel, monkeypatch):
    await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    monkeypatch.setattr("src.sso.store.time.time", lambda real=sign_in.time.time: real() + 3700)
    assert (await panel.client.post("/admin/api/settings", headers={"Origin": HERE})).status_code == 401
    monkeypatch.undo()
    monkeypatch.setattr(settings, "control_panel_address", HERE)
    await sso.end_signed_in(panel.store, service_id=panel.id)
    monkeypatch.setattr(routes, "get_metadata_store", lambda: panel.store)
    begun = await follow(panel.client, "/admin/documents")
    assert begun.headers["location"].startswith(ADDRESS)


async def test_signing_out(panel):
    await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    page = await follow(panel.client, "/admin/logout")
    assert page.status_code == 200 and "Sign in with Keycloak" in page.text and "still be signed in" in page.text
    # It doesn't take the person straight back in.
    page = await follow(panel.client, "/admin/documents")
    assert page.status_code == 200 and "Sign in with Keycloak" in page.text


async def test_without_rights_a_page_says_so(panel):
    panel.there.person["groups"] = ["/wiki", '<b>"/canteen"</b>']
    came = await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    assert came.status_code == 403 and not [c for c in came.headers.get_list("set-cookie") if c.startswith("sauron_session=")]
    text = words(came.text)
    assert "dana@example.org" in text and "/wiki" in text and "&lt;b&gt;" in came.text and '<b>"/canteen"' not in came.text
    assert "control panel" in text and "administrator" in text
    page = await follow(panel.client, "/admin/documents")
    assert page.status_code == 200 and "Sign in with Keycloak" in page.text


@pytest.mark.parametrize("changes, expected", [({"groups": None}, "sent no groups"), ({"groups": None, "hasgroups": True}, "too many groups"), ({"groups": []}, "in no group")])
async def test_why_there_are_no_groups(panel, changes, expected):
    panel.there.person.update(changes)
    came = await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    assert came.status_code == 403 and expected in words(came.text), words(came.text)


async def test_opened_at_another_address(panel):
    async with panel.browser("http://10.0.0.5:8880") as client:
        moved = await client.get(f"/admin/sign-in/{panel.id}?next=/admin/documents")
        there = urlsplit(moved.headers["location"])
        assert (f"{there.scheme}://{there.netloc}", there.path) == (HERE, f"/admin/sign-in/{panel.id}")
        assert parse_qs(there.query) == {"next": ["/admin/documents"], "moved": ["1"]}
        # A proxy may show Sauron another address each time. It isn't sent in a circle.
        assert (await client.get(f"{there.path}?{there.query}")).headers["location"].startswith(ADDRESS)


async def test_the_service_is_down(panel):
    panel.there.down = True
    page = await panel.client.get(f"/admin/sign-in/{panel.id}")
    assert page.status_code == 503
    assert "Keycloak" in page.text and "can&#39;t be reached" in page.text and "/admin/emergency" in page.text


async def test_problems_are_said_and_dont_go_in_circles(panel):
    came = await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"), error="access_denied", error_description="<script>x</script>")
    assert came.status_code == 400 and "let you in" in came.text and "<script>x" not in came.text and "Sign in again" in came.text
    assert (await panel.client.get("/admin/signed-in")).status_code == 400
    assert (await panel.client.get("/admin/sign-in/99")).status_code == 404
    await sso.change_service(panel.store, panel.id, state="off")
    assert (await panel.client.get(f"/admin/sign-in/{panel.id}")).status_code == 404


async def test_a_page_of_another_site_cant_be_wished_for(panel):
    begun = await panel.client.get(f"/admin/sign-in/{panel.id}", params={"next": "//evil.example.org"})
    assert (await panel.come_back(begun)).headers["location"] == "/admin/"
    page = await panel.client.get("/admin/login", params={"next": 'https://evil.example.org/"><script>'})
    assert "evil.example.org" not in page.text


async def test_the_emergency_account(panel):
    page = await panel.client.get("/admin/emergency?next=/admin/documents")
    assert page.status_code == 200 and 'type="password"' in page.text and 'value="/admin/documents"' in page.text
    data = {"username": "admin", "password": "right horse", "next": "/admin/documents"}
    came = await panel.client.post("/admin/emergency", data=data)
    assert (came.status_code, came.headers["location"]) == (302, "/admin/documents")
    assert (await panel.client.get("/admin/documents")).status_code == 200
    assert [(e.who, e.what, e.kind) for e in await sso.events(panel.store)] == [("admin", "Signed in with the emergency account", "in")]


async def test_wrong_passwords(panel):
    wrong = {"username": "admin", "password": "wrong"}
    for _ in range(4):
        page = await panel.client.post("/admin/emergency", data=wrong)
        assert page.status_code == 401 and "Wrong user name or password" in page.text
    page = await panel.client.post("/admin/emergency", data=wrong)
    assert page.status_code == 429 and "30 seconds" in page.text and page.headers["retry-after"] == "30"
    page = await panel.client.post("/admin/emergency", data=wrong | {"password": "right horse"})
    assert page.status_code == 429 and "sauron_session" not in panel.client.cookies
    assert len(await sso.events(panel.store)) == 5  # The one that had to wait wasn't looked at.


async def test_the_emergency_account_is_off(panel, monkeypatch):
    monkeypatch.setattr(settings, "emergency_account", False)
    assert "emergency" not in (await panel.client.get("/admin/login")).text
    assert (await panel.client.get("/admin/emergency")).status_code == 404
    assert (await panel.client.post("/admin/emergency", data={"username": "admin", "password": "right horse"})).status_code == 404
    await sso.change_service(panel.store, panel.id, state="off")
    page = await panel.client.get("/admin/login")
    assert page.status_code == 200 and "python -m src.auth.emergency on" in page.text


async def test_the_page_comes_without_the_database(panel, monkeypatch):
    """Health checks look at it, and the emergency account is for days like this."""
    async def broken(*_):
        raise RuntimeError("no such table")
    monkeypatch.setattr(sso, "services", broken)
    page = await panel.client.get("/admin/login")
    assert page.status_code == 200 and 'type="password"' in page.text


async def test_rights_that_were_taken_away_count_at_once(panel):
    await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    group = next(g for g in await sso.company_groups(panel.store) if g.panel)
    await sso.map_group(panel.store, group.id, panel=False)
    assert (await panel.client.post("/admin/api/settings", headers={"Origin": HERE})).status_code == 401
    assert (await panel.client.get("/admin/documents")).status_code == 302


# Who did it

@pytest_asyncio.fixture
async def dana(panel):
    await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    panel.client.headers["Origin"] = HERE
    return panel


async def test_changes_are_recorded_with_the_name(dana, monkeypatch):
    submitted = []

    async def submit(store, **about):
        submitted.append(about["uploaded_by"])

    async def nothing(*_, **__):
        return None
    monkeypatch.setattr(routes.ingest_queue, "submit", submit)
    monkeypatch.setattr(routes.ingest_queue, "start_worker", nothing)
    for name in ("get_vector_store", "get_schema_registry"):
        monkeypatch.setattr(routes, name, lambda: None)
    assert (await dana.client.post("/admin/api/documents/upload", files={"files": ("a.txt", b"made up")})).status_code == 200
    assert submitted == ["dana@example.org"]

    deleted = []

    async def delete_document(store, vectors, registry, doc_id, who):
        deleted.append((doc_id, who))
    monkeypatch.setattr("src.datasets.removal.delete_document", delete_document)
    assert (await dana.client.delete("/admin/api/documents/d1")).status_code == 200
    assert deleted == [("d1", "dana@example.org")]


async def test_published_answers_name_the_person(dana, monkeypatch, tmp_path):
    from src.agent import profile_store
    monkeypatch.setattr(profile_store, "PROFILE_PATH", tmp_path / "profiles.sqlite3")
    book = (await dana.client.get("/admin/api/answer-profiles")).json()
    published = await dana.client.post("/admin/api/answer-profiles/general/publish", json={"expected_version": book["version"]})
    assert published.status_code == 200 and "dana@example.org" in published.text


async def test_the_emergency_account_is_recorded_as_before(panel):
    from starlette.requests import Request
    await panel.client.post("/admin/emergency", data={"username": "admin", "password": "right horse"})
    request = Request({"type": "http", "headers": [(b"cookie", f"sauron_session={panel.client.cookies['sauron_session']}".encode())]})
    request.state.person = await sign_in_routes.person_here(request)
    assert routes._who(request) == "admin"
