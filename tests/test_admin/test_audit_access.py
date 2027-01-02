"""Sign-ins and changes of access in the audit log."""
import asyncio

import pytest
from sqlalchemy import text

from src.admin import settings_catalog as catalog
from src.audit import activity
from src.config import settings
from src.sso import store as sso
from tests.test_admin.test_dataset_page import words
from tests.test_admin.test_sign_in import HERE, dana, panel  # noqa: F401
from tests.test_sso.conftest import ready, store  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def own_settings(monkeypatch, tmp_path):
    before = settings.model_dump()
    monkeypatch.setattr(catalog, "SETTINGS_PATH", tmp_path / "data/settings.json")
    yield
    for name, value in before.items():
        setattr(settings, name, value)


async def test_sign_ins_are_listed(panel):  # noqa: F811
    panel.there.person["groups"] = ["/wiki"]
    panel.there.person["email"] = "<i>sam</i>"
    await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    await panel.client.post("/admin/emergency", data={"username": "admin", "password": "wrong"})
    await panel.client.post("/admin/emergency", data={"username": "admin", "password": "right horse"})
    page = (await panel.client.get("/admin/audit")).text
    text = words(page.split("Sign-ins and access")[1].split("Changes to files")[0])
    assert "Signed in with the emergency account" in text and "Wrong password for the emergency account, from 127.0.0.1" in text
    assert "&lt;i&gt;sam&lt;/i&gt;" in page and "<i>sam" not in page and "no group opens the control panel" in text
    assert text.index("Signed in with the emergency") < text.index("Wrong password") < text.index("sam")


async def test_nothing_yet(panel):  # noqa: F811
    from tests.panel import sign_in
    sign_in(panel.client)
    assert "Nobody has signed in since Sauron keeps this record" in words((await panel.client.get("/admin/audit")).text)


async def test_changes_of_access_settings_are_recorded_without_their_values(dana):  # noqa: F811
    saved = await dana.client.post("/admin/api/settings", data={"admin_password": "a new made-up one", "session_minutes": "30", "chunk_size": str(settings.chunk_size)})
    assert saved.status_code == 200
    what = [e.what for e in await sso.events(dana.store) if e.kind == "change"]
    assert sorted(what) == ["Changed the password of the emergency account", "Changed “Check a person again after (minutes)” from 60 to 30"]
    assert "made-up one" not in (await dana.client.get("/admin/audit")).text


async def test_nobody_locks_everyone_out(panel):  # noqa: F811
    data = {"emergency_account": "false"}
    await panel.client.post("/admin/emergency", data={"username": "admin", "password": "right horse"})
    panel.client.headers["Origin"] = HERE
    # Not with the account itself: nobody knows yet whether the other way works.
    refused = await panel.client.post("/admin/api/settings", data=data)
    assert refused.status_code == 422 and "company account" in refused.text and settings.emergency_account
    await panel.come_back(await panel.client.get(f"/admin/sign-in/{panel.id}"))
    assert (await panel.client.post("/admin/api/settings", data=data)).status_code == 200 and not settings.emergency_account
    assert [e.what for e in await sso.events(panel.store)][0] == "Changed “Emergency account” from on to off"
    assert (await panel.client.get("/admin/")).status_code == 200


async def test_old_events_are_deleted(panel, monkeypatch):  # noqa: F811
    await sso.record(panel.store, "dana", "Signed in long ago", "in")
    await sso.record(panel.store, "dana", "Signed in now", "in")
    async with panel.store.engine.begin() as db:
        await db.execute(text("UPDATE access_events SET at = '2020-01-01 00:00:00.000000' WHERE what LIKE '%long ago'"))

    async def once():
        with pytest.raises(asyncio.CancelledError):
            await activity.forget_old_questions(panel.store)

    async def stop(_):
        raise asyncio.CancelledError
    monkeypatch.setattr(activity.asyncio, "sleep", stop)
    monkeypatch.setattr(settings, "access_log_days", 0)
    await once()
    assert len(await sso.events(panel.store)) == 2
    monkeypatch.setattr(settings, "access_log_days", 365)
    await once()
    assert [e.what for e in await sso.events(panel.store)] == ["Signed in now"]


async def test_a_password_that_everybody_knows_is_pointed_out(dana, monkeypatch):  # noqa: F811
    assert "one that everybody can read" not in words((await dana.client.get("/admin/")).text)
    monkeypatch.setattr(settings, "admin_password", "password123")
    page = await dana.client.get("/admin/")
    assert "one that everybody can read" in words(page.text) and "/admin/settings/sign-on#emergency" in page.text
    monkeypatch.setattr(settings, "emergency_account", False)
    assert "one that everybody can read" not in words((await dana.client.get("/admin/")).text)
