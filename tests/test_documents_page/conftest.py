import pytest_asyncio
from sqlalchemy import update

from src.config import settings
from src.db.metadata import MetadataStore
from src.db.models import Dataset

SECRET = "a-made-up-secret-for-tests-of-the-page"


@pytest_asyncio.fixture
async def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "figure_public_base_url", "https://chat.example.com/sauron")
    monkeypatch.setattr(settings, "figure_link_signing_secret", SECRET)
    store = MetadataStore(f"sqlite+aiosqlite:///{tmp_path}/meta.db")
    await store.init()
    store.guides = await store.add_dataset("Network guides", "guides", default_acl_groups=["network", "field"])

    async def change(dataset, **fields):
        async with store.session_factory() as db:
            await db.execute(update(Dataset).where(Dataset.id == dataset.id).values(**fields))
            await db.commit()
    store.change = change
    await change(store.guides, managing_groups=["network-owners"])
    yield store
    await store.engine.dispose()
