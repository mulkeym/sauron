"""Where chat widgets are, and what their pages allow a browser to do."""
import pytest

from src.admin import settings_catalog as catalog
from src.config import Settings, _load_persisted_settings, settings
from src.sso import sessions, sign_in
from src.sso.oidc import Problem
from src.sso.sessions import CHAT, WIDGETS
from src.widgets import address


def test_its_own_address_wins_over_the_public_one(monkeypatch):
    monkeypatch.setattr(settings, "figure_public_base_url", "https://sauron.example.org/docs/")
    monkeypatch.setattr(settings, "widgets_address", "")
    assert address.address() == "https://sauron.example.org/docs/widgets"
    monkeypatch.setattr(settings, "widgets_address", "https://chat.example.org")
    assert address.address() == "https://chat.example.org/widgets"
    monkeypatch.setattr(settings, "widgets_address", "")
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    assert address.address() == ""


@pytest.mark.parametrize("wrong", ["chat.example.org", "ftp://chat.example.org", "https://chat.example.org/?a=1", "https://me:pw@chat.example.org", "https://a b"])
def test_only_an_address_can_be_saved(wrong):
    with pytest.raises(ValueError):
        Settings(widgets_address=wrong)


@pytest.mark.parametrize("name, environment, saved", [
    ("widgets_address", "https://from-environment.example.org", "https://typed.example.org"), ("trusted_proxies", "10.1.0.0/16", "192.0.2.7")])
def test_the_control_panel_wins_over_the_environment(monkeypatch, tmp_path, name, environment, saved):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "data/settings.json")
    monkeypatch.setenv(name.upper(), environment)
    before = settings.model_dump()
    try:
        setattr(settings, name, getattr(Settings(), name))
        assert getattr(settings, name) == environment

        def save(value):
            values = catalog.prepare_update({name: value})
            catalog.persist_settings(values)
            catalog.apply_live(values)
            return getattr(settings, name), getattr(_load_persisted_settings(Settings()), name)
        assert save(saved) == (saved, saved)
        assert save("") == (environment, environment), "Emptied, it follows the environment again"
        monkeypatch.setenv(name.upper(), "  ")
        assert getattr(Settings(), name) == ""
    finally:
        for key, value in before.items():
            setattr(settings, key, value)


def test_trusted_proxies_are_addresses_and_networks():
    assert Settings(trusted_proxies=" 10.1.0.1,10.2.0.0/16\n2001:db8::/32 ").trusted_proxies == "10.1.0.1, 10.2.0.0/16, 2001:db8::/32"
    assert Settings(trusted_proxies="10.2.3.4/16").trusted_proxies == "10.2.0.0/16"
    with pytest.raises(ValueError, match="proxy.example.org"):
        Settings(trusted_proxies="10.1.0.1, proxy.example.org")
    for everybody in ("0.0.0.0/0", "::/0"):  # Then visitors could claim any address.
        with pytest.raises(ValueError, match="every address there is"):
            Settings(trusted_proxies=f"10.1.0.1, {everybody}")


def test_the_limits_can_be_changed():
    fields = {item["name"]: item for item in catalog.settings_catalog()["Chat widgets"]}
    assert list(fields) == ["widgets_address", "trusted_proxies", "widget_longest_question", "widget_longest_line"]
    assert (fields["widget_longest_question"]["minimum"], fields["widget_longest_question"]["maximum"]) == (100, 100_000)
    assert (Settings().widget_longest_question, Settings().widget_longest_line) == (4000, 20)


def test_only_listed_sites_can_show_the_chat():
    policy = address.policy(["https://wiki.example.org", "https://*.intranet.example.org"])
    assert "frame-ancestors https://wiki.example.org https://*.intranet.example.org" in policy
    assert "default-src 'none'" in policy and "unsafe" not in policy
    assert address.policy([]).endswith("frame-ancestors 'none'")


@pytest.mark.asyncio
async def test_every_answer_is_private_unless_it_says_otherwise():
    async def headers(own):
        sent = []

        async def send(message):
            sent.append(message)
        await address.private(send)({"type": "http.response.start", "status": 200, "headers": own})
        return {k.decode(): v.decode() for k, v in sent[0]["headers"]}
    plain = await headers([])
    assert plain["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in plain["content-security-policy"] and plain["cache-control"] == "no-store"
    page = await headers([(b"Content-Security-Policy", b"frame-ancestors https://wiki.example.org"), (b"cache-control", b"no-cache")])
    assert "x-frame-options" not in page, "It would overrule the sites for older browsers"
    assert page["cache-control"] == "no-cache" and page["x-content-type-options"] == "nosniff"


def test_a_check_is_known_for_ten_minutes(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(address.time, "time", lambda: now[0])
    key = address.new_check()
    assert address.checks(key) and not address.checks("x" * len(key)) and not address.checks("")
    now[0] += 601
    assert not address.checks(key)


# The place where people come back to after a sign-in

def test_the_return_address(ready, monkeypatch):  # noqa: F811
    assert sign_in.return_address(WIDGETS) == "https://chat.example.org/sauron/widgets/signed-in"
    monkeypatch.setattr(settings, "widgets_address", "https://ask.example.org")
    assert sign_in.return_address(WIDGETS) == "https://ask.example.org/widgets/signed-in"
    monkeypatch.setattr(settings, "widgets_address", "")
    monkeypatch.setattr(settings, "figure_public_base_url", "")
    with pytest.raises(Problem, match="address of chat widgets"):
        sign_in.return_address(WIDGETS)


@pytest.mark.parametrize("text, kept", [("field-guides-2", "field-guides-2"), ("../admin", ""), ("a/b", ""), ("https://elsewhere.example", ""), ("", ""), ("A" * 200, "")])
def test_only_a_widget_can_be_next(text, kept):
    assert sign_in.safe_next(WIDGETS, text) == kept


@pytest.mark.asyncio
async def test_a_sign_in_gives_a_code_that_becomes_a_session_once(ready):  # noqa: F811
    came = await ready.go(WIDGETS, next="guides")
    assert (came.kind, came.next) == ("in", "guides")
    assert await sessions.person(ready.store, CHAT, came.token) is None, "The code itself is no session"
    session = await sessions.exchange(ready.store, came.token)
    person = await sessions.person(ready.store, CHAT, session)
    assert (person.name, person.groups) == ("dana@example.org", ["network"]) and 3590 < person.expires_at - sessions.time.time() <= 3600
    assert await sessions.exchange(ready.store, came.token) is None and await sessions.exchange(ready.store, session) is None
    assert await sessions.person(ready.store, WIDGETS, came.token) is None


@pytest.mark.asyncio
async def test_a_code_lasts_two_minutes_and_other_sessions_are_no_codes(ready, monkeypatch):  # noqa: F811
    came, documents = await ready.go(WIDGETS), await ready.go("documents")
    assert await sessions.exchange(ready.store, documents.token) is None
    assert await sessions.exchange(ready.store, "x" * 43) is None and await sessions.exchange(ready.store, "") is None
    now = sessions.time.time()
    monkeypatch.setattr(sessions.time, "time", lambda: now + 121)
    assert await sessions.exchange(ready.store, came.token) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("sent, state", [(["/wiki"], "ok"), (None, "missing")])
async def test_people_without_groups_get_in_and_it_is_known_why(ready, sent, state):  # noqa: F811
    if sent is None:
        ready.there.person.pop("groups")
    else:
        ready.there.person["groups"] = sent
    came = await ready.go(WIDGETS)
    assert came.kind == "in"
    person = await sessions.person(ready.store, CHAT, await sessions.exchange(ready.store, came.token))
    assert person.groups == [] and person.state == state and list(person.company_groups) == (sent or [])
