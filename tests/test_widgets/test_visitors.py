"""Which network address a visitor has, and what a widget without sign-in lets them do."""
from types import SimpleNamespace

import pytest

from src.config import settings
from src.widgets import visitors
from tests.test_widgets.test_routes import ask


def seen(peer, *forwarded, trusted="", monkeypatch=None):
    monkeypatch.setattr(settings, "trusted_proxies", trusted)
    from starlette.datastructures import Headers
    headers = Headers(raw=[(b"x-forwarded-for", f.encode()) for f in forwarded])
    return visitors.address_of(SimpleNamespace(client=SimpleNamespace(host=peer) if peer else None, headers=headers))


PROXIES = "10.1.0.0/24, 2001:db8:1::/64"


@pytest.mark.parametrize("peer, forwarded, trusted, address", [
    ("203.0.113.5", (), "", "203.0.113.5"),
    ("203.0.113.5", ("198.51.100.1",), "", "203.0.113.5"),  # somebody's own claim
    ("203.0.113.5", ("198.51.100.1",), PROXIES, "203.0.113.5"),
    ("10.1.0.2", ("198.51.100.1",), PROXIES, "198.51.100.1"),
    ("10.1.0.2", ("10.20.0.9, 198.51.100.1",), PROXIES, "198.51.100.1"),  # a forged entry in front
    ("10.1.0.2", ("10.20.0.9", "198.51.100.1, 10.1.0.3"), PROXIES, "198.51.100.1"),  # two proxies, two lines
    ("10.1.0.2", ("10.1.0.3",), PROXIES, "10.1.0.3"), ("10.1.0.2", (), PROXIES, "10.1.0.2"),
    ("::ffff:10.1.0.2", ("::ffff:198.51.100.1",), PROXIES, "198.51.100.1"),
    ("2001:db8:1::2", ("2001:db8:9::7",), PROXIES, "2001:db8:9::7"),
    ("10.1.0.2", ("198.51.100.1:50123",), PROXIES, "198.51.100.1"), ("10.1.0.2", ("[2001:db8:9::7]:50123",), PROXIES, "2001:db8:9::7"),
    ("10.1.0.2", ("198.51.100.1, unknown",), PROXIES, ""), ("10.1.0.2", ("198.51.100.1, ",), PROXIES, ""),
    (None, (), "", ""), ("testclient", (), "", "")])
def test_only_listed_proxies_are_believed(monkeypatch, peer, forwarded, trusted, address):
    assert seen(peer, *forwarded, trusted=trusted, monkeypatch=monkeypatch) == address


def test_inside():
    assert visitors.inside("10.20.3.4", ["192.0.2.1", "10.20.0.0/16"]) and visitors.inside("2001:db8::9", ["2001:db8::/32"])
    assert not visitors.inside("10.21.0.1", ["10.20.0.0/16"]) and not visitors.inside("10.20.0.1", ["2001:db8::/32"])
    assert not visitors.inside("", ["10.20.0.0/16"]) and not visitors.inside("10.20.0.1", [])


@pytest.mark.asyncio
async def test_only_from_its_networks(desk):
    await desk.widget(who="anyone", datasets=[desk.products.id], networks="10.20.0.0/16")
    outside = desk.browser(**{"X-Forwarded-For": "10.20.0.9"})
    page = await outside.get("field-help")
    assert page.status_code == 403 and "certain networks" in page.text and "data-widget" not in page.text and "x-frame-options" not in page.headers
    for response in (await outside.get("field-help/look"), await outside.get("field-help/me"), await ask(desk, client=outside)):
        assert response.status_code == 403 and response.json()["kind"] == "elsewhere"
    assert not desk.query.calls
    inside = desk.browser("10.20.7.7")
    assert (await inside.get("field-help")).status_code == 200 and (await inside.get("field-help/look")).status_code == 200
    assert (await inside.get("field-help/me")).json()["name"] == ""
    assert (await ask(desk, client=inside)).status_code == 200


@pytest.mark.asyncio
async def test_a_visitor_has_only_what_is_open(desk):
    widget = await desk.widget(who="anyone", datasets=[desk.products.id], from_where="anywhere")
    assert (await ask(desk, headers=await desk.session("/network"))).status_code == 200, "A sign-in elsewhere changes nothing"
    call = desk.query.calls[0]
    assert (call["user_groups"], call["dataset_ids"]) == (["@everyone"], widget.datasets)


@pytest.mark.asyncio
async def test_a_dataset_that_was_closed_isnt_searched_any_more(desk):
    from sqlalchemy import text
    await desk.widget(who="anyone", datasets=[desk.products.id], from_where="anywhere")
    async with desk.store.engine.begin() as db:
        for table, column in (("datasets", "default_acl_groups"), ("documents", "acl_groups")):
            await db.execute(text(f"""UPDATE {table} SET {column} = '["security"]'"""))
    came = await ask(desk)
    assert came.status_code == 403 and came.json()["kind"] == "no_access" and "note" not in came.json() and not desk.query.calls


@pytest.mark.asyncio
async def test_a_tab_and_its_address_are_a_person(desk):
    await desk.widget(who="anyone", datasets=[desk.products.id], from_where="anywhere", per_person=1, per_day=4)
    one, other = desk.browser("192.0.2.1"), desk.browser("192.0.2.2")
    assert (await ask(desk, client=one, tab="a" * 20)).status_code == 200
    assert (await ask(desk, client=one, tab="a" * 20)).status_code == 429
    assert (await ask(desk, client=one, tab="b" * 20)).status_code == 200
    assert (await ask(desk, client=other, tab="a" * 20)).status_code == 200
    assert (await ask(desk, client=other, tab="x" * 5000)).status_code == 200
    assert (await ask(desk, client=other, tab="c" * 20)).json()["text"] == "People have asked as many questions here as one day allows."


@pytest.mark.asyncio
@pytest.mark.parametrize("said", ["*", "192.0.2.1, 0.0.0.0/0"])
async def test_a_server_that_believes_every_proxy_knows_no_addresses(desk, monkeypatch, said):
    """Uvicorn then takes whatever the visitor writes into the header, and Sauron can't tell any more."""
    widget = await desk.widget(who="anyone", datasets=[desk.products.id], networks="10.20.0.0/16")
    forged = desk.browser("10.20.0.5", **{"X-Forwarded-For": "10.20.0.5"})
    assert (await forged.get(f"{widget.slug}/look")).status_code == 200
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", said)
    assert (await forged.get(f"{widget.slug}/look")).status_code == 403
    assert (await desk.browser("10.20.0.5").get(f"{widget.slug}/look")).status_code == 200, "Without the header it is the real one"
    from src.widgets import address
    assert (await forged.get("check", params={"key": address.new_check()})).json() == {"sauron": True, "you": "", "proxy": "", "believes_all": True}
