"""Read docker/models.json: the AI models in the image, their versions and the files Sauron loads."""
from __future__ import annotations

import json
import re
from pathlib import Path


def read_models(path) -> list[dict]:
    """Each model has ``repo``, ``revision`` and ``files``. ``own_code``: it brings program code that is run."""
    models = json.loads(Path(path).read_text(encoding="utf-8"))
    for model in models:
        if not re.fullmatch(r"[0-9a-f]{40}", model.get("revision") or "") or not model.get("files"):
            raise ValueError(f"{path}: {model.get('repo')} needs a full revision and a list of files")
    return models
