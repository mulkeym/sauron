"""Datasets that are open to everyone.

Such a dataset has a reader group that nobody can be given and everybody has. Unlike ``ALL``, it opens nothing else.
"""
from __future__ import annotations

OPEN = "@everyone"


def is_open(dataset) -> bool:
    return OPEN in (dataset.default_acl_groups or [])


async def with_open(store, groups) -> list[str]:
    """The groups of a person, and the one that everybody has while there is an open dataset."""
    groups = [g for g in groups if g != OPEN]
    return [*groups, OPEN] if any(is_open(d) for d in await store.list_datasets(active_only=True)) else groups
