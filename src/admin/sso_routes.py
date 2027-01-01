"""Settings → Single sign-on: the page, and setting up a sign-in service in four steps.

Plain forms, so it also works where scripts are off. Nothing changes for anybody until the last step: until then,
everything is kept in the service's draft.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError

from src.branding import brand
from src.admin import sign_in_routes
from src.auth.emergency import built_in_password
from src.config import Settings, settings
from src.datasets.everyone import meant
from src.documents_page import links
from src.sso import environment, oidc, sign_in, store as sso
from src.sso.groups import EVERYONE, fields_of, groups_in, is_id, short, suggestion
from src.sso.oidc import Connection, Problem
from src.widgets import address as widgets

router = APIRouter()
PAGE, API = "/admin/settings/sign-on", "/admin/api/sign-on"
STEPS = {"connect": "Connect", "try": "Try it", "map": "Map groups", "switch": "Switch on"}
TYPED = ("address", "client_id", "name", "scopes", "panel_address", "help")


class Wrong(ValueError):
    def __init__(self, text: str, field: str = ""):
        super().__init__(text)
        self.field = field


def _admin():
    from src.admin import routes  # it includes this router
    return routes


def _store():
    return _admin().get_metadata_store()


def _to(address: str) -> RedirectResponse:
    return RedirectResponse(address, 303)


def _page(request: Request, name: str, status: int = 200, **context) -> HTMLResponse:
    return _admin().templates.TemplateResponse(request, name, {"active": "sign-on", "page": PAGE, "api": API, "steps": STEPS, "problem": None, **context},
                                               status_code=status)


async def change_settings(request: Request, **changes) -> None:
    """Save settings like every other page, and put those about access into the audit log."""
    from src.admin.settings_catalog import apply_live, persist_settings, prepare_update
    values = prepare_update(changes)
    said = _admin()._access_changes(values)
    persist_settings(values)
    apply_live(values)
    for what in said:
        await _admin()._record(request, what)


# The page

NUMBERS = ("session_minutes", "wrong_passwords", "access_log_days")
SHORTEST = 12  # letters of a password


def _limits(name: str) -> tuple[int, int]:
    found = {kind: getattr(rule, kind) for rule in Settings.model_fields[name].metadata for kind in ("ge", "le") if hasattr(rule, kind)}
    return found["ge"], found["le"]


DAYS = 30  # for which the page tells who came with their own sign-in


async def why_not_required(store) -> str:
    """The person's own sign-in can be required when somebody has shown that it works."""
    came = [p for p in await sso.question_people(store, DAYS) if p.with_own]
    if not came:
        return "Nobody has come with their own sign-in yet, so nobody could ask any more. Switch the connection in Open WebUI over first."
    return "" if any(not p.problem for p in came) else "None of the people who came with their own sign-in would have access. Map their groups first."


async def _asking(store, services: list[sso.Service]) -> dict | None:
    """Who asks through Open WebUI, and which programs hand on sign-ins."""
    on = [s for s in services if s.state == "on"]
    if not on and not settings.require_own_sign_in:
        return None
    people = await sso.question_people(store, DAYS)
    seen = {(p.service_id, name) for p in people if not p.with_own for name in p.programs}
    accepted = {(s.id, name) for s in on for name in s.connection.programs}
    names = {s.id: s.name for s in on}

    def why(person: sso.Asker) -> str:
        """Why somebody can't ask, or couldn't after the switch."""
        if person.with_own:
            return f"Their groups give no access. {person.problem}"
        if person.programs:
            made_for = " and ".join(person.programs)
            return (f"Their last question came before {made_for} was accepted." if {(person.service_id, name) for name in person.programs} & accepted
                    else f"Their sign-in was made for {made_for}, which isn't accepted yet.")
        return person.problem or "They came without a sign-in. They probably use a password of their own in Open WebUI."
    return {"required": settings.require_own_sign_in, "days": DAYS, "all": len(people), "own": sum(p.with_own for p in people),
            "stuck": [{"name": p.name, "last": p.last, "why": why(p)} for p in people if p.problem or not p.with_own], "why_not": await why_not_required(store), "service": bool(on),
            "new": [(i, name, names[i]) for i, name in sorted(seen - accepted, key=str) if i in names],
            "accepted": [(i, name, names[i]) for i, name in sorted(accepted, key=str)],
            "microsoft": [s.connection.client_id for s in on if _kind(s.connection.address) == "microsoft"]}


async def context(store, request: Request, typed: dict | None = None, problem: Wrong | None = None) -> dict:
    """What the page shows. ``typed`` is what was entered, if it couldn't be saved."""
    services, groups = await sso.services(store), {}
    for group in await sso.company_groups(store):
        groups.setdefault(group.service_id, []).append(group)
    listed = [{"service": s, "host": urlsplit(s.current.address).netloc if s.current else "", "groups": sum(not g.ignored for g in groups.get(s.id, [])),
               "mapped": sum(bool(g.gives or g.panel) for g in groups.get(s.id, [])), "step": "switch" if s.current and _tried_out(s) and _mine(request, s) is not None else
               "map" if _tried_out(s) else "try" if s.current else "connect", "trouble": sign_in.troubles.get(s.id), "given": _given(s)} for s in services]
    just = request.query_params.get("on", "")
    return {"active": "sign-on", "page": PAGE, "api": API, "services": listed, "on": any(s.state == "on" for s in services),
            "asking": await _asking(store, services),
            "just_on": next((s for s in services if s.state == "on" and str(s.id) == just), None), "saved": request.query_params.get("saved", ""), "problem": problem,
            "numbers": {name: {"value": (typed or {}).get(name, getattr(settings, name)), "least": _limits(name)[0], "most": _limits(name)[1]} for name in NUMBERS},
            "emergency": settings.emergency_account, "account": (typed or {}).get("username", settings.admin_username), "known_password": built_in_password(),
            "last_used": await sso.last_event(store, "Signed in with the emergency account"), "shortest": SHORTEST}


async def _again(request: Request, problem: Wrong, typed: dict | None = None):
    return _admin().templates.TemplateResponse(request, "settings_sign_on.html", {"settings": settings, **await context(_store(), request, typed, problem)}, status_code=422)


@router.post("/api/sign-on/settings")
async def save_settings(request: Request):
    form = await request.form()
    typed = {name: str(form[name]).strip() for name in (*NUMBERS, "emergency_account") if name in form}
    if settings.emergency_account and typed.get("emergency_account") == "false" and (why := await _admin()._why_not_without(request)):
        return await _again(request, Wrong(why, "emergency_account"), typed)
    try:
        await change_settings(request, **typed)
    except ValidationError as problem:
        name = str(problem.errors()[0]["loc"][0])
        least, most = _limits(name) if name in NUMBERS else (0, 0)
        return await _again(request, Wrong(f"Enter a whole number from {least} to {most}.", name), typed)
    return _to(f"{PAGE}?saved=1")


@router.post("/api/sign-on/password")
async def change_password(request: Request):
    form = await request.form()
    name, password = str(form.get("username") or "").strip(), str(form.get("password") or "")
    problem = (Wrong("Enter a user name.", "username") if not name else Wrong(f"Take at least {SHORTEST} letters.", "password") if len(password) < SHORTEST
               else Wrong("The two passwords aren't the same.", "password") if password != form.get("again")
               else Wrong("A password can't begin or end with a space.", "password") if password != password.strip() else None)
    if problem:
        return await _again(request, problem, {"username": name})
    await change_settings(request, admin_username=name, admin_password=password)
    return _to(f"{PAGE}?saved=password#emergency")


@router.post("/api/sign-on/own-sign-in")
async def require_own(request: Request):
    """Whether questions through Open WebUI have to come with the person's own sign-in."""
    on, store = (await request.form()).get("on") == "true", _store()
    if on and not settings.require_own_sign_in:
        if why := await why_not_required(store):
            return await _again(request, Wrong(why, "open-webui"))
    if on != settings.require_own_sign_in:
        await change_settings(request, require_own_sign_in=str(on).lower())
        await store.end_page_access()
    return _to(f"{PAGE}#open-webui")


@router.post("/api/sign-on/{service_id}/programs")
async def programs(request: Request, service_id: int):
    """Accept the sign-ins that another program hands on, or don't any more."""
    form, store = await request.form(), _store()
    add, remove, service = str(form.get("add") or ""), str(form.get("remove") or ""), await sso.service(store, service_id)
    came = {name for p in await sso.question_people(store, DAYS) if p.service_id == service_id for name in p.programs}

    def changed(connection: Connection | None) -> Connection | None:
        return connection and replace(connection, programs=tuple(name for name in connection.programs if name not in (add, remove)) + ((add,) if add else ()))
    if service and service.connection and (add in came - set(service.connection.programs) or remove in service.connection.programs):
        add, remove = (add, "") if add in came else ("", remove)
        await sso.change_service(store, service_id, connection=changed(service.connection), draft=changed(service.draft))
        await _admin()._record(request, f"Accepted questions with sign-ins from {service.name} that were made for {add}" if add else
                               f"Stopped accepting questions with sign-ins from {service.name} that were made for {remove}")
    return _to(f"{PAGE}#open-webui")


async def _still_a_way_in(store, without: int) -> bool:
    return settings.emergency_account or any(s.id != without for s in await sso.services(store, "on"))


def _given(service: sso.Service) -> bool:
    """Whether the next start would bring it back."""
    return service.environment is not None and environment.given()


LOCKED = Wrong("This is the only way to sign in, so nobody could open the control panel any more. Switch the emergency account on first.", "services")


@router.post("/api/sign-on/{service_id}/off")
async def switch_off(request: Request, service_id: int):
    store, service = _store(), await sso.service(_store(), service_id)
    if service and service.state == "on":
        if not await _still_a_way_in(store, service_id):
            return await _again(request, LOCKED)
        await sso.change_service(store, service_id, state="off")
        await sso.end_signed_in(store, service_id=service_id)
        await _admin()._record(request, f"Switched off signing in with {service.name}")
    return _to(PAGE)


@router.post("/api/sign-on/{service_id}/remove")
async def remove(request: Request, service_id: int):
    store, service = _store(), await sso.service(_store(), service_id)
    if service:
        if _given(service):
            return await _again(request, Wrong("This service is set up by variables such as SSO_ADDRESS, and would be back at the next start. "
                                               "Take them out of the installation first. Until then it can stay switched off.", "services"))
        if service.state == "on" and not await _still_a_way_in(store, service_id):
            return await _again(request, LOCKED)
        await sso.remove_service(store, service_id)
        await _admin()._record(request, f"Removed the sign-in service {service.name} with its groups")
    return _to(PAGE)


@router.post("/api/sign-on/{service_id}/discard")
async def discard(request: Request, service_id: int):
    """Forget a change of a service in use that wasn't finished."""
    store, service = _store(), await sso.service(_store(), service_id)
    if service and service.connection and service.draft:
        await sso.change_service(store, service_id, draft=None)
        await _admin()._record(request, f"Discarded the unfinished change of {service.name}")
    return _to(PAGE)


# How far somebody is

def _attempt(service: sso.Service) -> sign_in.Tried | None:
    found = sign_in.tried(service.id)
    return found if found and service.current and sign_in.same(found.connection, service.current) else None


def _tried_out(service: sso.Service) -> bool:
    """Whether the groups can be mapped: this connection has worked, and the field with the groups is known."""
    current, used = service.current, service.connection
    return bool(current and current.field) and (_attempt(service) is not None or used is not None and sign_in.same(used, current))


def _mine(request: Request, service: sso.Service) -> list[str] | None:
    """The company groups of the one who is setting this up. None if they haven't signed in with it."""
    current, person = service.current, request.state.person
    if attempt := _attempt(service):
        return groups_in(attempt.fields, current.field).groups
    if person.service_id == service.id and service.connection and sign_in.same(service.connection, current) and service.connection.field == current.field:
        return list(person.company_groups)
    return None


async def _step(request: Request, service_id: int, step: str) -> tuple[sso.Service | None, RedirectResponse | None]:
    """The service, or where to go because this step isn't open."""
    service = await sso.service(_store(), service_id)
    if service is None or service.current is None:
        return None, _to(PAGE)
    if step in ("map", "switch") and not _tried_out(service) or step == "switch" and _mine(request, service) is None:
        return None, _to(f"{PAGE}/{service_id}/try")
    return service, None


async def _keep(store, service: sso.Service, connection: Connection, **more) -> sso.Service:
    """What is being worked on. The same as in use is no change."""
    return await sso.change_service(store, service.id, draft=None if connection == service.connection else connection, **more)


# 1. Connect

def _certificates(pem: str) -> list[dict]:
    def name(certificate):
        for kind in (NameOID.COMMON_NAME, NameOID.ORGANIZATION_NAME):
            if found := certificate.subject.get_attributes_for_oid(kind):
                return str(found[0].value)
        return certificate.subject.rfc4514_string() or "A certificate without a name"
    return [{"name": name(c), "until": c.not_valid_after_utc, "over": c.not_valid_after_utc < datetime.now(timezone.utc)}
            for c in (x509.load_pem_x509_certificates(pem.encode()) if pem else [])]


async def _certificate(file) -> str:
    try:
        return oidc.certificate_of(await file.read(1_000_001))
    except Problem as problem:
        raise Wrong(f"{problem} {problem.fix}", "certificate") from None


def _panel_address(typed: str) -> str:
    """Where the control panel is. The address of any of its pages will do as well."""
    if not typed:
        raise Wrong("Enter the address of the control panel, as administrators type it in their browser.", "panel_address")
    if not typed.lower().startswith(("http://", "https://")):
        raise Wrong("Begin the address with http:// or https://.", "panel_address")
    try:
        parts = urlsplit(Settings.validate_figure_public_base_url(typed))
    except ValueError:
        raise Wrong("This can't be used as an address of the control panel. It takes a name or an IP address, and if needed a port.", "panel_address") from None
    if parts.path.strip("/") and not (parts.path + "/").startswith("/admin/"):
        raise Wrong("The control panel only works directly at a name or IP address, not below a path.", "panel_address")
    return f"{parts.scheme}://{parts.netloc}"


async def _read(form, typed: dict, service: sso.Service | None) -> Connection:
    """What was entered about the service, on top of what is saved."""
    before = service.current if service and service.current else Connection("")
    try:
        address = oidc.address_of(typed["address"])
    except Problem as problem:
        raise Wrong(f"{problem} {problem.fix}", "address") from None
    if not typed["client_id"]:
        raise Wrong(f"Enter the client ID that {brand} got in the service.", "client_id")
    if not typed["name"]:
        raise Wrong("Enter a name for the button, such as Keycloak or your company's name.", "name")
    if any(s.name.casefold() == typed["name"].casefold() and (service is None or s.id != service.id) for s in await sso.services(_store())):
        raise Wrong("There already is a service with this name, and people couldn't tell them apart.", "name")
    try:
        scopes = oidc.scopes_of(typed["scopes"] if "scopes" in form else before.scopes)
    except Problem as problem:
        raise Wrong(str(problem), "scopes") from None
    certificate, file = "" if form.get("clear_certificate") else before.certificate, form.get("certificate")
    if getattr(file, "filename", ""):
        certificate = await _certificate(file)
    secret = str(form.get("secret") or "").strip()
    if not secret and not form.get("clear_secret"):
        secret, used = before.secret, service and service.connection
        if secret and used and secret == used.secret and urlsplit(address).netloc != urlsplit(used.address).netloc:
            raise Wrong(f"Enter the secret for the new address. {brand} only sends the saved one to {urlsplit(used.address).netloc}.", "secret")
    return replace(before, address=address, client_id=typed["client_id"], secret=secret, certificate=certificate, scopes=scopes)


def _kind(address: str) -> str:
    """Whose instructions are probably the right ones."""
    known = {"/realms/": "keycloak", "microsoftonline": "microsoft", "ping": "ping"}
    return next((kind for sign, kind in known.items() if sign in address), "general" if address else "keycloak")


async def _connect(request: Request, service: sso.Service | None = None, typed: dict | None = None, problem: Wrong | None = None, status: int = 200):
    current = service.current if service and service.current else Connection("")
    panel = settings.control_panel_address or str(request.base_url).rstrip("/")
    typed = typed or {"address": current.address, "client_id": current.client_id, "name": service.name if service else "", "scopes": current.scopes, "panel_address": panel}
    return _page(request, "sso_connect.html", status, step="connect", service=service, typed=typed, problem=problem, checked="checked" in request.query_params and not problem,
                 kind=typed.get("help") or _kind(typed["address"]), certificates=_certificates(current.certificate), secret_saved=bool(current.secret),
                 unsaved=not settings.control_panel_address and not problem, panel_return=typed["panel_address"].rstrip("/") + "/admin/signed-in",
                 documents_return=links.address() + "/signed-in" if links.enabled() else "",
                 widgets_return=widgets.address() + "/signed-in" if widgets.address() else "", ready=bool(service) and _tried_out(service))


@router.get("/settings/sign-on/new", response_class=HTMLResponse)
async def new_service(request: Request):
    return await _connect(request)


@router.get("/settings/sign-on/{service_id}/connect", response_class=HTMLResponse)
async def connect_page(request: Request, service_id: int):
    service = await sso.service(_store(), service_id)
    return await _connect(request, service) if service else _to(PAGE)


@router.post("/api/sign-on/connect")
@router.post("/api/sign-on/{service_id}/connect")
async def connect(request: Request, service_id: int | None = None):
    store, form = _store(), await request.form()
    service = await sso.service(store, service_id) if service_id is not None else None
    if service_id is not None and service is None:
        return _to(PAGE)
    typed = {name: str(form.get(name) or "").strip() for name in TYPED}
    try:
        connection, panel = await _read(form, typed, service), _panel_address(typed["panel_address"])
    except Wrong as problem:
        return await _connect(request, service, typed, problem, 422)
    if panel != settings.control_panel_address:
        await change_settings(request, control_panel_address=panel)
    if service is None:
        service = await sso.add_service(store, typed["name"], draft=connection)
        await _admin()._record(request, f"Began to set up signing in with {service.name}")
    else:
        if service.connection and connection != service.current:
            await _admin()._record(request, f"Entered another connection to {service.name}. It isn't in use yet")
        service = await _keep(store, service, connection, name=typed["name"])
    try:
        await oidc.keys(connection, await oidc.describe(connection, newest=0), again=True)
    except Problem as problem:
        field = "certificate" if isinstance(problem, oidc.Untrusted) else "address"
        return await _connect(request, service, typed | {"panel_address": panel}, Wrong(f"{problem} {problem.fix}", field), 422)
    return _to(f"{PAGE}/{service.id}/" + ("try" if form.get("go") == "next" else "connect?checked=1"))


# 2. Try it

@router.get("/settings/sign-on/{service_id}/test")
async def test_sign_in(request: Request, service_id: int, moved: str = ""):
    service, elsewhere = await _step(request, service_id, "try")
    return elsewhere or await sign_in_routes.depart(request, _store(), service, "", purpose="try", moved=bool(moved))


async def _try(request: Request, service: sso.Service, problem: Wrong | None = None, status: int = 200):
    attempt, fields, chosen, found = _attempt(service), [], "", None
    if attempt:
        fields, known = fields_of(attempt.fields), service.current.field
        chosen = known if any(f.name == known for f in fields) else next((f.name for f in fields if f.suggested), "")
        found = groups_in(attempt.fields, chosen or known or "groups")
    trouble = sign_in.troubles.get(service.id) if "problem" in request.query_params else None
    return _page(request, "sso_try.html", status, step="try", service=service, attempt=attempt, fields=fields, chosen=chosen, found=found, problem=problem,
                 trouble=trouble[1] if trouble else None, ready=_tried_out(service), ids=bool(found) and any(is_id(g) for g in found.groups))


@router.get("/settings/sign-on/{service_id}/try", response_class=HTMLResponse)
async def try_page(request: Request, service_id: int):
    service, elsewhere = await _step(request, service_id, "try")
    return elsewhere or await _try(request, service)


@router.post("/api/sign-on/{service_id}/field")
async def choose_field(request: Request, service_id: int):
    service, elsewhere = await _step(request, service_id, "try")
    if elsewhere:
        return elsewhere
    attempt, field = _attempt(service), str((await request.form()).get("field") or "")
    if attempt is None:
        return _to(f"{PAGE}/{service_id}/try")
    if field not in {f.name for f in fields_of(attempt.fields)}:
        return await _try(request, service, Wrong("Choose the field that holds the groups."), 422)
    if field != service.current.field:
        await _keep(_store(), service, replace(service.current, field=field))
    await sso.remember(_store(), service.id, groups_in(attempt.fields, field).groups)
    return _to(f"{PAGE}/{service_id}/map")


# 3. Map groups

def _new_name(group: sso.Group, names: list[str]) -> str:
    """A group that Sauron could get for this one, unless there already is one with that name."""
    name = (group.label or ("" if is_id(group.value) else short(group.value).rpartition("/")[2])).strip()
    return "" if not name or name.upper() == EVERYONE or meant([name]) or suggestion(name, names) or name in names else name


async def rows(store, groups: list[sso.Group]) -> list[dict]:
    """Company groups with what can be chosen for each."""
    known = await store.list_acl_groups(active_only=False)
    active, names = [g.name for g in known if g.active and g.name != EVERYONE], [g.name for g in known]
    return [{"group": g, "names": [n for n in active if n not in g.gives], "like": "" if g.gives else suggestion(g.label or g.value, active) or "",
             "new": _new_name(g, names), "is_id": is_id(g.value)} for g in groups]


def _how_far(groups: list[sso.Group]) -> str:
    without = sum(not g.gives for g in groups)
    return f"{without} of {len(groups)} groups give no access yet. That's fine if they shouldn't." if without else "Every group is mapped." if groups else ""


async def _map(request: Request, service: sso.Service, problem: Wrong | None = None, typed: str = "", status: int = 200):
    groups = await sso.company_groups(_store(), service.id)
    return _page(request, "sso_map.html", status, step="map", service=service, rows=await rows(_store(), groups),
                 how_far=_how_far(groups), problem=problem, typed=typed, ready=True)


@router.get("/settings/sign-on/{service_id}/map", response_class=HTMLResponse)
async def map_page(request: Request, service_id: int):
    service, elsewhere = await _step(request, service_id, "map")
    return elsewhere or await _map(request, service)


@router.post("/api/sign-on/{service_id}/groups")
async def add_group(request: Request, service_id: int):
    service, elsewhere = await _step(request, service_id, "map")
    if elsewhere:
        return elsewhere
    typed = str((await request.form()).get("value") or "")
    try:
        group = await sso.add_company_group(_store(), service_id, typed)
    except sso.Unusable as problem:
        return await _map(request, service, Wrong(str(problem), "value"), typed, 422)
    return _to(f"{PAGE}/{service_id}/map#company-group-{group.id}")


def _named(group: sso.Group) -> str:
    """A company group in the audit log."""
    return f"“{group.label}” ({group.value})" if group.label else f"“{group.value}”"


async def change_group(request: Request, group: sso.Group, service: sso.Service, form) -> sso.Group:
    """Give a company group something, or take it away. Raises Unusable."""
    store, gives, changes = _store(), list(group.gives), {}
    if add := str(form.get("add") or ""):
        if add.startswith("new:"):
            add = add.removeprefix("new:")
            if add != _new_name(group, [g.name for g in await store.list_acl_groups(active_only=False)]):
                raise sso.Unusable(f"The group “{add}” can't be created here.")
            await store.add_acl_group(name=add, display_name=add, description=f"For {group.shown} at {service.name}")
            await _admin()._record(request, f"Created the group {add}")
        gives.append(add)
    if drop := form.get("drop"):
        gives = [name for name in gives if name != drop]
    if gives != group.gives:
        changes["gives"] = gives
    if "label" in form:
        changes["label"] = str(form["label"])
    changed = await sso.map_group(store, group.id, **changes)
    if changed.gives != group.gives:
        await _admin()._record(request, f"{_named(changed)} at {service.name} now gives {', '.join(changed.gives) or 'nothing'}")
    return changed


@router.post("/api/sign-on/groups/{group_id}")
async def map_group(request: Request, group_id: int):
    store = _store()
    group = await sso.company_group(store, group_id)
    service = await sso.service(store, group.service_id) if group else None
    if service is None:
        return HTMLResponse(_admin()._said("This group isn't there any more. Reload the page.", False), 404)
    problem = None
    try:
        group = await change_group(request, group, service, await request.form())
    except sso.Unusable as wrong:
        problem = str(wrong)
    if "HX-Request" not in request.headers and not problem:
        return _to(f"{PAGE}/{service.id}/map#company-group-{group_id}")
    page = _page(request, "sso_map_row.html", 422 if problem else 200, row=(await rows(store, [group]))[0], row_problem=problem)
    page.headers["HX-Trigger"] = json.dumps({"mapped": {"text": _how_far(await sso.company_groups(store, service.id))}})  # sso.js shows it
    return page


# 4. Switch on

async def _switch(request: Request, service: sso.Service, chosen: set[int] | None = None, problem: Wrong | None = None, status: int = 200):
    mine = set(_mine(request, service))
    groups = sorted(await sso.company_groups(_store(), service.id), key=lambda g: g.value not in mine)
    chosen = {g.id for g in groups if g.panel} if chosen is None else chosen
    return _page(request, "sso_switch.html", status, step="switch", service=service, groups=groups, mine=mine, chosen=chosen, problem=problem, ready=True,
                 keeps=any(g.id in chosen and g.value in mine for g in groups), emergency=settings.emergency_account, account=settings.admin_username,
                 known_password=built_in_password())


@router.get("/settings/sign-on/{service_id}/switch", response_class=HTMLResponse)
async def switch_page(request: Request, service_id: int):
    service, elsewhere = await _step(request, service_id, "switch")
    return elsewhere or await _switch(request, service)


@router.post("/api/sign-on/{service_id}/switch")
async def switch_on(request: Request, service_id: int):
    service, elsewhere = await _step(request, service_id, "switch")
    if elsewhere:
        return elsewhere
    store, mine = _store(), _mine(request, service)
    chosen = {int(i) for i in (await request.form()).getlist("panel") if str(i).isdecimal()}
    groups = await sso.company_groups(store, service_id)
    if not any(g.id in chosen and g.value in mine for g in groups):
        return await _switch(request, service, chosen, Wrong("Choose at least one group that you are in yourself. Otherwise you would lock yourself out.", "panel"), 422)
    if settings.emergency_account and built_in_password():
        return await _switch(request, service, chosen, Wrong(f"The emergency account still has the password that everybody can read in {brand}'s program code.", "password"), 422)
    for group in groups:
        if (group.id in chosen) != group.panel:
            await sso.map_group(store, group.id, panel=group.id in chosen)
            await _admin()._record(request, f"{_named(group)} at {service.name} {'now' if group.id in chosen else 'no longer'} opens the control panel")
    before, now = service.connection, service.current
    if before and before.address != now.address:  # Whoever is signed in there was known by an ID of the old address.
        await sso.end_signed_in(store, service_id=service_id)
    await sso.change_service(store, service_id, connection=now, draft=None, state="on")
    if service.state != "on":
        await _admin()._record(request, f"Switched on signing in with {service.name}")
    elif before != now:
        await _admin()._record(request, f"Switched signing in with {service.name} over to the new connection")
    return _to(f"{PAGE}?on={service_id}")


# After a mistake, the browser is at the address of the form.
@router.get("/api/sign-on/{rest:path}")
async def back_to_the_page(rest: str):
    return _to(PAGE)
