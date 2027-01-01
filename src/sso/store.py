"""What single sign-on keeps in the database: services, their groups, sessions and the audit log.

Every function takes the metadata store first, like the rest of Sauron's features beside it.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from src.branding import brand
from src.db.models import AccessEvent, CompanyGroup, QuestionPerson, SignedIn, SignInBegun, SignInService
from src.sso import environment
from src.datasets.everyone import REFUSED, meant
from src.sso.groups import EVERYONE, short
from src.sso.oidc import Connection

LONGEST = 1000  # letters of one group


class Unusable(ValueError):
    """Something that can't be saved, in words for the administrator."""


@dataclass(frozen=True)
class Service:
    id: int
    name: str
    state: str
    connection: Connection | None
    draft: Connection | None
    environment: dict | None
    last_sign_in_at: datetime | None

    @property
    def current(self) -> Connection | None:
        """What is being worked on, or else what is in use."""
        return self.draft or self.connection


@dataclass(frozen=True)
class Group:
    id: int
    service_id: int
    value: str
    label: str
    gives: list[str]
    panel: bool
    ignored: bool
    first_seen: datetime

    @property
    def waiting(self) -> bool:
        return not (self.gives or self.panel or self.ignored)

    @property
    def shown(self) -> str:
        return self.label or short(self.value)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _connection(saved: dict | None) -> Connection | None:
    if saved is None:
        return None
    known = {f.name for f in fields(Connection)}
    values = {k: tuple(v) if k == "programs" else v for k, v in saved.items() if k in known}
    return Connection(**values | ({"secret": environment.secret()} if values.get("secret", "") is None else {}))


def _saved(connection: Connection) -> dict:
    """A secret that comes from a variable stays there. Nothing in its place says so."""
    return asdict(connection) | ({"secret": None} if connection.secret and connection.secret == environment.secret() else {})


def _service(row: SignInService) -> Service:
    return Service(row.id, row.name, row.state, _connection(row.connection), _connection(row.draft), row.environment, row.last_sign_in_at)


def _group(row: CompanyGroup) -> Group:
    return Group(row.id, row.service_id, row.value, row.label, list(row.gives or []), row.panel, row.ignored, row.first_seen)


# Services

async def services(store, state: str | None = None) -> list[Service]:
    async with store.session_factory() as db:
        rows = (await db.execute(select(SignInService).order_by(SignInService.id))).scalars()
        return [_service(row) for row in rows if state is None or row.state == state]


async def service(store, service_id: int) -> Service | None:
    async with store.session_factory() as db:
        row = await db.get(SignInService, service_id)
        return _service(row) if row else None


async def add_service(store, name: str, **values) -> Service:
    async with store.session_factory() as db:
        row = SignInService(name=name)
        db.add(row)
        await db.commit()
    return await change_service(store, row.id, **values)


async def change_service(store, service_id: int, **values) -> Service | None:
    async with store.session_factory() as db:
        row = await db.get(SignInService, service_id)
        if row is None:
            return None
        for name, value in values.items():
            setattr(row, name, _saved(value) if isinstance(value, Connection) else value)
        await db.commit()
        return _service(row)


async def remove_service(store, service_id: int) -> None:
    async with store.session_factory() as db:
        for table in (CompanyGroup, SignedIn, SignInBegun):
            await db.execute(delete(table).where(table.service_id == service_id))
        await db.execute(delete(SignInService).where(SignInService.id == service_id))
        await db.commit()


# Groups of the company

async def company_groups(store, service_id: int | None = None) -> list[Group]:
    async with store.session_factory() as db:
        chosen = select(CompanyGroup).order_by(func.lower(CompanyGroup.value), CompanyGroup.id)
        rows = (await db.execute(chosen if service_id is None else chosen.where(CompanyGroup.service_id == service_id))).scalars()
        return [_group(row) for row in rows]


async def company_group(store, group_id: int) -> Group | None:
    async with store.session_factory() as db:
        row = await db.get(CompanyGroup, group_id)
        return _group(row) if row else None


async def matching(store, service_id: int, values: list[str]) -> list[Group]:
    """Only the groups of one person. A service can have thousands."""
    found = []
    async with store.session_factory() as db:
        for start in range(0, len(values), 500):
            found += (await db.execute(select(CompanyGroup).where(CompanyGroup.service_id == service_id,
                                                                  CompanyGroup.value.in_(values[start:start + 500])))).scalars()
        return [_group(row) for row in found]


async def remember(store, service_id: int, values: list[str]) -> None:
    """Note groups that a sign-in brought, without whose they were."""
    values = [v for v in dict.fromkeys(values) if len(v) <= LONGEST]
    for _ in range(2):  # Somebody with the same groups may sign in at the same moment.
        async with store.session_factory() as db:
            known = set((await db.execute(select(CompanyGroup.value).where(CompanyGroup.service_id == service_id))).scalars())
            new = [CompanyGroup(service_id=service_id, value=v) for v in values if v not in known]
            if not new:
                return
            db.add_all(new)
            try:
                await db.commit()
                return
            except IntegrityError:
                continue


async def add_company_group(store, service_id: int, value: str) -> Group:
    value = value.strip()
    if not value or len(value) > LONGEST:
        raise Unusable("Enter the group as the service sends it." if not value else f"A group can have {LONGEST} letters at most.")
    await remember(store, service_id, [value])
    return next(g for g in await company_groups(store, service_id) if g.value == value)


async def map_group(store, group_id: int, *, gives: list[str] | None = None, panel: bool | None = None, label: str | None = None,
                    ignored: bool | None = None) -> Group | None:
    active = {g.name for g in await store.list_acl_groups()}
    async with store.session_factory() as db:
        row = await db.get(CompanyGroup, group_id)
        if row is None:
            return None
        if gives is not None:
            gives = list(dict.fromkeys(gives))
            for name in gives:
                if name == EVERYONE:
                    raise Unusable("ALL stands for everyone and can't be given to a group.")
                if meant([name]):
                    raise Unusable(REFUSED)
                if name not in active and name not in (row.gives or []):
                    raise Unusable(f"There is no group “{name}” in {brand} that can be chosen.")
            row.gives = gives
        row.panel = row.panel if panel is None else panel
        row.label = row.label if label is None else label.strip()[:200]
        row.ignored = row.ignored if ignored is None else ignored
        await db.commit()
        return _group(row)


# On the way to a service and back

async def add_begun(store, **values) -> None:
    async with store.session_factory() as db:
        await db.execute(delete(SignInBegun).where(SignInBegun.expires_at <= int(time.time())))
        db.add(SignInBegun(**values))
        await db.commit()


async def take_begun(store, state_hash: str) -> SignInBegun | None:
    """Of several tries at once, one gets it."""
    async with store.session_factory() as db:
        row = await db.get(SignInBegun, state_hash)
        if row is None or row.expires_at <= int(time.time()):
            return None
        db.expunge(row)
        gone = await db.execute(delete(SignInBegun).where(SignInBegun.state_hash == state_hash))
        await db.commit()
        return row if gone.rowcount == 1 else None


# Sessions

async def add_signed_in(store, **values) -> None:
    async with store.session_factory() as db:
        await db.execute(delete(SignedIn).where(SignedIn.expires_at <= int(time.time())))
        db.add(SignedIn(**values))
        await db.commit()


async def signed_in(store, token_hash: str) -> SignedIn | None:
    async with store.session_factory() as db:
        row = await db.get(SignedIn, token_hash)
        return row if row is not None and row.expires_at > int(time.time()) else None


async def exchange_signed_in(store, token_hash: str, *, place: str, new_hash: str, new_place: str, expires_at: int) -> bool:
    """Turn a code into a session. Only the first of several tries at the same moment gets it."""
    async with store.session_factory() as db:
        done = await db.execute(update(SignedIn).where(SignedIn.token_hash == token_hash, SignedIn.place == place, SignedIn.expires_at > int(time.time()))
                                .values(token_hash=new_hash, place=new_place, expires_at=expires_at))
        await db.commit()
        return done.rowcount == 1


async def end_signed_in(store, *, token_hash: str | None = None, service_id: int | None = None) -> None:
    """End one session, or all of a service."""
    async with store.session_factory() as db:
        await db.execute(delete(SignedIn).where(SignedIn.token_hash == token_hash if token_hash is not None else SignedIn.service_id == service_id))
        await db.commit()


# The audit log

async def record(store, who: str, what: str, kind: str) -> None:
    async with store.session_factory() as db:
        db.add(AccessEvent(who=who[:200], what=what[:1000], kind=kind))
        await db.commit()


async def events(store, limit: int = 200) -> list[AccessEvent]:
    async with store.session_factory() as db:
        return list((await db.execute(select(AccessEvent).order_by(AccessEvent.id.desc()).limit(limit))).scalars())


async def last_event(store, what: str) -> datetime | None:
    async with store.session_factory() as db:
        return (await db.execute(select(func.max(AccessEvent.at)).where(AccessEvent.what == what))).scalar()


async def forget_events(store, days: int) -> int:
    if not days:
        return 0
    async with store.session_factory() as db:
        gone = await db.execute(delete(AccessEvent).where(AccessEvent.at < _now() - timedelta(days=days)))
        await db.commit()
        return gone.rowcount


# Who asks through Open WebUI

@dataclass(frozen=True)
class Asker:
    name: str
    with_own: bool  # the last question came with their own sign-in
    last: datetime
    programs: list[str]
    service_id: int | None
    problem: str


async def saw_question(store, name: str, accepted_for: list[str] | None, programs=(), problem: str = "", service_id: int | None = None) -> None:
    """``accepted_for`` names the programs of a sign-in that is fine. Without one, ``problem`` says why, if there was any.
    With one, it says why the person has no access yet."""
    async with store.session_factory() as db:
        await db.merge(QuestionPerson(name=name[:200], programs=list(accepted_for if accepted_for is not None else programs), problem=problem[:500], service_id=service_id,
                                      **{"with_own_at" if accepted_for is not None else "without_at": _now()}))
        try:
            await db.commit()
        except IntegrityError:
            pass  # Two first questions of one person at the same moment. One of them is enough.


async def question_people(store, days: int) -> list[Asker]:
    since = _now() - timedelta(days=days)

    def aware(at):  # SQLite gives times back without their zone
        return at.replace(tzinfo=timezone.utc) if at and at.tzinfo is None else at
    async with store.session_factory() as db:
        found = []
        for row in (await db.execute(select(QuestionPerson).order_by(func.lower(QuestionPerson.name)))).scalars():
            own, without = aware(row.with_own_at), aware(row.without_at)
            last = max(at for at in (own, without) if at)
            if last >= since:
                found.append(Asker(row.name, last == own, last, list(row.programs or []), row.service_id, row.problem))
        return found
