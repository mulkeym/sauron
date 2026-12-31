"""The margin between pictures was measured with nomic's vectors. Another model leaves the choice to the reranker."""
from unittest.mock import AsyncMock

import pytest

from src.config import settings
from src.figures import service


@pytest.mark.asyncio
async def test_pictures_are_compared_by_the_reranker(monkeypatch):
    monkeypatch.setattr(settings, "embedding_model_name", "nemotron-embed-1b")
    pictures = [{"figure_id": name, "filename": "a.pdf"} for name in "abc"]
    monkeypatch.setattr(service, "compare", AsyncMock(return_value=[0.3, 0.9, 0.5]))
    assert [p["figure_id"] for p in await service._best_fitting("q", pictures)] == ["b", "c"]
    monkeypatch.setattr(service, "compare", AsyncMock(return_value=None))
    assert await service._best_fitting("q", pictures) == pictures
