# tests/conftest.py
import asyncio
import os
import tempfile

import pytest

_folder = tempfile.TemporaryDirectory(prefix="sauron-tests-")

# Override settings for tests before any imports
os.environ["JWT_SECRET_KEY"] = "test-secret-key"
os.environ["API_KEYS"] = "test-key-1,test-key-2"
os.environ["QDRANT_HOST"] = "localhost"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_folder.name}/metadata.db"

# data/settings.json can override Settings() after construction; pin test keys.
from src.config import settings  # noqa: E402

settings.api_keys = os.environ["API_KEYS"]
settings.jwt_secret_key = os.environ["JWT_SECRET_KEY"]


@pytest.fixture(scope="session", autouse=True)
def an_empty_database():
    """For tests without a database of their own. The real Sauron prepares it when it starts."""
    from src.db.metadata import MetadataStore

    async def prepare():
        store = MetadataStore()
        await store.init()
        await store.engine.dispose()
    asyncio.run(prepare())


@pytest.fixture(autouse=True)
def no_waiting_between_model_retries(monkeypatch):
    monkeypatch.setattr("src.generation.llm_client.RETRY_DELAYS", (0, 0, 0))


@pytest.fixture(autouse=True)
def a_signed_in_administrator(monkeypatch):
    """The session tests.panel.TOKEN always counts. Others are looked up like in the real Sauron."""
    from src.admin import sign_in_routes
    from tests.panel import ADMINISTRATOR, TOKEN
    real = sign_in_routes.person_here

    async def person_here(connection):
        return ADMINISTRATOR if connection.cookies.get(sign_in_routes.SESSION) == TOKEN else await real(connection)
    monkeypatch.setattr(sign_in_routes, "person_here", person_here)
