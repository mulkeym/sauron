"""The AI models in the image have fixed versions too, and only the files that Sauron loads."""
import re
import sys
import types

import pytest

from scripts import prefetch_hf_models as prefetch
from scripts.model_list import read_models

REVISION = "a" * 40


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """Stands in for the Hugging Face download."""
    fake = types.ModuleType("huggingface_hub")
    fake.calls, fake.fail = [], None

    def snapshot_download(repo_id, **options):
        fake.calls.append({"repo_id": repo_id, **options})
        if fake.fail:
            raise fake.fail
        path = tmp_path / f"models--{repo_id.replace('/', '--')}" / "snapshots" / (options.get("revision") or "newest")
        path.mkdir(parents=True)
        return str(path)

    fake.snapshot_download = snapshot_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake)
    return fake


def test_every_model_has_a_fixed_revision_and_a_short_file_list():
    models = read_models("docker/models.json")
    assert len(models) == 6
    for model in models:
        assert re.fullmatch(r"[0-9a-f]{40}", model["revision"]) and model["files"]
        assert not [f for f in model["files"] if f in ("*", "pytorch_model.bin") or f.startswith(("onnx/", "openvino/"))]


def test_a_model_without_a_full_revision_is_refused(tmp_path):
    (tmp_path / "models.json").write_text('[{"repo": "org/model", "revision": "main", "files": ["*.json"]}]')
    with pytest.raises(ValueError, match="org/model"):
        read_models(tmp_path / "models.json")


def test_a_model_is_downloaded_at_its_revision_and_found_without_network(hub):
    path = prefetch.download_model("org/model", REVISION, ["*.json"])
    assert hub.calls == [{"repo_id": "org/model", "revision": REVISION, "allow_patterns": ["*.json"]}]
    assert (path.parents[1] / "refs" / "main").read_text() == REVISION


def test_a_model_that_is_not_on_the_list_is_downloaded_with_a_warning(hub, capsys):
    prefetch.download_model("org/other", None, None)
    assert hub.calls == [{"repo_id": "org/other"}]
    assert "org/other has no fixed version" in capsys.readouterr().out


def test_a_missing_revision_names_the_model(hub):
    hub.fail = OSError("offline")
    with pytest.raises(RuntimeError, match="org/model.*" + REVISION):
        prefetch.download_model("org/model", REVISION, ["*.json"])


def test_a_model_chosen_for_the_build_is_added_to_the_list(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL_NAME", "org/other")
    monkeypatch.setenv("RERANK_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")
    wanted = prefetch.wanted_models()
    assert [m for m in wanted if m["repo"] == "org/other"] == [{"repo": "org/other", "revision": None, "files": None}]
    assert len(wanted) == 7


def test_the_models_are_loaded_in_a_process_without_network(monkeypatch):
    """In the process that downloads, the libraries could still fetch a newer version."""
    calls = []
    monkeypatch.setattr(prefetch.subprocess, "run", lambda command, **options: calls.append((command, options)))
    prefetch._check_offline()
    (command, options), = calls
    assert command[-1] == "--check-offline" and options["check"] is True
    assert options["env"]["HF_HUB_OFFLINE"] == options["env"]["TRANSFORMERS_OFFLINE"] == "1"


def test_a_model_that_is_not_on_the_list_is_loaded_once_with_network(hub, monkeypatch):
    """Its program code can live in another repository, which only loading it finds."""
    loaded = []
    monkeypatch.setattr(prefetch, "wanted_models", lambda: [
        {"repo": "org/model", "revision": REVISION, "files": ["*.json"]},
        {"repo": "org/other", "revision": None, "files": None}])
    monkeypatch.setattr(prefetch, "_load_model", lambda name, **options: loaded.append((name, options)))
    prefetch._download_models(attempts=1)
    assert loaded == [("org/other", {})]


def test_a_model_in_a_local_folder_is_not_downloaded(monkeypatch, tmp_path):
    monkeypatch.setenv("EMBEDDING_MODEL_NAME", str(tmp_path))
    assert str(tmp_path) not in [m["repo"] for m in prefetch.wanted_models()]
    assert str(tmp_path) in prefetch._loaded_models()
