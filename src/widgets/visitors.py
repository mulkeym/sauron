"""Which network address a visitor has.

Anybody can write one into a header. Sauron believes it only from proxies that the administrator listed.
"""
from __future__ import annotations

import ipaddress
import re

from src.config import settings

_WITH_PORT = re.compile(r"(\d+\.\d+\.\d+\.\d+):\d+|\[([0-9a-fA-F:.]+)\](?::\d+)?")


def _ip(text: str):
    text = text.strip()
    if found := _WITH_PORT.fullmatch(text):
        text = found[1] or found[2]
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def inside(address: str, networks) -> bool:
    found = _ip(address)
    return found is not None and any(found in ipaddress.ip_network(network) for network in networks)


def _trusted() -> list[str]:
    return settings.trusted_proxies.replace(",", " ").split()


def _peer(request) -> str:
    """Whoever is connected to Sauron: the visitor, or the last proxy on the way."""
    found = _ip(request.client.host) if request.client else None
    return str(found or "")


def address_of(request) -> str:
    """Empty if it isn't known. Each listed proxy is believed about the one before it, from the last one on."""
    here, trusted = _peer(request), _trusted()
    for said in reversed(",".join(request.headers.getlist("x-forwarded-for")).split(",")) if request.headers.getlist("x-forwarded-for") else ():
        if not inside(here, trusted):
            break
        here = str(_ip(said) or "")
    return here


def unlisted_proxy(request) -> str:
    """The address of a proxy that Sauron doesn't believe yet, if the visitor comes through one."""
    here = _peer(request)
    return here if "x-forwarded-for" in request.headers and not inside(here, _trusted()) else ""
