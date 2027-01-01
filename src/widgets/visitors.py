"""Which network address a visitor has.

Anybody can write one into a header. Sauron believes it only from proxies that the administrator listed.
"""
from __future__ import annotations

import ipaddress
import os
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


def believes_all() -> bool:
    """Whether uvicorn was told to believe everybody. Visitors then choose their own address, and Sauron can't tell any more."""
    told = [one.strip() for one in os.environ.get("FORWARDED_ALLOW_IPS", "").split(",")]
    return told == ["*"] or any(one.endswith("/0") for one in told)


def _peer(request) -> str:
    """Whoever is connected to Sauron: the visitor, or the last proxy on the way."""
    if believes_all() and "x-forwarded-for" in request.headers:
        return ""
    found = _ip(request.client.host) if request.client else None
    return str(found or "")


def address_of(request) -> str:
    """Empty if it isn't known. Each listed proxy is believed about the one before it, from the last one on."""
    here, trusted, forwarded = _peer(request), _trusted(), request.headers.getlist("x-forwarded-for")
    for said in reversed(",".join(forwarded).split(",") if forwarded else []):
        if not inside(here, trusted):
            break
        here = str(_ip(said) or "")
    return here


def unlisted_proxy(request) -> str:
    """The address of a proxy that Sauron doesn't believe yet, if the visitor comes through one."""
    here, said = _peer(request), ",".join(request.headers.getlist("x-forwarded-for"))
    # Uvicorn itself believes a proxy on the same computer. Then the visitor is already in the proxy's place.
    return here if said and not inside(here, _trusted()) and here not in {str(_ip(one) or "") for one in said.split(",")} else ""
