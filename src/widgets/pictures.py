"""The diagrams of a chat. The browser asks for each one after the answer, so that they hold up neither the answer nor the next question.

Files keep them in up to 2000 pixels and several megabytes. A chat is a few hundred pixels wide, so it gets a small one,
and the large one when somebody enlarges it.
"""
from __future__ import annotations

import asyncio
import io

from src.figures.presentation import replaced
from src.figures.service import authorized_figure, image_bytes, reference

SMALL = (1000, 600)  # page.css shows up to 300 pixels in height; screens can have two for each of these
MEDIA_TYPE = "image/webp"
_at_once = asyncio.Semaphore(2)  # Converting takes the processor, and some chats are open to anyone.


async def available(images, groups, store) -> list[dict]:
    """Those that this person may still see, with the name under which the text shows them."""
    found = []
    for ref in images:
        try:
            doc, figure = await authorized_figure(ref["doc_id"], ref["figure_id"], groups, store)
            current = reference(doc, figure, variant=ref.get("variant", "preview"))
        except (OSError, ValueError):
            continue
        if current and not replaced(ref, current):
            found.append({**ref, **{k: current[k] for k in ("sha256", "width", "height")}, "stand_in": f"picture-{len(found)}"})
    return found


def _converted(raw: bytes, large: bool) -> bytes:
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as image:
        image = image.convert("RGB")
        if not large:
            image.thumbnail(SMALL, Image.Resampling.LANCZOS)
        image.save(out := io.BytesIO(), format="WEBP", quality=92 if large else 82)
    return out.getvalue()


async def one(store, widget, groups, doc_id: str, figure_id: str, sha256: str, large: bool) -> bytes | None:
    """A diagram of a document that this widget searches, or None if it isn't the one that was asked for, or not for this person."""
    try:
        doc, figure = await authorized_figure(doc_id, figure_id, groups, store)
        variant = next((name for name, asset in figure.get("assets", {}).items() if asset["sha256"] == sha256 and name in ("preview", "full")), None)
        if variant is None or doc.dataset_id not in widget.datasets:
            return None
        raw, _ = await image_bytes(doc_id, figure_id, groups, store, variant)
    except (OSError, ValueError):
        return None
    async with _at_once:
        return await asyncio.to_thread(_converted, raw, large)
