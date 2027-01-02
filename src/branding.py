"""The name and the picture that people see: Sauron's own, or those of an organization.

The texts of this program say Sauron. Where people read them, the chosen name takes its place: in templates
by itself (src/admin/assets.py), in messages with ``brand`` or ``branded``, in scripts with the name that the
page hands them. What comes from documents and from people is never changed.
"""
from __future__ import annotations

import hashlib
import html
import io
import math
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from src.config import settings

if TYPE_CHECKING:
    from PIL import Image

OWN = "Sauron"
PLACE = Path("data/branding/picture.png")
LARGEST = 20 * 1024 * 1024
SIDE, KEPT, WIDEST = 512, 2048, 8000  # pixels: of the square, of the whole picture that is kept, of an uploaded one
SMALLEST = 1 / 8  # of the longer side; less would be blurred
WORD = r"(?<![\w-])(?:Sauron|SAURON)(?![\w-]|\.\w)"  # not as a part of the name of a file, a header or a function
_kept: tuple[bytes | None, str | None] | None = None


class Unusable(ValueError):
    """Why a picture can't be used, for the person who chose it."""


class _Brand:
    """In a text, this is the name of now. So it can stand in f-strings and templates."""

    def __str__(self) -> str:
        return settings.brand_name

    def __format__(self, how: str) -> str:
        return format(str(self), how)

    @property
    def name(self) -> str:
        return str(self)

    @property
    def own(self) -> bool:
        return str(self) == OWN

    @property
    def title(self) -> str:
        """As a heading. Sauron is short for something, other names are written as they are."""
        return OWN.upper() if self.own else str(self)

    @property
    def line(self) -> str:
        return settings.brand_line

    @property
    def picture(self) -> str:
        """Its address on a page, after the folder with the static files. Empty: the eye."""
        return f"brand.png?v={version()}" if version() else ""


brand = _Brand()


def branded(text: str) -> str:
    """A fixed text of this program with the name of now."""
    return text if brand.own else re.sub(WORD, lambda _: str(brand), text)


def dressed(page: str) -> str:
    """A page of ours that is no template, with the name and the picture of now. Call it before anything else gets into the page."""
    page = page if brand.own else re.sub(WORD, lambda _: html.escape(str(brand)), page)
    if not brand.picture:
        return page
    page = re.sub(r'<link rel="icon" type="image/svg\+xml"[^>]*>\n', "", page)
    return re.sub(r"(?<=static/)eye\.(?:svg|png)", brand.picture, page)


def _load() -> tuple[bytes | None, str | None]:
    global _kept
    if _kept is None:
        try:
            data = PLACE.read_bytes()
            _kept = data, hashlib.sha256(data).hexdigest()[:12]
        except FileNotFoundError:
            _kept = None, None
    return _kept


def picture() -> bytes | None:
    return _load()[0]


def version() -> str | None:
    """Changes with the picture. It is part of its address, so browsers show another one at once."""
    return _load()[1]


def forget() -> None:
    global _kept
    _kept = None


# A part of a picture is a square: the left and upper edge and the width, each as a share of the picture's longer side.
# It may reach beyond the picture where that is narrower than the square.

def opened(data: bytes) -> Image.Image:
    """An uploaded picture, upright and not larger than needed."""
    from PIL import Image, ImageOps
    if len(data) > LARGEST:
        raise Unusable("This file is larger than 20 MB. Choose a smaller one.")
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as image:
            share = KEPT / max(image.size)
            if share < 1:  # JPEG files can be read smaller from the start
                image.draft("RGB", tuple(max(1, int(side * share)) for side in image.size))
            if max(image.size) > WIDEST:
                raise Unusable(f"This picture has {image.width:,} x {image.height:,} pixels. Choose one with at most {WIDEST:,} on each side.")
            if image.mode not in ("RGB", "RGBA", "L") or "transparency" in image.info:
                image = image.convert("RGBA")
            image.thumbnail((KEPT, KEPT), Image.Resampling.LANCZOS)
            return ImageOps.exif_transpose(image).convert("RGBA")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        if isinstance(error, Unusable):
            raise
        raise Unusable("This can't be read as a picture. Choose a PNG, JPEG or WebP file.") from None


def part_of(text: str) -> tuple[float, float, float] | None:
    """What the page sends for a part."""
    try:
        left, top, side = map(float, text.split(","))
    except ValueError:
        return None
    return (left, top, side) if all(map(math.isfinite, (left, top, side))) else None


def _within(size: tuple[int, int], part: tuple[float, float, float]) -> tuple[float, float, float]:
    """The nearest part that is no smaller than it may be and shows as much of the picture as it can."""
    side = min(max(part[2], SMALLEST), 1.0)
    spare = [length / max(size) - side for length in size]
    return *(min(max(at, min(0.0, room)), max(0.0, room)) for at, room in zip(part, spare)), side


def _usual(image: Image.Image) -> tuple[float, float, float]:
    """A photo fills the square. A logo with a see-through background stays whole, without its margin. branding.js does the same."""
    see_through = image.getchannel("A").getextrema()[0] < 250
    left, top, right, bottom = image.getchannel("A").point(lambda a: 255 * (a > 8)).getbbox() or (0, 0, *image.size)
    side = (max if see_through else min)(right - left, bottom - top)
    return tuple(length / max(image.size) for length in ((left + right - side) / 2, (top + bottom - side) / 2, side))


def _square(image: Image.Image, part: tuple[float, float, float]) -> bytes:
    from PIL import Image
    from PIL.PngImagePlugin import PngInfo
    left, top, side = (round(share * max(image.size)) for share in part)
    square, made, note = image.crop((left, top, left + side, top + side)).resize((SIDE, SIDE), Image.Resampling.LANCZOS), io.BytesIO(), PngInfo()
    note.add_text("part", ",".join(f"{share + 0:.4f}" for share in part))
    square.save(made, "PNG", optimize=True, pnginfo=note)
    return made.getvalue()


def _write(place: Path, data: bytes) -> None:
    place.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".picture-", dir=place.parent)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        os.replace(temporary, place)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _whole() -> Path:
    """Kept next to the square, so that another part can be chosen later."""
    return PLACE.with_name("whole.webp")


def keep(image: Image.Image | None, part: tuple[float, float, float] | None = None) -> None:
    """``image`` comes from ``opened``. It is drawn anew, so nothing else from the file is left. None brings the eye back."""
    if image is None:
        PLACE.unlink(missing_ok=True)
        _whole().unlink(missing_ok=True)
    else:
        image.save(made := io.BytesIO(), "WEBP", quality=90)
        _write(_whole(), made.getvalue())
        _write(PLACE, _square(image, _within(image.size, part or _usual(image))))
    forget()


def whole() -> tuple[bytes, str] | None:
    """The whole picture and its type. The first version kept only the square."""
    if _whole().exists():
        return _whole().read_bytes(), "image/webp"
    return (picture(), "image/png") if picture() else None


def show_part(part: tuple[float, float, float]) -> None:
    """Another part of the picture that is there."""
    from PIL import Image
    if not (kept := whole()):
        return
    with Image.open(io.BytesIO(kept[0])) as image:
        image = image.convert("RGBA")
    if _whole().exists():
        _write(PLACE, _square(image, _within(image.size, part)))
        forget()
    else:
        keep(image, part)


def part() -> str:
    """Which part is shown, as the page sends it."""
    from PIL import Image
    if not picture():
        return ""
    with Image.open(io.BytesIO(picture())) as image:
        return str(getattr(image, "text", {}).get("part", ""))


def answer(wanted: str = "", headers: dict | None = None):
    """The picture for a browser that asks for the address with ``wanted`` as its version."""
    from fastapi import HTTPException
    from fastapi.responses import Response
    data, now = _load()
    if data is None:
        raise HTTPException(404)
    keep_it = "public, max-age=31536000, immutable" if wanted == now else "no-cache"
    return Response(data, media_type="image/png", headers={"Cache-Control": keep_it, **(headers or {})})
