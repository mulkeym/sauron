"""Settings → My documents: the address of the page where managing groups look after files.

A plain form, so it also works where the administrator's browser reaches nothing but Sauron.
"""
from __future__ import annotations

import ipaddress
import re
import secrets
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError

from src.config import Settings, diagram_environment_values, settings
from src.documents_page import links

router = APIRouter()
ADDRESS, SECRET, LARGEST = "figure_public_base_url", "figure_link_signing_secret", "documents_page_max_mb"
PAGE = "/admin/settings/my-documents"


class Wrong(ValueError):
    def __init__(self, text: str, field: str = "address"):
        super().__init__(text)
        self.field = field


def shown() -> dict:
    """What any page of the control panel may say about it."""
    # With the final slash: proxies are often told to pass on only what is below /my-documents/.
    return {"on": links.enabled(), "url": links.address() + "/" if settings.figure_public_base_url else "", "settings_url": PAGE}


def _only_here(address: str) -> bool:
    host = urlsplit(address).hostname or ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost" or host.endswith(".localhost")
    return ip.is_loopback or ip.is_unspecified


def _address(typed: str) -> str:
    """The address of Sauron. The whole address of the page will do as well."""
    address = typed.strip().rstrip("/").removesuffix(links.PATH)
    if not address:
        return ""
    if not re.match(r"https?:", address, re.I):
        raise Wrong("Begin the address with http:// or https://, for example http://sauron.example.org:8880.")
    try:
        return Settings.validate_figure_public_base_url(address)
    except ValueError:
        raise Wrong("This can't be used as an address. It takes a name or an IP address, and if needed a port and a path. It can't "
                    "have spaces, a question mark or a user name.") from None


async def context(store, typed: str | None = None, problem: Wrong | None = None, saved: bool = False) -> dict:
    from src.admin.settings_catalog import configured_values
    datasets = await store.list_datasets(active_only=False)
    address = settings.figure_public_base_url
    return {"my_documents": shown(), "from_environment": ADDRESS in diagram_environment_values(),
            "typed": configured_values()[ADDRESS] if typed is None else typed, "problem": problem, "saved": saved,
            "only_here": bool(address) and _only_here(address), "open_to_read": address.startswith("http:"),
            "managed": any(d.managing_groups for d in datasets), "originals": bool(settings.source_originals_dir)}


def _save(form) -> None:
    from src.admin.settings_catalog import apply_live, configured_values, persist_settings, prepare_update
    environment, changes = diagram_environment_values(), {}
    if str(form.get(LARGEST) or "").strip():
        changes[LARGEST] = form[LARGEST]
    if ADDRESS not in environment and "address" in form:
        changes[ADDRESS] = _address(str(form["address"]))
    address = environment.get(ADDRESS) or changes.get(ADDRESS)
    if address and not (environment.get(SECRET) or configured_values()[SECRET]):
        changes[SECRET] = secrets.token_urlsafe(32)
    try:
        values = prepare_update(changes)
    except ValidationError:
        raise Wrong("The largest upload has to be a whole number from 1 to 102400.", "largest") from None
    persist_settings(values)
    apply_live(values)


@router.get("/api/settings/my-documents")
async def back_to_the_page():
    """After a mistake, the browser is at the address of the form."""
    return RedirectResponse(PAGE, 303)


@router.post("/api/settings/my-documents")
async def save_my_documents(request: Request):
    from src.admin import routes  # it includes this router
    form = await request.form()
    try:
        _save(form)
    except Wrong as problem:
        page = await context(routes.get_metadata_store(), str(form.get("address") or ""), problem)
        return routes.templates.TemplateResponse(request, "settings_my_documents.html",
                                                 {"settings": settings, "active": "my-documents"} | page, status_code=422)
    return RedirectResponse(PAGE + "?saved=1", 303)
