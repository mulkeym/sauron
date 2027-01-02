"""The pages of the control panel for chat widgets."""
import html
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import pytest_asyncio

from src.admin import routes
from src.admin import settings_catalog as catalog
from src.config import FOLLOW_ENVIRONMENT, settings
from src.db.models import QueryActivity
from src.sso import store as sso
from tests.panel import TOKEN
from tests.test_sso.conftest import ready, store  # noqa: F401
from tests.test_widgets.conftest import desk  # noqa: F401

pytestmark = pytest.mark.asyncio
HERE, PAGE, API = "https://sauron.example.org", "/admin/widgets", "/admin/api/widgets"


def words(page):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split()).replace(" ,", ",")


@pytest_asyncio.fixture
async def panel(desk, monkeypatch, tmp_path):  # noqa: F811
    before = settings.model_dump()
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "data/settings.json")
    for name in FOLLOW_ENVIRONMENT:
        monkeypatch.delenv(name.upper(), raising=False)
    monkeypatch.setattr(routes, "get_metadata_store", lambda: desk.store)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=desk.app), base_url=HERE, headers={"Origin": HERE}, cookies={"sauron_session": TOKEN}) as client:
        desk.panel = client

        async def page(path=""):
            reply = await client.get(PAGE + path)
            assert reply.status_code == 200, (path, reply.status_code, reply.headers.get("location"))
            return reply.text
        desk.page = page

        async def send(path="", **fields):
            form = {"name": "Field help", "title": "Ask a question", "greeting": "Hello", "questions": "", "datasets": [str(desk.guides.id)], "who": "signed", "from_where": "listed", "networks": "",
                    "sites": "https://portal.example.org", "per_person": "30", "per_day": "1000", "at_once": "2", "color": "#0b6477", "picture": "bubble", "corner": "right", "theme": "device"}
            return await client.post(API + path, data=form | fields)
        desk.send = send
        yield desk
    for name, value in before.items():
        setattr(settings, name, value)


async def asked(desk, slug, days=1, **more):  # noqa: F811
    async with desk.store.session_factory() as db:
        db.add(row := QueryActivity(source="widget", tool=slug, username="Visitor", query_text="Which port?", result="answered", duration_seconds=3.0,
                                    created_at=datetime.now(timezone.utc) - timedelta(days=days), **more))
        await db.commit()
        return row.id


# The list

async def test_the_list(panel):
    empty = words(await panel.page())
    assert "A widget puts a chat with Sauron on another website. Each one searches only the datasets you choose." in empty and "No widgets yet" in empty
    widget = await panel.widget(sites="https://portal.example.org\nhttps://example.sharepoint.com")
    await panel.widget(on=False, name="Products", who="anyone", datasets=[panel.products.id], networks="10.20.0.0/16")
    await panel.widget(name="Open", who="anyone", datasets=[panel.products.id], from_where="anywhere")
    for days in (1, 2, 6, 8):
        await asked(panel, widget.slug, days)
    page = await panel.page()
    rows = [words(row) for row in re.findall(r"<tr>.*?</tr>", page, re.S)]
    assert rows[1:] == ["Field help Guides People who sign in portal.example.org example.sharepoint.com 3 On", "Open Products Anyone online portal.example.org 0 On",
                        "Products Products Anyone in your networks portal.example.org 0 Off"]
    assert f'href="{PAGE}/{widget.id}"' in page and re.search(r'href="/admin/widgets" aria-current="page"', page)


# The address

async def test_the_address_can_be_set_and_emptied(panel):
    page = await panel.page()
    assert "https://chat.example.org/sauron" in page and "WIDGETS_ADDRESS" in page and "https://chat.example.org/sauron/widgets/signed-in" in page
    came = await panel.panel.post(API + "/address", data={"address": " https://chat.example.net/ "})
    assert came.status_code == 303 and came.headers["location"] == PAGE + "?saved=1#address" and settings.widgets_address == "https://chat.example.net"
    page = await panel.page("?saved=1")
    assert 'value="https://chat.example.net"' in page and "Saved." in page and "https://chat.example.net/widgets/signed-in" in page
    await panel.panel.post(API + "/address", data={"address": "https://chat.example.net/help/widgets/"})
    assert settings.widgets_address == "https://chat.example.net/help"
    await panel.panel.post(API + "/address", data={"address": ""})
    assert settings.widgets_address == "" and settings.figure_public_base_url == "https://chat.example.org/sauron"
    wrong = await panel.panel.post(API + "/address", data={"address": "chat.example.net"})
    assert wrong.status_code == 422 and "Begin the address with http" in words(wrong.text) and 'value="chat.example.net"' in wrong.text and 'aria-current="page"' in wrong.text
    back = await panel.panel.get(API + "/address")
    assert back.status_code == 303 and back.headers["location"] == PAGE


async def test_an_address_without_encryption_and_none_at_all(panel, monkeypatch):
    note = "This address isn't encrypted (http). Websites with https can't show widgets from it."
    assert re.search(r'id="plain"[^>]* hidden', await panel.page())
    await panel.panel.post(API + "/address", data={"address": "http://sauron.example.net:8880"})
    page = await panel.page()
    assert note in words(page) and not re.search(r'id="plain"[^>]* hidden', page)
    await panel.panel.post(API + "/address", data={"address": ""})
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    page = words(await panel.page())
    assert "Widgets need an address" in page and "signed-in" not in page
    widget = await panel.widget(on=False)
    page = await panel.page(f"/{widget.id}")
    assert "chat.js" not in page and "<iframe src=" not in html.unescape(page) and "Enter the address for widgets first" in words(page)


async def test_what_the_environment_says_is_named(panel, monkeypatch):
    monkeypatch.setenv("WIDGETS_ADDRESS", "https://from.example.org")
    assert "Sauron was started with https://from.example.org" in words(await panel.page())
    await panel.panel.post(API + "/address", data={"address": "https://mine.example.org"})
    assert settings.widgets_address == "https://mine.example.org"
    await panel.panel.post(API + "/address", data={"address": ""})
    assert settings.widgets_address == "https://from.example.org"


async def test_the_key_for_a_check_works_before_an_address_is_saved(panel, monkeypatch):
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    key = (await panel.panel.post(API + "/check")).json()["key"]
    came = await panel.client.get("check", params={"key": key})
    assert came.status_code == 200 and came.json()["sauron"] is True


# One widget

async def test_a_new_widget(panel):
    page = await panel.page("/new")
    assert 'value="Ask a question"' in page and "I answer from our documents and show where it says so." in page and "chat.js" not in page
    assert re.search(r'name="who" value="signed" checked', page) and re.search(r'name="from_where" value="listed" checked', page)
    came = await panel.send(name="Branch help")
    widget = (await panel.widgets.all_of(panel.store))[0]
    assert came.status_code == 303 and came.headers["location"] == f"{PAGE}/{widget.id}?done=added" and (widget.slug, widget.on) == ("branch-help", False)
    page = await panel.page(f"/{widget.id}?done=added")
    assert "Nobody can use it while it is off." in words(page)
    code = [html.unescape(re.sub(r"<[^>]+>", "", c)) for c in re.findall(r"<pre><code>(.*?)</code></pre>", page, re.S)]
    assert code == ['<script src="https://chat.example.org/sauron/widgets/chat.js" data-widget="branch-help" async></script>',
                    '<iframe src="https://chat.example.org/sauron/widgets/branch-help" title="Ask a question" width="400" height="640"></iframe>']
    assert [html.unescape(c) for c in re.findall(r'data-copy="([^"]*)"', page)] == code


async def test_everything_typed_is_saved_and_shown(panel):
    widget = await panel.widget(on=False)
    typed = {"name": 'A "b" <i>', "title": "Help <b>", "greeting": "One\nTwo", "questions": "Q1?\nQ2?", "datasets": [str(panel.guides.id), str(panel.secrets.id)], "sites": "https://a.example.org\nhttps://b.example.org",
             "per_person": "5", "per_day": "60", "at_once": "3", "color": "#24483a", "picture": "eye", "corner": "left", "theme": "dark"}
    came = await panel.send(f"/{widget.id}", **typed)
    assert came.status_code == 303 and came.headers["location"] == f"{PAGE}/{widget.id}?done=saved"
    saved = await panel.widgets.get(panel.store, widget.id)
    assert (saved.name, saved.questions, saved.datasets, saved.sites, saved.at_once, saved.corner) == (typed["name"], ["Q1?", "Q2?"], [panel.guides.id, panel.secrets.id], ["https://a.example.org", "https://b.example.org"], 3, "left")
    page = await panel.page(f"/{widget.id}?done=saved")
    assert "<i>" not in re.sub(r"<i></i>", "", page) and "Help <b>" not in page and "Saved." in page
    assert re.search(r'name="corner" value="left" checked', page) and re.search(r'value="dark" selected', page) and 'value="#24483a"' in page and "Q1?\nQ2?" in page
    assert len(re.findall(r'name="datasets" value="\d+" checked', page)) == 2
    frame = html.unescape(re.findall(r'data-copy="([^"]*)"', page)[1])
    assert 'title="Help &lt;b&gt;"' in frame, "It is HTML that somebody pastes, so the title is text there"


@pytest.mark.parametrize("field, value, text", [("sites", "https://ok.example.org\nnonsense", "“nonsense” can't be used as a site"), ("per_day", "none", "Enter a whole number from 1"),
                                                ("name", " ", "Enter a name."), ("color", "red", "Enter a color"), ("questions", "1\n2\n3\n4", "up to three questions"), ("networks", "10.0.0.0/99", "is no network")])
async def test_a_mistake_keeps_what_was_typed(panel, field, value, text):
    widget = await panel.widget()
    for path in ("", f"/{widget.id}"):
        came = await panel.send(path, greeting="Just typed", **{field: value})
        page = came.text
        assert came.status_code == 422 and "Just typed" in page and text in words(page) and 'aria-current="page"' in page, path
        assert re.search(rf'id="{field}"[^>]*aria-invalid="true"', page)
        assert html.escape(value.split("\n")[-1]) in page
    assert (await panel.widgets.get(panel.store, widget.id)).greeting != "Just typed" and len(await panel.widgets.all_of(panel.store)) == 1
    assert (await panel.panel.get(f"{API}/{widget.id}")).headers["location"] == f"{PAGE}/{widget.id}"


async def test_switching_on_saves_and_says_what_is_missing(panel):
    widget = await panel.widget(on=False, sites="")
    came = await panel.send(f"/{widget.id}", switch="on", sites="", greeting="Typed before switching on")
    assert came.status_code == 422 and "Enter at least one site that may show it." in words(came.text)
    saved = await panel.widgets.get(panel.store, widget.id)
    assert not saved.on and saved.greeting == "Typed before switching on" and "Your changes are saved, but the widget is still off." in words(came.text)
    came = await panel.send(f"/{widget.id}", switch="on")
    assert came.headers["location"] == f"{PAGE}/{widget.id}?done=on" and (await panel.widgets.get(panel.store, widget.id)).on
    came = await panel.panel.post(f"{API}/{widget.id}/off")
    assert came.headers["location"] == f"{PAGE}/{widget.id}?done=off" and not (await panel.widgets.get(panel.store, widget.id)).on


async def test_a_new_one_that_cant_be_switched_on_is_there_once(panel):
    came = await panel.send(switch="on", sites="")
    widget, = await panel.widgets.all_of(panel.store)
    assert came.status_code == 422 and f'action="{API}/{widget.id}"' in came.text


async def test_deleting_asks_first(panel):
    widget = await panel.widget()
    page = await panel.page(f"/{widget.id}")
    assert "Websites with its code then show no chat" in html.unescape(re.search(r'data-sure="([^"]*Delete[^"]*)"', page)[1])
    came = await panel.panel.post(f"{API}/{widget.id}/delete")
    assert came.headers["location"] == PAGE + "?done=deleted" and not await panel.widgets.all_of(panel.store)
    for way in (panel.panel.get(f"{PAGE}/{widget.id}"), panel.send(f"/{widget.id}"), panel.panel.post(f"{API}/{widget.id}/off"), panel.panel.post(f"{API}/{widget.id}/delete")):
        assert (await way).headers["location"] == PAGE + "?done=gone"
    assert "doesn't exist any more" in words(await panel.page("?done=gone"))


async def test_changes_are_in_the_audit_log_with_the_person(panel):
    await panel.send(name="Branch help")
    event = (await sso.events(panel.store))[0]
    assert event.what == 'Added the widget "Branch help"' and event.who == "admin"


async def test_what_each_choice_means(panel):
    page = await panel.page("/new")
    seen = words(page)
    for text in ("With Keycloak, as set under Single sign-on", "Nobody has to sign in. Only datasets that are open to everyone can be searched.", "The code on a website is public, so others can open the chat directly too.",
                 "Anyone online can then ask questions and read the answers. Use it only for documents that you would also publish.", "1 file, not open without sign-in", "1 file, open to everyone"):
        assert text in seen, text
    service, = await sso.services(panel.store)
    await sso.change_service(panel.store, service.id, state="off")
    assert "Nobody can sign in yet" in words(await panel.page("/new"))


# The preview

async def test_the_preview_is_the_real_chat(panel):
    page = await panel.panel.get(PAGE + "/preview")
    assert page.status_code == 200 and "data-preview" in page.text and "frame-ancestors 'self'" in page.headers["content-security-policy"] and "x-frame-options" not in page.headers
    for name in re.findall(r'(?:src|href)="(/admin/widgets/preview/static/[^"]+)"', page.text):
        assert (await panel.panel.get(name)).status_code == 200, name
    assert (await panel.panel.get(PAGE + "/preview/static/page.html")).status_code == 404


async def test_only_for_administrators(panel):
    widget = await panel.widget()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=panel.app), base_url=HERE, headers={"Origin": HERE}) as nobody:
        for path in ("", "/new", f"/{widget.id}", "/preview"):
            assert (await nobody.get(PAGE + path)).status_code == 302
        for path in ("", "/address", "/check", f"/{widget.id}", f"/{widget.id}/off", f"/{widget.id}/delete"):
            assert (await nobody.post(API + path)).status_code == 401
    assert len(await panel.widgets.all_of(panel.store)) == 1


# Where a question came from

async def test_questions_name_their_widget(panel):
    widget = await panel.widget()
    number = await asked(panel, widget.slug)
    page = (await panel.panel.get("/admin/questions?from=widget")).text
    assert "Which port?" in page and re.search(r'<option value="widget" selected>Chat widgets', page)
    details = "/admin/api/questions/" + str(number)
    assert "Visitor, in the chat widget Field help" in words((await panel.panel.get(details)).text)
    await panel.widgets.remove(panel.store, "ana", widget.id)
    assert "Visitor, in the chat widget field-help" in words((await panel.panel.get(details)).text)
