"""The script that fills the database of a new installation. It runs before Sauron itself."""
import json
from pathlib import Path

import pytest

from scripts import seed_categories
from src.auth import emergency
from src.config import settings
from src.db.metadata import MetadataStore


@pytest.fixture(autouse=True)
def new_installation(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{tmp_path}/meta.db")
    monkeypatch.setattr(settings, "admin_password", "password123")


@pytest.mark.asyncio
async def test_the_password_is_made_at_the_very_first_start(caplog):
    await seed_categories.main()
    made = json.loads(Path("data/settings.json").read_text())["admin_password"]
    assert made == settings.admin_password != "password123" and made in caplog.text
    store = MetadataStore()  # Sauron itself, afterwards
    await store.init()
    assert emergency.first_password(store) is None and settings.admin_password == made
    assert len(await store.list_categories()) > 10
    assert await store.list_acl_groups(active_only=False) == [] and not any(c.acl_groups for c in await store.list_categories())
    await store.engine.dispose()
