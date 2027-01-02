# src/mcp/auth.py
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from urllib.parse import unquote

import jwt

from src.branding import brand, branded
from src.auth.api_key import validate_api_key
from src.auth.jwt import decode_token
from src.config import settings


class MCPAuthenticationError(ValueError):
    """Authentication failure with an HTTP status suitable for the MCP route."""

    def __init__(self, message: str, status_code: int = 401):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class MCPContext:
    username: str
    groups: list[str]
    api_key: str
    agent_id: str = ""
    identity_source: str = "sauron-jwt"
    no_access: str = ""  # what to tell somebody whose company groups give nothing


def _normalise_headers(headers: dict) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in headers.items()}


def _parse_groups(value: str) -> list[str]:
    """Parse OpenWebUI's comma-separated group-name template safely.

    OpenWebUI joins the names with commas, then percent-encodes non-ASCII
    characters. Split first so an encoded comma cannot add a group.
    """
    names = (unquote(group).strip() for group in value.split(","))
    return list(dict.fromkeys(name for name in names if name))


def _openwebui_groups(headers: dict[str, str]) -> list[str]:
    groups = _parse_groups(headers.get(settings.mcp_openwebui_groups_header.lower(), ""))
    if not settings.mcp_openwebui_allow_all_group:
        groups = [group for group in groups if group != "ALL"]
    return groups


def _decode_openwebui_identity(token: str) -> dict:
    secret = settings.mcp_openwebui_jwt_secret
    if not secret:
        raise MCPAuthenticationError(
            f"OpenWebUI identity forwarding is not configured on {brand}"
        )
    try:
        return jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            issuer="open-webui",
            leeway=30,
            options={"require": ["sub", "iss", "iat", "exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise MCPAuthenticationError("OpenWebUI identity token has expired") from exc
    except jwt.InvalidTokenError as exc:
        raise MCPAuthenticationError("Invalid OpenWebUI identity token") from exc


def extract_mcp_context(headers: dict) -> MCPContext:
    """Resolve the application and user identity for one MCP HTTP request.

    Supported user identities:
    * Sauron's own Bearer JWT, used by direct Sauron clients.
    * OpenWebUI's signed X-OpenWebUI-User-Jwt forwarding token. OpenWebUI group
      names arrive in a separately configured templated header because its
      forwarded JWT intentionally does not contain group claims.
    * Explicitly enabled trusted OpenWebUI username/group headers, for clients
      that have not configured signed identity forwarding.

    A valid Sauron application API key is required in every case. This means
    forwarded OpenWebUI group headers are trusted only from a client that also
    possesses the dedicated application credential.
    """
    headers = _normalise_headers(headers)
    api_key = headers.get("x-api-key", "")
    if not api_key or not validate_api_key(api_key):
        raise MCPAuthenticationError("Invalid or missing API key", status_code=403)

    openwebui_token = headers.get("x-openwebui-user-jwt", "")
    if "x-openwebui-user-jwt" in headers:
        payload = _decode_openwebui_identity(openwebui_token)
        username = payload.get("email") or payload.get("name") or payload["sub"]
        return MCPContext(
            username=str(username),
            groups=_openwebui_groups(headers),
            api_key=api_key,
            agent_id=str(payload["sub"]),
            identity_source="openwebui-jwt",
        )

    auth_header = headers.get("authorization", "")
    # A supplied credential must pass validation. Never fall back to unsigned
    # headers after a missing/expired/invalid signed token in either header.
    if "authorization" not in headers and settings.mcp_openwebui_trust_headers:
        username = headers.get(settings.mcp_openwebui_username_header.lower(), "").strip()
        # Keep existing OpenWebUI connector headers working after the upstream
        # default changes to X-Sauron-Username. An explicitly configured custom
        # header is authoritative and never falls back to a different name.
        if not username and settings.mcp_openwebui_username_header.lower() == "x-sauron-username":
            username = headers.get("x-openwebui-user-name", "").strip()
        if not username:
            raise MCPAuthenticationError("Missing OpenWebUI username header")
        return MCPContext(
            username=username,
            groups=_openwebui_groups(headers),
            api_key=api_key,
            agent_id=headers.get("x-openwebui-user-id", "").strip() or username,
            identity_source="openwebui-headers",
        )
    if not auth_header.startswith("Bearer "):
        raise MCPAuthenticationError("Missing Bearer token")
    token = auth_header.removeprefix("Bearer ")
    try:
        user = decode_token(token)
    except ValueError as exc:
        raise MCPAuthenticationError(str(exc)) from exc
    return MCPContext(
        username=user.username,
        groups=list(user.groups),
        api_key=api_key,
        identity_source="sauron-jwt",
    )


NO_SIGN_IN = ("Sauron needs your own sign-in with each question, and none came with this one. "
              "Sign out of the program that you ask with, and sign in there again with your company account.")


def _forwarded_name(headers: dict[str, str]) -> str:
    """What the program calls the person. Only good for a list, because nobody has checked it."""
    names = (settings.mcp_openwebui_username_header, "x-sauron-username", "x-openwebui-user-email", "x-openwebui-user-name")
    return next((name for name in (headers.get(n.lower(), "").strip() for n in names) if name), "")


def _as_header(subject: str) -> str:
    """The ID of a person, in a form that every header can carry."""
    good = subject.isascii() and subject.isprintable() and len(subject) <= 200
    return subject if good else hashlib.sha256(subject.encode()).hexdigest()


async def identify(headers: dict) -> MCPContext:
    """Who asks. Everybody can read the datasets that are open to everyone, also without any group."""
    from src.api.routes_ingest import get_metadata_store
    from src.datasets.everyone import with_open
    context = await _identify(headers)
    context.groups = await with_open(get_metadata_store(), context.groups)
    if context.groups:
        context.no_access = ""
    return context


async def _identify(headers: dict) -> MCPContext:
    """Who asks, like extract_mcp_context, and also by the sign-in of a company account that a program hands on.

    Until an administrator requires these, they are only counted, and what Open WebUI says about people is what counts.
    Afterwards nothing else does, except Sauron's own signed tokens.
    """
    from src.api.routes_ingest import get_metadata_store
    from src.sso import store as sso, tokens
    from src.sso.oidc import Problem
    headers = _normalise_headers(headers)
    api_key = headers.get("x-api-key", "")
    if not api_key or not validate_api_key(api_key):
        raise MCPAuthenticationError("Invalid or missing API key", status_code=403)
    kind, _, token = headers.get("authorization", "").partition(" ")
    token = token.strip() if kind.lower() == "bearer" else ""
    if token and tokens.is_own(token):
        # Alone, because names from Open WebUI would otherwise go first.
        return extract_mcp_context({k: v for k, v in headers.items() if k != "x-openwebui-user-jwt"} if settings.require_own_sign_in else headers)
    store, name = get_metadata_store(), _forwarded_name(headers)

    if not settings.require_own_sign_in:
        if "authorization" not in headers:
            context = extract_mcp_context(headers)
        else:
            others = {k: v for k, v in headers.items() if k != "authorization"}
            named = "x-openwebui-user-jwt" in headers or settings.mcp_openwebui_trust_headers
            context = extract_mcp_context(others if named and await sso.services(store) else headers)
        tokens.count(store, context.username, token)
        return context

    if not token:
        tokens.count(store, name)
        raise MCPAuthenticationError(branded(NO_SIGN_IN))
    try:
        asking = await tokens.read(store, token)
    except Problem as problem:
        tokens.count(store, name, came=problem)
        raise MCPAuthenticationError(f"{brand} can't use your sign-in. {problem} {problem.fix}".strip()) from None
    tokens.count(store, name or asking.name, came=asking)
    told = (f"You're signed in as {asking.name}, but none of your groups gives you access to documents in {brand} yet. "
            # Indented, so that chat programs show the names of the groups letter by letter.
            f"Send this to your administrator:\n\n    {' '.join(asking.no_access.split())}") if asking.no_access else ""
    return MCPContext(username=asking.name, groups=asking.groups, api_key=api_key, agent_id=_as_header(asking.subject),
                      identity_source="sign-in", no_access=told)


def mcp_llm_session_kwargs() -> dict:
    """Session headers + agent id from the current MCP HTTP request, if any."""
    try:
        from fastmcp.server.dependencies import get_http_request
        ctx = current_mcp_context()
        req = get_http_request()
        return {
            "session_headers": getattr(req, "headers", None),
            "agent_id": ctx.agent_id or ctx.username,
        }
    except Exception:
        return {}


def current_mcp_context() -> MCPContext:
    """Return identity stored by MCPAuthenticationMiddleware for this call."""
    from fastmcp.server.dependencies import get_http_request

    try:
        request = get_http_request()
    except RuntimeError as exc:
        raise MCPAuthenticationError(
            f"Authenticated HTTP transport is required for {brand} MCP tools"
        ) from exc
    context = getattr(request.state, "mcp_context", None)
    if not isinstance(context, MCPContext):
        raise MCPAuthenticationError("MCP request identity is unavailable")
    return context
