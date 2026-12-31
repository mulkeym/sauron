"""Sessions: how long they last, and what ends them."""
import stat
import time
from pathlib import Path

import pytest
from sqlalchemy import text

from src.config import settings
from src.db.metadata import MetadataStore
from src.sso import sessions, store as sso
from src.sso.sessions import DOCUMENTS, EMERGENCY, PANEL


async def begin(ready, place=PANEL, groups=("/network", "/admins"), service=None, seconds=3600):
    return await sessions.start(ready.store, place, name="dana@example.org", service_id=ready.id if service is None else service, subject="p-1",
                                company_groups=list(groups), seconds=seconds)


@pytest.mark.asyncio
async def test_a_session_knows_the_person_and_their_rights(ready):
    person = await sessions.person(ready.store, PANEL, await begin(ready))
    assert (person.name, person.service_id, person.subject, person.groups, person.panel) == ("dana@example.org", ready.id, "p-1", ["network"], True)
    assert 3590 < person.expires_at - time.time() <= 3600


@pytest.mark.asyncio
async def test_a_session_survives_a_restart(ready, tmp_path):
    token = await begin(ready)
    again = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/meta.db")
    assert (await sessions.person(again, PANEL, token)).name == "dana@example.org"
    await again.engine.dispose()


@pytest.mark.asyncio
async def test_the_token_isnt_kept(ready):
    import hashlib
    token = await begin(ready)
    async with ready.store.engine.begin() as db:
        kept = str((await db.execute(text("SELECT * FROM signed_in"))).all())
    assert token not in kept and hashlib.sha256(token.encode()).hexdigest() not in kept
    key = Path("data/session.key")
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    key.unlink()
    assert await sessions.person(ready.store, PANEL, token) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "x", "y" * 43, "../" * 20, "a" * 100_000])
async def test_made_up_tokens_are_nobody(ready, token):
    assert await sessions.person(ready.store, PANEL, token) is None


@pytest.mark.asyncio
async def test_a_session_counts_for_one_place(ready):
    token = await begin(ready, DOCUMENTS)
    assert await sessions.person(ready.store, PANEL, token) is None
    assert (await sessions.person(ready.store, DOCUMENTS, token)).groups == ["network"]


@pytest.mark.asyncio
async def test_what_ends_it(ready):
    token, over = await begin(ready), await begin(ready, seconds=-1)
    assert await sessions.person(ready.store, PANEL, over) is None
    group = next(g for g in await sso.company_groups(ready.store) if g.value == "/admins")
    await sso.map_group(ready.store, group.id, panel=False)
    assert not (await sessions.person(ready.store, PANEL, token)).panel
    await sso.map_group(ready.store, group.id, panel=True)
    assert (await sessions.person(ready.store, PANEL, token)).panel
    await sso.change_service(ready.store, ready.id, state="off")
    assert await sessions.person(ready.store, PANEL, token) is None
    await sso.change_service(ready.store, ready.id, state="on")
    await sessions.end(ready.store, PANEL, token)
    assert await sessions.person(ready.store, PANEL, token) is None
    token = await begin(ready)
    await sso.remove_service(ready.store, ready.id)
    assert await sessions.person(ready.store, PANEL, token) is None


@pytest.mark.asyncio
async def test_the_emergency_account(ready, monkeypatch):
    monkeypatch.setattr(settings, "emergency_account", True)
    token = await begin(ready, groups=(), service=EMERGENCY)
    person = await sessions.person(ready.store, PANEL, token)
    assert person.panel and person.groups == [] and person.service_id == EMERGENCY
    assert await sessions.person(ready.store, DOCUMENTS, await begin(ready, DOCUMENTS, groups=(), service=EMERGENCY)) is None
    monkeypatch.setattr(settings, "emergency_account", False)
    assert await sessions.person(ready.store, PANEL, token) is None
