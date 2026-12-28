#!/usr/bin/env python3
"""Complete the image's inventory (CycloneDX) with what scanners don't find.

Usage: build_inventory.py TRIVY_JSON OUTPUT_JSON

A scanner lists the system packages and Python libraries. This adds the tools that
the Dockerfile builds from source and the AI models, each with its exact version.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.model_list import read_models  # noqa: E402


def read_native_sources(path) -> dict[str, str]:
    """Archive name to SHA-256, from a ``sha256sum`` file."""
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return {name: digest for digest, name in (line.split() for line in lines if line.strip())}


def _component(kind: str, name: str, version: str, purl: str, **more) -> dict:
    return {"type": kind, "bom-ref": f"sauron:{name}@{version}", "name": name, "version": version, "purl": purl, **more}


def add_components(bom: dict, native: dict[str, str], models: list[dict]) -> dict:
    added = []
    for archive, digest in native.items():
        match = re.fullmatch(r"(.+)-(\d[\w.]*?)\.tar\.\w+", archive)
        if not match:
            raise ValueError(f"no version in the name of {archive}")
        name, version = match.groups()
        added.append(_component("application", name, version, f"pkg:generic/{name.replace('+', '%2B')}@{version}",
                                hashes=[{"alg": "SHA-256", "content": digest}]))
    for model in models:
        own_code = [{"name": "sauron:runs-its-own-code", "value": "true"}] if model.get("own_code") else []
        added.append(_component("machine-learning-model", model["repo"], model["revision"],
                                f"pkg:huggingface/{model['repo']}@{model['revision']}", properties=own_code))
    return {**bom, "components": [*bom.get("components", []), *added]}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    inventory = add_components(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")),
                               read_native_sources(ROOT / "docker" / "native-sources.sha256"),
                               read_models(ROOT / "docker" / "models.json"))
    Path(sys.argv[2]).write_text(json.dumps(inventory, indent=2), encoding="utf-8")
    print(f"{len(inventory['components'])} components")
