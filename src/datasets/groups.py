"""The groups of Sauron: what uses each of them, and the examples that Sauron once came with."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import delete, select, update

from src.datasets.everyone import OPEN
from src.db.models import AclGroup, Category, CompanyGroup, Dataset, DocumentRecord, Persona, RegisteredSchema, UploadRecord, WebConnector
from src.sso.groups import EVERYONE, short

# New installations of older versions got these groups and test persons, and their categories gave some of the groups.
EXAMPLE_GROUPS = [
    {"name": "it_support", "display_name": "IT Support", "description": "IT help desk and support staff"},
    {"name": "devops", "display_name": "DevOps", "description": "DevOps and infrastructure team"},
    {"name": "cybersecurity", "display_name": "Cybersecurity", "description": "Information security team"},
    {"name": "engineering", "display_name": "Engineering", "description": "Software and systems engineering"},
    {"name": "finance", "display_name": "Finance", "description": "Finance and budget team"},
    {"name": "executives", "display_name": "Executives", "description": "Leadership and executives"},
    {"name": "compliance", "display_name": "Compliance", "description": "Compliance and regulatory"},
    {"name": "contracts", "display_name": "Contracts", "description": "Contracts and procurement"},
    {"name": "clinical", "display_name": "Clinical", "description": "Clinical and medical staff"},
    {"name": "medical", "display_name": "Medical", "description": "Medical systems and support"},
    {"name": "biomedical", "display_name": "Biomedical", "description": "Biomedical device engineering"},
]
EXAMPLE_PEOPLE = [
    {"name": "mike", "display_name": "Mike (Finance, Executives)", "role": "Finance Manager", "groups": ["finance", "executives"], "sort_order": 10},
    {"name": "bob", "display_name": "Bob (IT Support, DevOps)", "role": "IT Support Engineer", "groups": ["it_support", "devops"], "sort_order": 20},
    {"name": "sarah", "display_name": "Sarah (Engineering)", "role": "Software Engineer", "groups": ["engineering"], "sort_order": 30},
    {"name": "carol", "display_name": "Carol (Contracts, Executives)", "role": "Contracts Manager", "groups": ["contracts", "executives"], "sort_order": 40},
    {"name": "alice", "display_name": "Alice (All Groups)", "role": "Compliance Officer", "groups": [g["name"] for g in EXAMPLE_GROUPS], "sort_order": 50},
    {"name": "dave", "display_name": "Dave (Engineering Intern)", "role": "Intern (limited access)", "groups": ["engineering"], "sort_order": 60},
]
EXAMPLE_CATEGORIES = {name: set(groups.split()) for name, groups in {
    "it_sops": "it_support devops", "it_policies": "it_support cybersecurity executives", "it_runbooks": "it_support devops",
    "network_docs": "it_support devops cybersecurity", "system_architecture": "it_support devops engineering", "change_management": "it_support devops executives",
    "clinical_systems": "it_support clinical medical", "medical_sops": "it_support clinical medical", "hipaa_compliance": "cybersecurity compliance medical executives",
    "medical_devices": "it_support medical biomedical", "dha_directives": "executives compliance", "contracts": "contracts executives",
    "training": "it_support medical engineering", "meeting_notes": "it_support engineering executives", "after_action": "it_support engineering executives",
    "budget_finance": "finance executives", "continuity_planning": "it_support executives cybersecurity", "security_management": "cybersecurity executives"}.items()}


class InUse(ValueError):
    """Something still uses the group, so it can't be deleted."""


def listed(names) -> str:
    names = list(names)
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]])) if names else ""


@dataclass
class Use:
    """What has a group. Datasets are those that it may read and those that it manages."""
    documents: int = 0
    tables: int = 0
    uploads: int = 0
    datasets: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    connectors: list[str] = field(default_factory=list)
    company_groups: list[str] = field(default_factory=list)
    people: list[str] = field(default_factory=list)  # test persons

    def __bool__(self) -> bool:
        return bool(self.said)

    @property
    def said(self) -> str:
        def counted(number, one, many):
            return f"{number} {one if number == 1 else many}" if number else ""

        def named(names, one, many):
            return f"the {one if len(names) == 1 else many} {listed(names)}" if names else ""
        return listed(filter(None, [
            # The tables of a document have its groups, so they only matter if they are all there is.
            counted(self.documents, "document", "documents") or counted(self.tables, "table", "tables"),
            counted(self.uploads, "upload that isn't ready", "uploads that aren't ready"), named(self.datasets, "dataset", "datasets"),
            named(self.categories, "category", "categories"), named(self.connectors, "connector", "connectors"),
            named(self.company_groups, "company group", "company groups"), named(self.people, "test person", "test persons")]))


async def _usage(db, without_examples: bool = False) -> dict[str, Use]:
    used: dict[str, Use] = defaultdict(Use)
    for kind, column in (("documents", DocumentRecord.acl_groups), ("tables", RegisteredSchema.acl_groups), ("uploads", UploadRecord.acl_groups)):
        for groups in await db.scalars(select(column)):
            for name in set(groups or []):
                setattr(used[name], kind, getattr(used[name], kind) + 1)

    def note(kind, shown, *groups):
        for name in {name for some in groups for name in some or []}:
            getattr(used[name], kind).append(shown)
    for row in await db.execute(select(Dataset.name, Dataset.default_acl_groups, Dataset.managing_groups).order_by(Dataset.name)):
        note("datasets", row.name, row.default_acl_groups, row.managing_groups)
    for row in await db.execute(select(Category.name, Category.acl_groups).order_by(Category.name)):
        if not (without_examples and _as_it_came(row.name, row.acl_groups)):
            note("categories", row.name, row.acl_groups)
    for row in await db.execute(select(WebConnector.name, WebConnector.acl_groups).order_by(WebConnector.name)):
        note("connectors", row.name, row.acl_groups)
    for row in await db.execute(select(CompanyGroup.label, CompanyGroup.value, CompanyGroup.gives).order_by(CompanyGroup.value)):
        note("company_groups", row.label or short(row.value), row.gives)
    examples = {person["name"] for person in EXAMPLE_PEOPLE}
    for row in await db.execute(select(Persona.name, Persona.display_name, Persona.groups).order_by(Persona.sort_order, Persona.name)):
        if not (without_examples and row.name in examples):
            note("people", row.display_name or row.name, row.groups)
    for everybody in (EVERYONE, OPEN):
        used.pop(everybody, None)
    return dict(used)


async def usage(store) -> dict[str, Use]:
    """What has each group. Also has names that aren't in the list of groups."""
    async with store.session_factory() as db:
        return await _usage(db)


async def remove(store, group_id: int) -> str | None:
    """Delete a group that nothing uses, and say its name. Raises InUse."""
    async with store.session_factory() as db:
        group = await db.get(AclGroup, group_id)
        if group is None:
            return None
        if use := (await _usage(db)).get(group.name):
            raise InUse(use.said)
        await db.delete(group)
        await db.commit()
        return group.name


# The examples

@dataclass(frozen=True)
class Examples:
    """Example groups that nothing real uses, and the other examples that have them."""
    groups: list[str]
    people: list[str]  # test persons that would have no group left
    less: list[str]  # test persons that keep others
    categories: list[str]


def _as_it_came(category: str, groups) -> bool:
    return bool(groups) and EXAMPLE_CATEGORIES.get(category) == set(groups)


async def _examples(db, only=None) -> tuple[Examples, list, list]:
    used = await _usage(db, without_examples=True)
    came = {(g["name"], g["display_name"], g["description"]) for g in EXAMPLE_GROUPS}
    groups = [g.name for g in await db.scalars(select(AclGroup).order_by(AclGroup.name))
              if (g.name, g.display_name, g.description) in came and g.name not in used and (only is None or g.name in only)]
    names = {person["name"] for person in EXAMPLE_PEOPLE}
    people = [p for p in await db.scalars(select(Persona).order_by(Persona.sort_order)) if p.name in names and set(p.groups or []) & set(groups)]
    categories = [c for c in await db.scalars(select(Category).order_by(Category.name)) if _as_it_came(c.name, c.acl_groups) and set(c.acl_groups) & set(groups)]
    gone = [p for p in people if set(p.groups) <= set(groups)]
    return Examples(groups, [p.display_name or p.name for p in gone], [p.display_name or p.name for p in people if p not in gone],
                    [c.name for c in categories]), people, categories


async def examples(store) -> Examples:
    async with store.session_factory() as db:
        return (await _examples(db))[0]


async def remove_examples(store, names) -> Examples:
    """Remove those of these groups that are still examples nothing uses, from the test persons and categories too."""
    async with store.session_factory() as db:
        found, people, categories = await _examples(db, set(names))
        for person in people:
            left = [name for name in person.groups if name not in found.groups]
            await db.execute(update(Persona).where(Persona.id == person.id).values(groups=left) if left else delete(Persona).where(Persona.id == person.id))
        for category in categories:
            await db.execute(update(Category).where(Category.id == category.id).values(acl_groups=[n for n in category.acl_groups if n not in found.groups]))
        await db.execute(delete(AclGroup).where(AclGroup.name.in_(found.groups)))
        await db.commit()
        return found
