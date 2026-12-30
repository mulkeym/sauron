"""The page where nothing is in front of Sauron, and where something else is than on the test server."""
import re
from pathlib import Path

import httpx
import pytest

from src.config import settings
from src.documents_page import links
from src.main import create_app
from tests.test_documents_page.test_routes import OWNER, desk  # noqa: F401

pytestmark = pytest.mark.asyncio
PLAIN = "http://sauron.example.org:8880"


def browser(address, origin=None):
    """A browser that talks to Sauron itself."""
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url=address + "/my-documents/",
                             headers={"Origin": origin or address})


async def test_everything_works_on_saurons_own_address_and_port(desk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "figure_public_base_url", PLAIN)
    await desk.file()
    url, me = await links.new_link(desk.store, "ana", OWNER), browser(PLAIN)
    assert url.startswith(PLAIN + "/my-documents/open/")
    first = await me.get(url)
    assert first.status_code == 200 and 'href="/my-documents/static/page.css"' in first.text
    opened = await me.post(url)
    assert opened.status_code == 303 and opened.headers["location"] == PLAIN + "/my-documents/"
    cookie = opened.headers["set-cookie"].lower()
    assert "path=/my-documents;" in cookie + ";" and "secure" not in cookie, "a browser keeps no secure cookie from http"
    assert "My documents" in (await me.get("")).text and (await me.get("static/page.js")).status_code == 200
    rows = f"api/datasets/{desk.guides.id}/files"
    assert [f["name"] for f in (await me.get(rows)).json()] == ["Guide.pdf"]
    sent = await me.post(rows, files={"file": ("file", b"%PDF-1.7 new", "application/pdf")}, headers={"X-File-Name": "New.pdf"})
    assert sent.status_code == 201
    assert (await me.get("api/files/guide/original")).status_code == 200
    assert (await me.post("api/files/guide/delete")).status_code == 200


@pytest.mark.parametrize("address, origin", [
    ("http://sauron.example.org:80", "http://sauron.example.org"), ("https://sauron.example.org:443", "https://sauron.example.org"),
    ("https://Sauron.Example.org/docs", "https://sauron.example.org"), ("http://[2001:DB8::10]:8880", "http://[2001:db8::10]:8880")])
async def test_an_address_may_be_written_another_way_than_browsers_do(desk, monkeypatch, address, origin):  # noqa: F811
    monkeypatch.setattr(settings, "figure_public_base_url", address)
    token = (await links.new_link(desk.store, "ana", OWNER)).rsplit("/", 1)[1]
    assert (await browser(origin).post("open/" + token)).status_code == 303


async def test_a_wrong_address_is_explained_and_the_link_still_works(desk, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "figure_public_base_url", PLAIN)
    url = await links.new_link(desk.store, "ana", OWNER)
    for origin in ("https://sauron.example.org", "https://<b>x", "null"):
        refused = await browser(PLAIN, origin).post(url)
        assert refused.status_code == 403 and "text/html" in refused.headers["content-type"] and not refused.cookies
        assert PLAIN in refused.text and "Settings" in refused.text and "<b>x" not in refused.text
        assert (origin in refused.text) == (origin == "https://sauron.example.org")
    assert (await browser(PLAIN).post(url)).status_code == 303


async def test_idle_connections_outlast_those_of_browsers_and_proxies():
    """Chrome keeps one for 300 seconds. A POST on a connection that Sauron just closed is lost: browsers don't repeat it."""
    command = re.findall(r"^CMD \[(.+)\]$", (Path(__file__).parents[2] / "Dockerfile").read_text(), re.M)[-1]
    seconds = re.search(r'"--timeout-keep-alive", "(\d+)"', command)
    assert seconds and int(seconds[1]) > 300
