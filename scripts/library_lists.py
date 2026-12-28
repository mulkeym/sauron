#!/usr/bin/env python3
"""Read the lists of exact library versions that the image is built from."""
from __future__ import annotations

import re
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def _entries(path) -> list[str]:
    """The list's entries, without comments, each joined to one line."""
    text = re.sub(r"\\\r?\n", " ", Path(path).read_text(encoding="utf-8"))
    lines = (re.sub(r"(^|\s)#.*", "", line).strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("-")]


def read_list(path) -> dict[str, str]:
    """Library name to exact version. Every entry needs a version and a checksum."""
    versions = {}
    for entry in _entries(path):
        match = re.match(r"([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s;*]+)(?=\s|$)", entry)
        if not match or "--hash=sha256:" not in entry:
            raise ValueError(f"{path}: no exact version with a checksum: {entry[:80]}")
        versions[canonicalize_name(match[1])] = match[2]
    return versions


def wanted_libraries(path) -> list[Requirement]:
    """What a hand-written list asks for, with its limits."""
    return [Requirement(entry) for entry in _entries(path)]
