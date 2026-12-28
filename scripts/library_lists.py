#!/usr/bin/env python3
"""Read and compare the lists of exact library versions that the image is built from.

    library_lists.py check LIST...    does this Python hold exactly these libraries?
    library_lists.py changes OLD NEW  what changed between two lists?
"""
from __future__ import annotations

import importlib.metadata
import re
import sys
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


def differences(expected: dict[str, str], found: dict[str, str]) -> list[str]:
    """One line for each library whose version differs, with "none" for a missing side."""
    return [f"{name}: {expected.get(name, 'none')} -> {found.get(name, 'none')}"
            for name in sorted({*expected, *found}) if expected.get(name) != found.get(name)]


def installed() -> dict[str, str]:
    return {canonicalize_name(d.metadata["Name"]): d.version for d in importlib.metadata.distributions()}


def main(args: list[str]) -> int:
    command, *paths = args or [""]
    if command == "check" and paths:
        expected = {name: version for path in paths for name, version in read_list(path).items()}
        lines = differences(expected, installed())
        print("\n".join(["The installed libraries differ from the lists (list -> installed):", *lines] if lines
                        else [f"All {len(expected)} libraries are the ones on the lists."]))
        return 1 if lines else 0
    if command == "changes" and len(paths) == 2:
        print("\n".join(differences(*map(read_list, paths))))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
