"""What a sign-in says about groups, and what the mapping makes of it.

The mapping always compares the whole value, letter by letter. Shortened names are only for people.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from src.datasets.everyone import OPEN

EVERYONE = "ALL"
# These are about the sign-in itself, not about the person.
TECHNICAL = {"iss", "aud", "azp", "exp", "iat", "nbf", "nonce", "jti", "typ", "ver", "acr", "auth_time", "sid", "session_state", "at_hash", "c_hash",
             "s_hash", "uti", "rh", "aio", "_claim_names", "_claim_sources"}
_LIKELY = (("groups", "group"), ("memberof", "ismemberof"), ("roles", "role"))
_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}|S-1(-\d+)+|\d+", re.I)
_DIRECTORY = re.compile(r"\s*(?:cn|ou)=((?:\\.|[^,\\])+)", re.I)


@dataclass(frozen=True)
class Field:
    name: str
    values: list[str]
    suggested: bool


@dataclass(frozen=True)
class Found:
    groups: list[str]
    state: str  # ok, missing, too_many


@dataclass(frozen=True)
class Rights:
    groups: list[str]
    panel: bool


def _values(value) -> list[str]:
    found = []
    for one in value if isinstance(value, list) else [value]:
        if isinstance(one, dict):
            one = next((one[k] for k in ("name", "value") if isinstance(one.get(k), str)), None)
        if isinstance(one, (str, int, float)) and not isinstance(one, bool) and str(one).strip():
            found.append(str(one))
    return list(dict.fromkeys(found))


def _at(fields: dict, name: str):
    """The value of a field. One inside another is written as a.b, but names can have dots of their own."""
    if name in fields:
        return fields[name]
    for place, letter in enumerate(name):
        inner = fields.get(name[:place]) if letter == "." else None
        if isinstance(inner, dict) and (found := _at(inner, name[place + 1:])) is not None:
            return found
    return None


def _left_out(fields: dict) -> bool:
    """Microsoft leaves the groups out if there are more than 200, and says so in one of these ways."""
    names = fields.get("_claim_names")
    return (isinstance(names, dict) and "groups" in names or str(fields.get("hasgroups")).lower() == "true"
            or any(name.startswith("groups:src") for name in fields))


def groups_in(fields: dict, name: str) -> Found:
    value = _at(fields, name) if name else None
    if value is None:
        return Found([], "too_many" if _left_out(fields) else "missing")
    return Found(_values(value), "ok")


def _rank(name: str) -> int | None:
    last = re.split(r"[./:]", name)[-1].lower()
    for rank, likely in enumerate(_LIKELY):
        if last in likely:
            return rank * 2
    return 1 if last.endswith("groups") and last != "hasgroups" else None


def fields_of(fields: dict) -> list[Field]:
    """Everything that arrived about a person, for an administrator who looks for the groups."""
    found: list[tuple[str, list[str]]] = []

    def look(inside: dict, before: str):
        for name, value in inside.items():
            if before or name not in TECHNICAL:
                if isinstance(value, dict):
                    look(value, f"{before}{name}.")
                else:
                    found.append((before + name, [str(value).lower()] if isinstance(value, bool) else _values(value)))
    look(fields, "")
    likely = sorted((_rank(name), name.count("."), name) for name, values in found if values and _rank(name) is not None)
    order = {name: place for place, (_, _, name) in enumerate(likely)}
    found.sort(key=lambda f: (order.get(f[0], len(order)), f[0]))
    return [Field(name, values, bool(likely) and name == likely[0][2]) for name, values in found]


def short(value: str) -> str:
    """How a group is shown: without the domain in front, or the rest of a directory name."""
    if entry := _DIRECTORY.match(value):
        return re.sub(r"\\(.)", r"\1", entry[1]).strip()
    return value.rpartition("\\")[2] or value


def is_id(value: str) -> bool:
    """Whether people can't tell from it which group it is."""
    return bool(_ID.fullmatch(value))


def suggestion(value: str, names: list[str]) -> str | None:
    """The one group of Sauron with the same name. Only a hint: an administrator has to accept it."""
    last = short(value).rpartition("/")[2].strip()

    def plain(name):
        return re.sub(r"[\s_-]+", "_", name).lower()
    possible = [name for name in names if plain(name) != EVERYONE.lower()]
    if last in possible:
        return last
    fits = [name for name in possible if last and plain(name) == plain(last)]
    return fits[0] if len(fits) == 1 else None


def gives(rows, groups: list[str]) -> Rights:
    """The groups of Sauron, and whether the control panel is open, for somebody in these company groups."""
    mine = [row for row in rows if row.value in set(groups)]
    return Rights(list(dict.fromkeys(name for row in mine for name in row.gives if name not in (EVERYONE, OPEN))), any(row.panel for row in mine))
