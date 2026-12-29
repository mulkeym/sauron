"""Spool uploads in bounded chunks instead of loading a PDF into API RAM."""
import asyncio
import tempfile
from pathlib import Path


class TooLarge(ValueError):
    pass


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
