"""What can be saved as a widget, and when one can be switched on."""
import pytest
import pytest_asyncio

from src.config import settings
from src.datasets.everyone import OPEN
from src.sso import store as sso
from src.widgets import store as widgets
from src.widgets.store import BLANK, Wrong, networks, sites, text_on

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def form(ready):  # noqa: F811
    from types import SimpleNamespace
    guides = await ready.store.add_dataset("Guides", "guides", default_acl_groups=["network"])
    products = await ready.store.add_dataset("Products", "products", default_acl_groups=["network", OPEN])
    good = {**BLANK, "name": "Field help", "datasets": [guides.id], "sites": "https://portal.example.org"}

    async def save(id=None, **changes):
        return await widgets.save(ready.store, "ana", id, {**good, **changes})

    async def wrong(id=None, **changes):
        with pytest.raises(Wrong) as problem:
            await save(id, **changes)
        return problem.value.field, str(problem.value)
    return SimpleNamespace(store=ready.store, service=ready.id, guides=guides, products=products, save=save, wrong=wrong, good=good)


async def log(form):
    return [e.what for e in await sso.events(form.store) if e.kind == "change"]


async def test_a_new_widget_starts_closed_and_off(form):
    widget = await widgets.save(form.store, "ana", None, {**BLANK, "name": "Help"})
    assert (widget.title, widget.greeting) == ("Ask a question", "I answer from our documents and show where it says so.")
    assert (widget.who, widget.from_where, widget.per_person, widget.per_day, widget.at_once) == ("signed", "listed", 30, 1000, 2)
    assert (widget.color, widget.picture, widget.corner, widget.theme, widget.on) == ("#0b6477", "bubble", "right", "device", False)
    assert widget.datasets == [] and widget.sites == [] and widget.networks == []


async def test_its_address_comes_from_its_first_name(form):
    first = await form.save(name="Field help: Größe & more!")
    assert first.slug == "field-help-grosse-more"
    assert (await form.save(first.id, name="Renamed")).slug == first.slug, "Pasted code keeps working"
    assert [(await form.save(name=name)).slug for name in ("Help", "Help", "help", "Static", "check", "Signed-in", "質問")] == [
        "help", "help-2", "help-3", "static-2", "check-2", "signed-in-2", "chat"]
    assert (await widgets.by_slug(form.store, "help-2")).name == "Help" and await widgets.by_slug(form.store, "nothing") is None


async def test_what_is_saved_comes_back(form):
    widget = await form.save(questions=" How do I start? \n\nWhich ports? ", per_person="12", per_day=40, at_once="3", color="#24483A", picture="eye", corner="left", theme="dark",
                             networks="10.20.0.0/16", greeting="  Hello\nthere ")
    again = await widgets.get(form.store, widget.id)
    assert (again.questions, again.per_person, again.per_day, again.at_once) == (["How do I start?", "Which ports?"], 12, 40, 3)
    assert (again.color, again.picture, again.corner, again.theme, again.networks, again.greeting) == ("#24483a", "eye", "left", "dark", ["10.20.0.0/16"], "Hello\nthere")
    assert [w.id for w in await widgets.all_of(form.store)] == [widget.id]


@pytest.mark.parametrize("field, value, word", [
    ("name", " ", "name"), ("title", "", "title"), ("name", "x" * 101, "100"), ("greeting", "x" * 1001, "1000"), ("questions", "a\nb\nc\nd", "three"),
    ("per_person", "0", "1"), ("per_person", "many", "number"), ("per_day", "-3", "1"), ("at_once", "1.5", "whole"), ("color", "red", "color"), ("color", "#12345g", "color"),
    ("picture", "cat", ""), ("corner", "top", ""), ("theme", "pink", ""), ("who", "ALL", ""), ("from_where", "x", ""), ("datasets", [999], "dataset"), ("datasets", ["x"], "dataset"),
    ("sites", "portal.example.org", "portal.example.org"), ("networks", "office", "office")])
async def test_a_mistake_is_named_at_its_field(form, field, value, word):
    where, text = await form.wrong(**{field: value})
    assert where == field and word in text
    assert await widgets.all_of(form.store) == []


async def test_sites():
    assert sites("https://Portal.Example.org/start/page?x=1\n\n http://localhost:3000/ \nhttps://*.sites.example.org\nhttps://portal.example.org") == [
        "https://portal.example.org", "http://localhost:3000", "https://*.sites.example.org"]
    assert sites("https://[2001:db8::1]:8443/x") == ["https://[2001:db8::1]:8443"]
    assert sites("https://größe.example.org") == ["https://xn--gre-6ka8i.example.org"]


@pytest.mark.parametrize("line", ["*", "https://*", "https:", "javascript:alert(1)", "data:text/html,x", "https://a b.example.org", "https://a.example.org; script-src *", "https://a.example.org,https://b.example.org",
                                  "https://a.example.org'", "https://a*.example.org", "https://user@a.example.org", "https://a.example.org:99999", "https://a.example.org:x", "'self'", "https://", "https://-"])
async def test_other_lines_are_no_sites(line):
    with pytest.raises(Wrong) as problem:
        sites("https://good.example.org\n" + line)
    assert problem.value.field == "sites" and (line.strip() in str(problem.value))


async def test_networks():
    assert networks("10.20.0.0/16\n192.0.2.7, 2001:db8::/32 10.1.2.3/24 10.20.0.0/16") == ["10.20.0.0/16", "192.0.2.7", "2001:db8::/32", "10.1.2.0/24"]
    assert networks("::ffff:192.0.2.7") == ["192.0.2.7"]
    for everything in ("0.0.0.0/0", "::/0"):
        with pytest.raises(Wrong, match="From anywhere"):
            networks(everything)


async def test_the_text_on_a_color_can_be_read():
    assert [text_on(c) for c in ("#0b6477", "#ffffff", "#ffcc00", "#000000", "#24483a")] == ["#ffffff", "#0b0b0b", "#0b0b0b", "#ffffff", "#ffffff"]


# Switching on

async def test_on_and_off(form):
    widget = await form.save()
    assert (await widgets.switch(form.store, "ana", widget.id, True)).on
    assert (await form.save(widget.id, title="New")).on, "Saving leaves it on"
    assert not (await widgets.switch(form.store, "ana", widget.id, False)).on


@pytest.mark.parametrize("changes, field", [({"datasets": []}, "datasets"), ({"sites": ""}, "sites"), ({"who": "anyone", "from_where": "listed", "networks": "", "datasets": "open"}, "networks")])
async def test_what_has_to_be_there_first(form, changes, field):
    if changes.get("datasets") == "open":
        changes = {**changes, "datasets": [form.products.id]}
    widget = await form.save(**changes)
    with pytest.raises(Wrong) as problem:
        await widgets.switch(form.store, "ana", widget.id, True)
    assert problem.value.field == field and not (await widgets.get(form.store, widget.id)).on
    running = await form.save()
    await widgets.switch(form.store, "ana", running.id, True)
    assert (await form.wrong(running.id, **changes))[0] == field, "One that is on can't be saved like that either"


async def test_it_needs_an_address_and_a_way_to_sign_in(form, monkeypatch):
    widget = await form.save()
    await sso.change_service(form.store, form.service, state="off")
    with pytest.raises(Wrong, match="Single sign-on") as problem:
        await widgets.switch(form.store, "ana", widget.id, True)
    assert problem.value.field == "who"
    await sso.change_service(form.store, form.service, state="on")
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    with pytest.raises(Wrong, match="address") as problem:
        await widgets.switch(form.store, "ana", widget.id, True)
    assert problem.value.field == "address"


async def test_without_sign_in_only_open_datasets_can_be_chosen(form):
    field, text = await form.wrong(who="anyone", datasets=[form.products.id, form.guides.id], networks="10.0.0.0/8")
    assert field == "datasets" and "Guides" in text and "Products" not in text
    widget = await form.save(who="anyone", datasets=[form.products.id], networks="10.0.0.0/8")
    assert (await widgets.switch(form.store, "ana", widget.id, True)).on
    anywhere = await form.save(who="anyone", datasets=[form.products.id], from_where="anywhere")
    assert (await widgets.switch(form.store, "ana", anywhere.id, True)).on


async def test_a_dataset_that_is_off_doesnt_count(form):
    from sqlalchemy import text
    widget = await form.save()
    async with form.store.engine.begin() as db:
        await db.execute(text("UPDATE datasets SET active = 0 WHERE name = 'Guides'"))
    with pytest.raises(Wrong) as problem:
        await widgets.switch(form.store, "ana", widget.id, True)
    assert problem.value.field == "datasets"


# The audit log

async def test_changes_are_in_the_audit_log(form):
    widget = await form.save()
    await widgets.switch(form.store, "ana", widget.id, True)
    await form.save(widget.id)
    await form.save(widget.id, title="Other", datasets=[form.guides.id, form.products.id], sites="https://a.example.org")
    await widgets.remove(form.store, "ana", widget.id)
    said = (await log(form))[::-1]
    assert said == ['Added the widget "Field help"', 'Switched the widget "Field help" on',
                    'Changed the widget "Field help": datasets (Guides, Products), sites (https://a.example.org), title', 'Deleted the widget "Field help"']
    assert await widgets.get(form.store, widget.id) is None and await widgets.by_slug(form.store, widget.slug) is None


async def test_one_that_is_gone_cant_be_changed(form):
    for change in (form.save(77), widgets.switch(form.store, "ana", 77, True), widgets.remove(form.store, "ana", 77)):
        with pytest.raises(LookupError):
            await change
