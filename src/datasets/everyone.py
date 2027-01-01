"""Datasets that are open to everyone.

Such a dataset has a reader group that nobody can be given and everybody has. Unlike ``ALL``, it opens nothing else.
Only a dataset has it, and the documents that follow their dataset. So it is taken out of whatever people type, other
programs say, or a document keeps for itself.
"""
from __future__ import annotations

OPEN = "@everyone"
REFUSED = f'"{OPEN}" can\'t be chosen as a group. To let everyone read a dataset, open it on its own page.'


def is_open(dataset) -> bool:
    return OPEN in (dataset.default_acl_groups or [])


def without_open(groups) -> list[str]:
    return [g for g in groups or [] if g != OPEN]


def meant(groups) -> bool:
    """Whether somebody tries to give it by hand."""
    return any(g.strip().casefold() == OPEN for g in groups or [])


def named(groups) -> list[str]:
    """The groups as people read them."""
    return [*without_open(groups), *(["everyone"] if OPEN in (groups or []) else [])]


async def with_open(store, groups) -> list[str]:
    """The groups of a person, and the one that everybody has while there is an open dataset."""
    groups = without_open(groups)
    return [*groups, OPEN] if any(is_open(d) for d in await store.list_datasets(active_only=True)) else groups
