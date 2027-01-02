"""Tests for ACL groups, personas, and playground group resolution."""
import pytest
import pytest_asyncio

from src.datasets.groups import EXAMPLE_GROUPS, EXAMPLE_PEOPLE
from src.db.metadata import MetadataStore


@pytest_asyncio.fixture
async def store():
    s = MetadataStore("sqlite+aiosqlite:///:memory:")
    await s.init()
    for group in EXAMPLE_GROUPS:
        await s.add_acl_group(**group)
    for person in EXAMPLE_PEOPLE:
        await s.add_persona(**person)
    yield s


@pytest.mark.asyncio
async def test_a_new_installation_has_no_groups_and_no_test_persons():
    """Groups that belong to nobody would only be in the way, and names from elsewhere could match them by chance."""
    new = MetadataStore("sqlite+aiosqlite:///:memory:")
    await new.init()
    assert await new.list_acl_groups(active_only=False) == [] and await new.list_personas(active_only=False) == []


@pytest.mark.asyncio
async def test_update_acl_group(store):
    await store.update_acl_group("finance", display_name="Finance Team", description="Budget folks")
    g = await store.get_acl_group("finance")
    assert g.display_name == "Finance Team"
    assert g.description == "Budget folks"


@pytest.mark.asyncio
async def test_deactivate_acl_group(store):
    await store.set_acl_group_active("finance", False)
    active = await store.list_acl_groups(active_only=True)
    assert "finance" not in {g.name for g in active}
    all_groups = await store.list_acl_groups(active_only=False)
    assert "finance" in {g.name for g in all_groups}


@pytest.mark.asyncio
async def test_persona_crud(store):
    p = await store.add_persona(
        name="rita",
        display_name="Rita (Clinical)",
        role="Nurse",
        groups=["clinical", "medical"],
    )
    assert p is not None
    assert p.name == "rita"
    await store.update_persona("rita", groups=["clinical", "medical", "hipaa"])
    p2 = await store.get_persona("rita")
    assert "hipaa" in p2.groups
    await store.delete_persona("rita")
    assert await store.get_persona("rita") is None


@pytest.mark.asyncio
async def test_resolve_play_user_groups_persona(store):
    groups = await store.resolve_play_user_groups("mike")
    assert "finance" in groups
    assert "executives" in groups


@pytest.mark.asyncio
async def test_resolve_play_user_groups_custom(store):
    groups = await store.resolve_play_user_groups("clinical, medical")
    assert groups == ["clinical", "medical"]


@pytest.mark.asyncio
async def test_resolve_play_user_groups_all(store):
    assert await store.resolve_play_user_groups("") == ["ALL"]
    assert await store.resolve_play_user_groups("ALL") == ["ALL"]


@pytest.mark.asyncio
async def test_uncovered_document_groups(store):
    # Remove clinical from all personas so it becomes uncovered
    for p in await store.list_personas(active_only=False):
        new_groups = [g for g in (p.groups or []) if g != "clinical"]
        await store.update_persona(p.name, groups=new_groups)
    await store.add_document(
        doc_id="d1",
        filename="c.pdf",
        doc_type="pdf",
        acl_groups=["clinical"],
        chunk_count=1,
        uploaded_by="admin",
    )
    uncovered = await store.uncovered_document_groups()
    assert "clinical" in uncovered


@pytest.mark.asyncio
async def test_test_persons_read_an_open_dataset_too(store):
    assert await store.resolve_play_user_groups("clinical, @everyone") == ["clinical"]
    await store.add_dataset("Products", "products", default_acl_groups=["@everyone"])
    assert await store.resolve_play_user_groups("clinical") == ["clinical", "@everyone"]
    assert (await store.resolve_play_user_groups("mike"))[-1] == "@everyone"
