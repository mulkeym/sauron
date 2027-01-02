"""Settings → Groups: the groups of Sauron, what uses them, and which company groups lead to them.

Plain forms. Where scripts run, they renew the part of the page that is left when the address has been read again.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from src.admin import sso_routes
from src.admin.sso_routes import _admin, _store, _to
from src.config import settings
from src.datasets import groups as known
from src.datasets.everyone import REFUSED, meant
from src.sso import store as sso
from src.sso.groups import EVERYONE

router = APIRouter()
PAGE, API = "/admin/settings/groups", "/admin/api/groups"
MANY = 10  # from more rows on, there is a field to find some


async def context(store, request: Request, wrong: dict | None = None, typed: dict | None = None) -> dict:
    """What the page shows. ``wrong`` says what didn't work and where: add, or the number of a group or a company group."""
    services, used = {s.id: s for s in await sso.services(store)}, await known.usage(store)
    groups, company = await store.list_acl_groups(active_only=False), await sso.company_groups(store)
    leads: dict[str, list] = {}
    for group in company:
        for name in group.gives:
            leads.setdefault(name, []).append({"group": group, "service": services[group.service_id]})
    # One that is being set up has its groups in the wizard. Nobody comes with those of one that is off.
    seen = [g for g in company if services[g.service_id].state == "on"]
    waiting = await sso_routes.rows(store, [g for g in seen if g.waiting])
    waiting.sort(key=lambda row: (not row["like"], row["group"].shown.lower()))
    wanted = request.query_params.get("edit", "")
    return {
        "active": "groups", "page": PAGE, "api": API, "many": MANY, "services": list(services.values()), "service": services, "only_company": settings.require_own_sign_in,
        "groups": [{"group": g, "use": used.get(g.name) or known.Use(), "leads": leads.get(g.name, []), "about": _about(g)} for g in groups], "waiting": waiting,
        "last": max((row["group"].id for row in waiting), default=0), "ignored": [g for g in seen if g.ignored],
        "unlisted": sorted(set(used) - {g.name for g in groups}), "examples": await known.examples(store),
        "adding": "add" in request.query_params, "editing": int(wanted) if wanted.isdecimal() else None, "wrong": wrong or {}, "typed": typed or {}}


def _about(group) -> str:
    """What stands under the name. Many groups are shown as their own name, only with capitals."""
    same = group.name.replace("_", " ").replace("-", " ").lower() == (group.display_name or group.name).replace("-", " ").lower()
    return ": ".join(filter(None, ["" if same else group.display_name, group.description]))


async def _again(request: Request, status: int, wrong: dict, typed: dict | None = None, **changes) -> HTMLResponse:
    page = {"settings": settings, **await context(_store(), request, wrong, typed), **changes}
    return _admin().templates.TemplateResponse(request, "settings_groups.html", page, status_code=status)


def _words(form, name: str, most: int = 200) -> str:
    return " ".join(str(form.get(name) or "").split())[:most]


async def _group(group_id: int):
    group = next((g for g in await _store().list_acl_groups(active_only=False) if g.id == group_id), None)
    if group is None:
        raise HTTPException(404, "This group is no longer there. Reload the page.")
    return group


@router.post("/api/groups")
async def add(request: Request):
    store, form = _store(), await request.form()
    typed = {"name": _words(form, "name"), "display_name": _words(form, "display_name"), "description": _words(form, "description", 1000)}
    name = typed["name"]
    why = ("The group needs a name." if not name else f"“{name}” stands for everyone. Take another name." if name.upper() == EVERYONE
           else REFUSED if meant([name])
           else "A name can't have a comma. Add each group by itself." if "," in name else f"There already is a group “{name}”." if await store.get_acl_group(name) else "")
    if why:
        return await _again(request, 422, {"add": why}, typed, adding=True)
    group = await store.add_acl_group(**typed)
    await _admin()._record(request, f"Created the group {name}")
    return _to(f"{PAGE}#group-{group.id}")


@router.post("/api/groups/unlisted")
async def add_unlisted(request: Request):
    """Put names into the list that documents or datasets already have."""
    store = _store()
    for name in sorted(set(await known.usage(store)) - {g.name for g in await store.list_acl_groups(active_only=False)}):
        await store.add_acl_group(name=name)
        await _admin()._record(request, f"Created the group {name}")
    return _to(PAGE)


@router.post("/api/groups/examples")
async def remove_examples(request: Request):
    removed = await known.remove_examples(_store(), [str(name) for name in (await request.form()).getlist("group")])
    if removed.groups:
        also = f", and the test persons {known.listed(removed.people)}" if removed.people else ""
        await _admin()._record(request, f"Removed the example groups {known.listed(removed.groups)}{also}")
    return _to(PAGE)


@router.post("/api/groups/waiting")
async def ignore_all(request: Request):
    """Ignore those that were on the page. Groups that arrived since then keep waiting."""
    store, last = _store(), str((await request.form()).get("last") or "")
    on = {s.id for s in await sso.services(store, "on")}
    for group in await sso.company_groups(store):
        if group.waiting and group.service_id in on and last.isdecimal() and group.id <= int(last):
            await sso.map_group(store, group.id, ignored=True)
    return _to(PAGE)


@router.post("/api/groups/waiting/{company_group_id}")
async def decide(request: Request, company_group_id: int):
    """Say what a company group gives, what it is called, or that it doesn't matter here."""
    store, form = _store(), await request.form()
    group = await sso.company_group(store, company_group_id)
    if group is None:
        raise HTTPException(404, "This group is no longer there. Reload the page.")
    if "ignore" in form:
        await sso.map_group(store, group.id, ignored=bool(form["ignore"]))
        return _to(PAGE)
    try:
        await sso_routes.change_group(request, group, await sso.service(store, group.service_id), form)
    except sso.Unusable as problem:
        return await _again(request, 422, {f"waiting-{group.id}": str(problem)})
    return _to(PAGE)


@router.post("/api/groups/{group_id}")
async def change(request: Request, group_id: int):
    group, form = await _group(group_id), await request.form()
    await _store().update_acl_group(group.name, display_name=_words(form, "display_name"), description=_words(form, "description", 1000))
    return _to(f"{PAGE}#group-{group.id}")


@router.post("/api/groups/{group_id}/active")
async def switch(request: Request, group_id: int):
    group, active = await _group(group_id), (await request.form()).get("active") == "true"
    await _store().set_acl_group_active(group.name, active)
    await _admin()._record(request, f"Turned {'on' if active else 'off'} the group {group.name}")
    return _to(f"{PAGE}#group-{group.id}")


@router.post("/api/groups/{group_id}/delete")
async def delete(request: Request, group_id: int):
    try:
        name = await known.remove(_store(), group_id)
    except known.InUse as use:
        return await _again(request, 409, {f"group-{group_id}": f"It was not deleted, because it is used by {use}."}, editing=group_id)
    if name is None:
        raise HTTPException(404, "This group is no longer there. Reload the page.")
    await _admin()._record(request, f"Deleted the group {name}")
    return _to(PAGE)
