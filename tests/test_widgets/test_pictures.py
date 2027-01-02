"""Diagrams in a chat: small ones with the answer, the large one on request, and only from documents that this chat may show."""
import hashlib
import io
import json

import pytest
from PIL import Image

from src.figures import storage
from src.generation.rag_chain import RAGResponse
from tests.test_widgets.test_answers import cite

pytestmark = pytest.mark.asyncio


async def draw(desk, doc="guide", figure="f1", size=(2000, 1400), color="steelblue"):
    """A diagram of a document, stored like a real one. Gives back what an answer knows of it."""
    with Image.effect_noise(size, 60).convert("RGB") as image:
        image.paste(color, (size[0] // 4, size[1] // 4, size[0] // 2, size[1] // 2))
        image.save(raw := io.BytesIO(), format="PNG")
    raw = raw.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    path = storage.FigureStore().asset_path(doc, digest + ".png")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    asset = {"key": path.name, "sha256": digest, "bytes": len(raw), "width": size[0], "height": size[1], "mime_type": "image/png"}
    await desk.store.put_figures(doc, [{"figure_id": figure, "caption": "Wiring of a branch", "assets": {"preview": asset}}])
    return {"doc_id": doc, "figure_id": figure, "sha256": digest, "caption": "Wiring of a branch", "evidence_ids": ["E7"], "variant": "preview"}


@pytest.fixture(autouse=True)
def own_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "FIGURE_ROOT", tmp_path / "figures")


def wanted(ref, size="small", **changes):
    return {"doc": ref["doc_id"], "figure": ref["figure_id"], "sha": ref["sha256"], "size": size, **changes}


async def test_an_answer_ends_with_its_text_and_says_which_pictures_belong_to_it(desk):
    await desk.widget()
    ref = await draw(desk)
    desk.query.result = RAGResponse(answer="Wiring [E7].", citations=[cite("E7")], query_type="retrieval", images=[ref, {**ref, "figure_id": "gone"}, {**ref, "sha256": "another"}])
    said = await desk.client.post("field-help/ask", data={"question": "How is it wired?"}, headers=await desk.session())
    came = [json.loads(line[6:]) for line in said.text.split("\n\n") if line.startswith("data: ")]
    assert came[-1]["type"] == "answer" and came[-1]["text"] == "Wiring [1](#source-1).\n\n![Wiring of a branch](picture-0)"
    assert came[-1]["pictures"] == [{"doc": "guide", "figure": "f1", "sha": ref["sha256"], "width": 2000, "height": 1400}]
    assert len(said.content) < 5_000  # It doesn't wait for megabytes of pictures.


async def test_small_for_the_chat_and_large_on_request(desk):
    await desk.widget()
    ref, me = await draw(desk), await desk.session()
    stored = (await desk.store.get_figure("guide", "f1"))["assets"]["preview"]["bytes"]
    small, large = [await desk.client.post("field-help/picture", data=wanted(ref, size), headers=me) for size in ("small", "large")]
    assert small.status_code == large.status_code == 200 and small.headers["content-type"] == large.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(small.content)) as image:
        assert image.size == (857, 600)
    with Image.open(io.BytesIO(large.content)) as image:
        assert image.size == (2000, 1400)
    assert len(small.content) < stored / 20 and len(large.content) < stored
    assert small.headers["cache-control"] == "no-store"


async def test_a_picture_is_never_made_larger(desk):
    await desk.widget()
    ref = await draw(desk, size=(320, 200))
    small = await desk.client.post("field-help/picture", data=wanted(ref), headers=await desk.session())
    with Image.open(io.BytesIO(small.content)) as image:
        assert image.size == (320, 200)


async def test_only_pictures_that_this_chat_may_show(desk):
    await desk.widget()
    guide, plan, manual = await draw(desk), await draw(desk, "plan"), await draw(desk, "manual")
    me = await desk.session()

    async def status(ref, headers=me, **changes):
        said = await desk.client.post("field-help/picture", data=wanted(ref, **changes), headers=headers)
        return said.status_code
    assert await status(guide) == 200
    assert await status(plan) == 404  # not for this person
    assert await status(manual) == 404  # everyone may read it, but the widget doesn't search it
    for wrong in ({"doc": "../guide"}, {"doc": ""}, {"figure": "f2"}, {"sha": "0" * 64}, {"sha": ""}):
        assert await status(guide, **wrong) == 404, wrong
    assert await status(guide, size="huge") == 400
    assert await status(guide, {}) == 401
    assert await status(guide, {**me, "Origin": "https://portal.example.org"}) == 403
    await desk.store.update_document("guide", acl_groups=["security"])
    assert await status(guide) in (403, 404)


async def test_without_sign_in_only_open_files_and_only_inside_the_networks(desk):
    await desk.widget(who="anyone", datasets=[desk.products.id], from_where="listed", networks="192.0.2.0/24")
    manual, guide = await draw(desk, "manual"), await draw(desk, "guide")
    assert (await desk.client.post("field-help/picture", data=wanted(manual))).status_code == 200
    assert (await desk.client.post("field-help/picture", data=wanted(guide))).status_code == 404
    assert (await desk.browser("198.51.100.7").post("field-help/picture", data=wanted(manual))).status_code == 403
