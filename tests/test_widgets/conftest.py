"""A Sauron with a made-up sign-in service, two datasets and a widget for one of them."""
import html
import json
import re
from types import SimpleNamespace

import httpx
import pytest_asyncio

from src.config import settings
from src.datasets.everyone import OPEN
from src.db.models import DocumentRecord
from tests.test_sso.conftest import ready, store  # noqa: F401

PAGE = "https://chat.example.org/sauron/widgets"


def data_of(page: str) -> dict:
    """What the page of a chat tells its script."""
    return json.loads(html.unescape(re.search(r'data-widget="([^"]*)"', page)[1]))


@pytest_asyncio.fixture
async def desk(ready, monkeypatch):  # noqa: F811
    from src.main import create_app
    from src.sso import sessions
    from src.widgets import answers, limits, store as widgets
    from tests.test_widgets.test_answers import Query
    store = ready.store
    for module in ("src.api.routes_ingest", "src.widgets.routes", "src.widgets.sign_in_routes", "src.widgets.answers", "src.admin.routes"):
        monkeypatch.setattr(module + ".get_metadata_store", lambda: store)
    for name in ("get_vector_store", "get_schema_registry"):
        monkeypatch.setattr(answers, name, lambda: None)
    monkeypatch.setattr(answers, "agent_query_streamed", query := Query())
    guides = await store.add_dataset("Guides", "guides", default_acl_groups=["network"])
    secrets = await store.add_dataset("Secrets", "secrets", default_acl_groups=["security"])
    products = await store.add_dataset("Products", "products", default_acl_groups=["security", OPEN])
    async with store.session_factory() as db:
        for dataset, name in ((guides, "guide"), (secrets, "plan"), (products, "manual")):
            db.add(DocumentRecord(doc_id=name, filename=name + ".pdf", doc_type="pdf", acl_groups=list(dataset.default_acl_groups), dataset_id=dataset.id, chunk_count=1))
        await db.commit()

    async def widget(on=True, **changes):
        made = await widgets.save(store, "ana", None, {**widgets.BLANK, "name": "Field help", "datasets": [guides.id], "sites": "https://portal.example.org", **changes})
        return await widgets.switch(store, "ana", made.id, True) if on else made

    async def session(*groups, **more):
        code = await sessions.start(store, sessions.WIDGETS, **{"name": "dana@example.org", "service_id": ready.id, "subject": "p", "company_groups": list(groups or ("/network",)),
                                                               "seconds": 60, **more})
        return {"X-Sauron-Chat": await sessions.exchange(store, code)}
    app = create_app()
    monkeypatch.setattr(settings, "trusted_proxies", "")

    def browser(address="192.0.2.50", **headers):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(address, 40000), root_path="/sauron"), base_url=PAGE + "/",
                                 headers={"Origin": "https://chat.example.org", **headers})
    yield SimpleNamespace(store=store, ready=ready, app=app, query=query, guides=guides, secrets=secrets, products=products, widget=widget, widgets=widgets, session=session,
                          browser=browser, client=browser())
    limits._lines.clear()
