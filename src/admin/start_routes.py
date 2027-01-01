"""The page at Sauron's bare address. More people look after files than administer Sauron, so it offers both."""
from __future__ import annotations

from fastapi import APIRouter, Request

from src.admin.sign_in_routes import _page, _to
from src.documents_page import links

router = APIRouter()


@router.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
async def start(request: Request):
    return _page(request, "start.html") if links.front() else _to("/admin/")
