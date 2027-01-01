"""Who may read a dataset, and who may change its files.

Reading groups get answers from a dataset. A person manages it if they are in one of its
managing groups and in one of its reading groups. The programming interface, the chat and
the page "My documents" all ask here. The administrator's site doesn't: it may do everything.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.datasets.everyone import without_open


def _shared(theirs, groups) -> bool:
    return "ALL" in groups or bool(set(theirs or []) & set(groups))


def sees(doc, groups) -> bool:
    """Whether a document is shared with one of these groups. Its dataset may still be off."""
    return _shared(doc.acl_groups, groups)


def reads(dataset, groups) -> bool:
    return bool(dataset.active) and _shared(dataset.default_acl_groups, groups)


def manages(dataset, groups) -> bool:
    return reads(dataset, groups) and _shared(without_open(dataset.managing_groups), groups)


@dataclass
class Managed:
    datasets: list
    reader_missing: bool  # in a managing group of a dataset that none of their groups can read


async def managed(store, groups) -> Managed:
    """The datasets a person manages. Those they can't read are never named to them."""
    datasets = await store.list_datasets(active_only=True)
    return Managed([d for d in datasets if manages(d, groups)],
                   any(not reads(d, groups) and set(d.managing_groups or []) & set(groups) for d in datasets))
