"""Where chat widgets are reached, and what their answers let a browser do."""
from __future__ import annotations

import secrets
import time

from src.config import settings

PATH = "/widgets"
CHECK_SECONDS = 600
_checks: dict[str, float] = {}  # from the page Widgets of the control panel


def address() -> str:
    """Empty while browsers can't reach it."""
    base = settings.widgets_address or settings.figure_public_base_url
    return base.rstrip("/") + PATH if base else ""


def policy(sites: list[str]) -> str:
    """What the page of a chat may do, and which websites may show it."""
    return ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; form-action 'self'; base-uri 'none'; "
            f"frame-ancestors {' '.join(sites) or chr(39) + 'none' + chr(39)}")


HEADERS = {
    "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY", "Content-Security-Policy": policy([]),
}


def private(send):
    """Every answer has these headers, unless its route says otherwise."""
    async def with_headers(message):
        if message["type"] == "http.response.start":
            headers = list(message.get("headers", []))
            own = {name.lower() for name, _ in headers}
            if b"content-security-policy" in own:
                own.add(b"x-frame-options")  # It knows no list of sites.
            message = {**message, "headers": headers + [(k.lower().encode(), v.encode()) for k, v in HEADERS.items() if k.lower().encode() not in own]}
        await send(message)
    return with_headers


def new_check() -> str:
    """For the button "Check": only who has this key is told what Sauron sees."""
    now = time.time()
    for key in [key for key, at in _checks.items() if now - at > CHECK_SECONDS]:
        del _checks[key]
    key = secrets.token_urlsafe(24)
    _checks[key] = now
    return key


def checks(key: str) -> bool:
    return time.time() - _checks.get(key, 0) <= CHECK_SECONDS
