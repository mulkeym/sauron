"""A sign-in service that is set up by variables, for automated installations.

They are read when Sauron starts. What somebody has changed in the control panel since then wins, for each value on its
own. The service keeps what the variables said last, and that is how a change there is told from one here. The client
secret is never kept: it is read from its variable whenever it is needed.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

from src.branding import brand
from src.config import settings
from src.datasets.everyone import OPEN, meant
from src.sso import oidc
from src.sso.groups import EVERYONE
from src.sso.oidc import Connection, Problem

logger = logging.getLogger(__name__)
WHO = "Variables"  # in the audit log
_READ = SettingsConfigDict(env_prefix="SSO_", env_file=".env", env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True)


class _Secret(BaseSettings):
    model_config = _READ
    client_secret: str = Field(default="", repr=False)


def _checked(check, typed: str) -> str:
    try:
        return check(typed)
    except Problem as problem:  # pydantic only knows ValueError
        raise ValueError(f"{problem} {problem.fix}".strip()) from None


class Variables(BaseSettings):
    model_config = _READ
    address: str = ""
    client_id: str = ""
    name: str = Field(default="Company account", max_length=80)
    certificate_file: str = ""
    scopes: str = Connection("").scopes
    groups_field: str = ""
    groups: dict[str, list[str]] = {}
    panel_groups: list[str] = []
    programs: list[str] = []
    on: bool = False

    @field_validator("address")
    @classmethod
    def _address(cls, typed: str) -> str:
        return _checked(oidc.address_of, typed) if typed else ""

    @field_validator("scopes")
    @classmethod
    def _scopes(cls, typed: str) -> str:
        return _checked(oidc.scopes_of, typed)

    @field_validator("groups", mode="before")
    @classmethod
    def _one_or_several(cls, typed):
        return {company: [gives] if isinstance(gives, str) else gives for company, gives in typed.items()} if isinstance(typed, dict) else typed

    @field_validator("groups")
    @classmethod
    def _names(cls, typed: dict[str, list[str]]) -> dict[str, list[str]]:
        for name in (name for gives in typed.values() for name in gives):
            if name == EVERYONE:
                raise ValueError("ALL stands for everyone and can't be given to a group")
            if meant([name]):
                raise ValueError(f"{OPEN} can't be given to a group. To let everyone read a dataset, open it on its own page")
            if not name.strip() or not name.isprintable() or "," in name or len(name) > 200:
                raise ValueError(f"a group of {brand} needs a name of up to 200 letters, without commas")
        return cls._company(typed)

    @field_validator("panel_groups", "programs")
    @classmethod
    def _company(cls, typed):
        if any(not value.strip() or len(value) > 1000 for value in typed):
            raise ValueError("an entry is empty or too long")
        return typed


@lru_cache
def secret() -> str:
    """Read on its own, so that a mistake in another variable doesn't stop people from signing in."""
    return _Secret().client_secret.strip()


@lru_cache
def given() -> bool:
    """Whether variables set up a service."""
    class Address(BaseSettings):
        model_config = _READ
        address: str = ""
    return bool(Address().address)


def forget() -> None:
    secret.cache_clear()
    given.cache_clear()


def _read() -> tuple[Variables, str]:
    """The variables and the certificate. Raises a Problem that names the variable, and never what is in it."""
    try:
        said = Variables()
    except SettingsError as error:  # no JSON; it names the field
        name = next((name for name in ("panel_groups", "groups", "programs") if f'"{name}"' in str(error)), "")
        raise Problem(f"SSO_{name.upper()} can't be read. It has to be JSON.") from None
    except ValidationError as error:
        first = error.errors(include_input=False, include_url=False)[0]
        raise Problem(f"SSO_{str(first['loc'][0]).upper()}: {first['msg'].removeprefix('Value error, ').rstrip('.')}.") from None
    if not said.client_id:
        raise Problem("SSO_CLIENT_ID is missing.")
    if not said.certificate_file:
        return said, ""
    try:
        return said, oidc.certificate_of(Path(said.certificate_file).read_bytes())
    except (OSError, Problem) as error:
        raise Problem(f"SSO_CERTIFICATE_FILE: {error.strerror if isinstance(error, OSError) else error}") from None


async def apply(store) -> None:
    """Bring the service up to what the variables say now. A mistake in them never stops Sauron."""
    from src.sso import store as sso
    try:
        mine = next((s for s in await sso.services(store) if s.environment is not None), None)
        if given():
            await _apply(store, mine, *_read())
        elif mine:
            await sso.change_service(store, mine.id, environment=None)
            logger.info("The variables for %s are gone. It now only follows the control panel.", mine.name)
    except Problem as problem:
        logger.error("Single sign-on wasn't changed by the variables: %s %s", problem, problem.fix)
    except Exception:
        logger.exception("Single sign-on couldn't be set up from the variables")


async def _apply(store, mine, said: Variables, certificate: str) -> None:
    from src.sso import store as sso
    now = {"name": said.name, "on": said.on, "groups": said.groups, "panel_groups": said.panel_groups,
           "connection": {"address": said.address, "client_id": said.client_id, "certificate": certificate, "scopes": said.scopes,
                          "field": said.groups_field or ("groups" if said.on else ""), "programs": said.programs}}
    others = await sso.services(store)
    taken = any(s.name.casefold() == said.name.casefold() for s in others if mine is None or s.id != mine.id)
    wanted = Connection(**{**now["connection"], "programs": tuple(said.programs), "secret": secret()})
    told = []
    if mine is None:
        if taken:
            raise Problem(f"There already is a service with the name {said.name}.", "Choose another one with SSO_NAME.")
        before = {"groups": {}, "panel_groups": []}
        mine = await sso.add_service(store, said.name, environment=before | {"on": False, "name": said.name, "connection": now["connection"]}, draft=wanted)
        told.append(f"Set up the sign-in service {said.name}")
    before, changes = mine.environment, {}
    if said.name != before["name"] == mine.name:
        if taken:
            logger.error("SSO_NAME wasn't taken over, because there already is a service with the name %s.", said.name)
            now["name"] = before["name"]
        else:
            changes["name"] = said.name
    # An administrator's own work on a change goes on. Only where nothing is in use yet, it is what the variables are about.
    place = "connection" if mine.connection else "draft"
    current = getattr(mine, place)
    for name, value in now["connection"].items():
        value, last, have = (tuple(x) if name == "programs" else x for x in (value, before["connection"].get(name), getattr(current, name)))
        if value != last == have:
            changes[place] = replace(changes.get(place, current), **{name: value})
    if place in changes:
        told.append(f"Changed the connection to {said.name}")
    if said.on and not before["on"] and mine.state != "on":
        changes |= {"state": "on", "connection": changes.get("draft") or changes.get("connection") or mine.current, "draft": None}
        told.append(f"Switched on signing in with {said.name}")
    elif before["on"] and not said.on and mine.state == "on":
        if settings.emergency_account or any(s.state == "on" and s.id != mine.id for s in others):
            changes["state"] = "off"
            told.append(f"Switched off signing in with {said.name}")
        else:
            logger.error("SSO_ON wasn't taken over: this service is the only way to sign in, so nobody could open the control panel any more.")
            now["on"] = True
    await _map(store, mine, before, now, told)
    await sso.change_service(store, mine.id, environment=now, **changes)
    if changes.get("state") == "off":
        await sso.end_signed_in(store, service_id=mine.id)
    for what in told:
        await sso.record(store, WHO, what, "change")
        logger.info("By the variables: %s", what)


async def _map(store, mine, before: dict, now: dict, told: list[str]) -> None:
    from src.sso import store as sso
    there = {g.value: g for g in await sso.company_groups(store, mine.id)}
    for value in dict.fromkeys([*before["groups"], *now["groups"], *before["panel_groups"], *now["panel_groups"]]):
        group, wanted = there.get(value), {}
        gives, last = now["groups"].get(value, []), before["groups"].get(value, [])
        if gives != last == (group.gives if group else []):
            wanted["gives"] = gives
        opens, opened = value in now["panel_groups"], value in before["panel_groups"]
        if opens != opened == (group.panel if group else False):
            wanted["panel"] = opens
        if not wanted:
            continue
        for name in wanted.get("gives", []):
            if await store.get_acl_group(name) is None:
                await store.add_acl_group(name=name, display_name=name, description="Made by the variable SSO_GROUPS")
                told.append(f"Created the group {name}")
        try:
            await sso.map_group(store, (group or await sso.add_company_group(store, mine.id, value)).id, **wanted)
        except sso.Unusable as problem:
            logger.error("SSO_GROUPS wasn't taken over for one group: %s", problem)
            if "gives" in wanted:
                now["groups"] = {**now["groups"], value: last}
            continue
        if "gives" in wanted:
            told.append(f"{value} now gives {', '.join(gives) or 'nothing'}")
        if "panel" in wanted:
            told.append(f"{value} {'now opens' if opens else 'no longer opens'} the control panel")
