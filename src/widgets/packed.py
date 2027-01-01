"""Compresses what a chat sends, for people with a slow connection.

Starlette's own middleware leaves out answers that arrive step by step. Here each step is sent on at once.
"""
from __future__ import annotations

import re
import zlib

_TEXT = (b"text/", b"application/json", b"image/svg+xml")
_WANTED = re.compile(rb"(?:^|,)\s*gzip\s*(?:;\s*q=(?!0(?:\.0*)?\s*(?:,|$))[\d.]+\s*)?(?:,|$)", re.IGNORECASE)
SMALLEST = 500  # bytes; below, it isn't worth it
_FILES = "http.response.pathsend"


async def packed(app, scope, receive, send) -> None:
    wanted = scope["method"] != "HEAD" and any(name.lower() == b"accept-encoding" and _WANTED.search(value) for name, value in scope["headers"])
    packer = None

    async def packing(message):
        nonlocal packer
        if message["type"] == "http.response.start":
            headers = [(name.lower(), value) for name, value in message.get("headers", [])]
            own = dict(headers)
            if own.get(b"content-type", b"").startswith(_TEXT) and b"content-encoding" not in own and message["status"] not in (204, 206, 304):
                changed = {b"vary": b", ".join(filter(None, (own.get(b"vary"), b"Accept-Encoding")))}
                if wanted and int(own.get(b"content-length", SMALLEST)) >= SMALLEST:
                    packer = zlib.compressobj(wbits=31)  # gzip
                    changed |= {b"content-encoding": b"gzip", b"content-length": None, b"accept-ranges": None}
                    if (etag := own.get(b"etag")) and not etag.startswith(b"W/"):
                        changed[b"etag"] = b"W/" + etag  # the same text, but other bytes
                message = {**message, "headers": [one for one in headers if one[0] not in changed] + [(name, value) for name, value in changed.items() if value is not None]}
        elif message["type"] == "http.response.body" and packer:
            more, body = message.get("more_body", False), message.get("body", b"")
            if body or not more:
                message = {**message, "body": packer.compress(body) + packer.flush(zlib.Z_SYNC_FLUSH if more else zlib.Z_FINISH)}
        await send(message)
    await app({**scope, "extensions": {k: v for k, v in (scope.get("extensions") or {}).items() if k != _FILES}}, receive, packing)
