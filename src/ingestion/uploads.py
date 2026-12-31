"""Spool uploads in bounded chunks instead of loading a PDF into API RAM."""
import asyncio
import tempfile
from pathlib import Path

from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser


class TooLarge(ValueError):
    pass


async def file_of_form(request, limit: int):
    """The one file, called "file", of a form. ``None`` if that isn't what was sent. Stops reading
    soon after ``limit`` bytes. Security filters in front of a web site let a file through in a form,
    but commonly not as the bare body."""
    most = limit + 64 * 1024  # what a form adds around its file

    async def arriving():
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > most:
                raise TooLarge("form")
            yield chunk
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "multipart/form-data":
        return None
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > most:
        raise TooLarge("form")
    try:
        form = await MultiPartParser(request.headers, arriving(), max_files=1, max_fields=0).parse()
    except (MultiPartException, KeyError):
        return None
    file = form.get("file")
    return file if isinstance(file, UploadFile) else None


async def chunks_of(file):
    while chunk := await file.read(1024 * 1024):
        yield chunk


async def save_stream(name: str, chunks, limit: int) -> tuple[Path, int]:
    """Write what arrives to a file of its own, of at most ``limit`` bytes. Nothing stays if that fails."""
    size = 0
    with tempfile.NamedTemporaryFile(delete=False, suffix=Path(name).suffix) as stream:
        path = Path(stream.name)
        try:
            async for chunk in chunks:
                size += len(chunk)
                if size > limit:
                    raise TooLarge(name)
                await asyncio.to_thread(stream.write, chunk)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return path, size


async def save_upload(file) -> Path:
    with tempfile.NamedTemporaryFile(delete=False, suffix=Path(file.filename or "upload.bin").suffix) as stream:
        path = Path(stream.name)
        try:
            while chunk := await file.read(1024 * 1024):
                await asyncio.to_thread(stream.write, chunk)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    return path
