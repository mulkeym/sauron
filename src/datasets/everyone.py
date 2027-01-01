"""Datasets that are open to everyone.

Such a dataset has a reader group that nobody can be given and everybody has. Unlike ``ALL``, it opens nothing else.
"""
from __future__ import annotations

OPEN = "@everyone"


def is_open(dataset) -> bool:
    return OPEN in (dataset.default_acl_groups or [])
