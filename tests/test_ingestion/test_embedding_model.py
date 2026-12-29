"""Every place that loads the search model goes through one loader."""
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import torch
from transformers import PreTrainedModel

from src.ingestion.embedding_model import load_embedding_model

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def without_mask_function(monkeypatch):
    """transformers 5.25 no longer has the function the Nomic model calls."""
    monkeypatch.setattr(PreTrainedModel, "get_extended_attention_mask", None, raising=False)
    monkeypatch.delattr(PreTrainedModel, "get_extended_attention_mask")


def _load():
    with patch("sentence_transformers.SentenceTransformer") as loaded:
        model = load_embedding_model("nomic-ai/example", local_files_only=True)
    return model, loaded


def test_padding_is_still_hidden_from_the_model(without_mask_function):
    assert not hasattr(PreTrainedModel, "get_extended_attention_mask")
    _load()

    model = SimpleNamespace(dtype=torch.float32)
    mask = PreTrainedModel.get_extended_attention_mask(model, torch.tensor([[1, 1, 0]]), (1, 3))

    assert mask.shape == (1, 1, 1, 3)
    assert mask.flatten().tolist() == [0.0, 0.0, torch.finfo(torch.float32).min]


def test_a_mask_it_was_not_made_for_is_refused(without_mask_function):
    _load()

    with pytest.raises(ValueError):
        PreTrainedModel.get_extended_attention_mask(
            SimpleNamespace(dtype=torch.float32), torch.ones(1, 3, 3), (1, 3))


def test_the_library_own_function_is_kept(monkeypatch):
    own = lambda self, attention_mask, input_shape, dtype=None: "own"  # noqa: E731
    monkeypatch.setattr(PreTrainedModel, "get_extended_attention_mask", own, raising=False)
    _load()

    assert PreTrainedModel.get_extended_attention_mask is own


def test_the_model_loads_on_the_cpu_with_its_own_code():
    model, loaded = _load()

    assert model is loaded.return_value
    loaded.assert_called_once_with(
        "nomic-ai/example", device="cpu", trust_remote_code=True, local_files_only=True)


def test_nothing_loads_the_search_model_another_way():
    files = [*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").glob("*.py"), *(ROOT / "scripts").glob("*.sh")]
    direct = [str(f.relative_to(ROOT)) for f in files if re.search(r"\bSentenceTransformer\(", f.read_text())]

    assert direct == ["src/ingestion/embedding_model.py"]
