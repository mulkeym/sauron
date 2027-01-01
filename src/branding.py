"""The name and the picture that people see: Sauron's own, or those of an organization.

The texts of this program say Sauron. Where people read them, the chosen name takes its place: in templates
by itself (src/admin/assets.py), in messages with ``brand`` or ``branded``, in scripts with the name that the
page hands them. What comes from documents and from people is never changed.
"""
from __future__ import annotations

import hashlib
import html
import io
import os
import re
import tempfile
from pathlib import Path

from src.config import settings

OWN = "Sauron"
PLACE = Path("data/branding/picture.png")
LARGEST = 5 * 1024 * 1024
SIDE, WIDEST = 512, 8000  # pixels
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


def fitted(data: bytes) -> bytes:
    """The picture as Sauron keeps it: drawn anew in a see-through square, so nothing else from the file is left."""
    from PIL import Image, ImageOps
    if len(data) > LARGEST:
        raise Unusable("This file is larger than 5 MB. Choose a smaller one.")
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as image:
            if max(image.size) > WIDEST:
                raise Unusable(f"This picture has {image.width:,} x {image.height:,} pixels. Choose one with at most {WIDEST:,} on each side.")
            image = ImageOps.exif_transpose(image).convert("RGBA")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        if isinstance(error, Unusable):
            raise
        raise Unusable("This can't be read as a picture. Choose a PNG, JPEG or WebP file.") from None
    image = ImageOps.contain(image, (SIDE, SIDE), Image.Resampling.LANCZOS)
    square = Image.new("RGBA", (SIDE, SIDE), (0, 0, 0, 0))
    square.paste(image, ((SIDE - image.width) // 2, (SIDE - image.height) // 2))
    made = io.BytesIO()
    square.save(made, "PNG", optimize=True)
    return made.getvalue()


def keep(data: bytes | None) -> None:
    """``data`` comes from ``fitted``. None brings the eye back."""
    if data is None:
        PLACE.unlink(missing_ok=True)
    else:
        PLACE.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".picture-", dir=PLACE.parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
            os.replace(temporary, PLACE)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    forget()


def answer(wanted: str = "", headers: dict | None = None):
    """The picture for a browser that asks for the address with ``wanted`` as its version."""
    from fastapi import HTTPException
    from fastapi.responses import Response
    data, now = _load()
    if data is None:
        raise HTTPException(404)
    keep_it = "public, max-age=31536000, immutable" if wanted == now else "no-cache"
    return Response(data, media_type="image/png", headers={"Cache-Control": keep_it, **(headers or {})})
