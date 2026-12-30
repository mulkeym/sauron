"""Large files arrive in pieces, because servers and filters in front limit the size of one request.

Each piece says where it belongs, and the answer is how much Sauron has. So a piece that comes
twice counts once, and an upload that broke off goes on from there. Until a file is complete it is
one growing file in the temporary folder, under a name that only its sender's key leads to.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from src.ingestion.uploads import TooLarge

FOLDER = "sauron-pieces"
MOST_MB = 16  # one piece; the page sends 8 MB or less
UNFINISHED = 3  # for each person, the latest ones
KEEP = 3600  # seconds without a new piece, which is as long as a session

_adding = asyncio.Lock()


def valid(key: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-zA-Z]{12,64}", key))


def _place(person: str, key: str) -> Path:
    name = [hashlib.sha256(text.encode()).hexdigest()[:40] for text in (person, key)]
    return Path(tempfile.gettempdir()) / FOLDER / name[0] / name[1]


def _tidy(place: Path) -> None:
    """Drop what nobody goes on with, and all but the latest of this person."""
    for file in list(place.parent.parent.glob("*/*")):
        if file.stat().st_mtime < time.time() - KEEP:
            file.unlink()
    mine = sorted((f for f in place.parent.glob("*") if f != place), key=lambda f: f.stat().st_mtime, reverse=True)
    for file in mine[UNFINISHED - 1:]:
        file.unlink()


def _add(place: Path, at: int, piece, limit: int) -> int:
    for folder in (place.parent.parent, place.parent):
        folder.mkdir(mode=0o700, exist_ok=True)
    if at == 0:
        _tidy(place)
    have = place.stat().st_size if place.exists() else 0
    if have != at:
        return have
    with place.open("ab") as file:
        try:
            shutil.copyfileobj(piece, file, 1024 * 1024)
            have = file.tell()
        except BaseException:
            file.truncate(at)
            raise
    if have > limit:
        place.unlink()
        raise TooLarge(place.name)
    return have


async def add(person: str, key: str, at: int, piece, limit: int) -> int:
    """Put a piece that begins at byte ``at`` in its place, if that is what comes next."""
    async with _adding:
        return await asyncio.to_thread(_add, _place(person, key), at, piece, limit)


def _take(place: Path, size: int, ending: str) -> Path | None:
    if not place.is_file() or place.stat().st_size != size:
        return None
    handle, path = tempfile.mkstemp(suffix=ending)
    os.close(handle)
    return place.replace(path)


async def take(person: str, key: str, size: int, ending: str) -> Path | None:
    """The complete file, under a name of its own. ``None`` if something is missing."""
    async with _adding:
        return await asyncio.to_thread(_take, _place(person, key), size, ending)


def put_back(person: str, key: str, path: Path) -> None:
    """It wasn't used, because the person has to decide something first."""
    path.replace(_place(person, key))
