"""Deny unauthenticated requests before routing, including mounted apps."""
import re
from urllib.parse import quote, urlsplit

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from src.auth.api_key import validate_api_key


def same_origin(source: str, target: str) -> bool:
    def origin(url: str):
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return None
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        return parsed.scheme, parsed.hostname, port

    try:
        source_origin = origin(source)
        return source_origin is not None and source_origin == origin(target)
    except ValueError:
        return False


def from_here(source: str, connection: HTTPConnection) -> bool:
    """Whether a request comes from a page of this control panel. A proxy in front may encrypt or change the host, so
    that Sauron sees another address than the browser."""
    from src.config import settings
    saved = settings.control_panel_address
    return (same_origin(source, str(connection.url)) or bool(saved) and same_origin(source, saved)
            or source.lower() == "https://" + connection.headers.get("host", "").lower())


# What the control panel shows to people who aren't signed in.
SIGN_IN = re.compile(r"/admin/(login|emergency|signed-in|sign-in/\d+)")


class EndpointAuthenticationMiddleware:
    """Admin sessions are confined to /admin; service endpoints require keys.

    The page to start from, the pages to sign in, the icon for browser tabs and read-only admin assets are public; one exact PNG link route
    delegates authorization to its expiring-signature verifier, and the page
    "My documents" to the sessions that its one-time links open. Chat widgets
    check their visitors themselves too. CORS
    preflight responses are handled by the outer CORSMiddleware, which never
    dispatches them to application endpoints. Pure ASGI preserves streaming
    and MCP/LLM ContextVars.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        connection = HTTPConnection(scope)
        path = scope["path"]
        root = scope.get("root_path", "").rstrip("/")
        if root and (path == root or path.startswith(root + "/")):
            path = path[len(root):]
        method = scope.get("method", "")
        from src.figures.links import LINK_PATH, TOKEN_ROUTE_PATTERN
        if (scope["type"] == "http" and method in {"GET", "HEAD"}
                and re.fullmatch(re.escape(LINK_PATH) + TOKEN_ROUTE_PATTERN, path)):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and path == "/favicon.ico" and method in {"GET", "HEAD"}:
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and path == "/" and method in {"GET", "HEAD"}:
            # It only leads to the two places below, which check for themselves who comes.
            await self.app(scope, receive, send)
            return
        from src.documents_page import links as documents_page
        if scope["type"] == "http" and (path == documents_page.PATH or path.startswith(documents_page.PATH + "/")):
            # The page "My documents" has sessions of its own. Its routes check them.
            await self.app(scope, receive, documents_page.private(send))
            return
        from src.widgets import address as widgets
        if scope["type"] == "http" and (path == widgets.PATH or path.startswith(widgets.PATH + "/")):
            # Chats on other websites. Their routes check who asks.
            from src.widgets.packed import packed
            await packed(self.app, scope, receive, widgets.private(send))
            return
        is_admin = path == "/admin" or path.startswith("/admin/")

        if is_admin:
            # Cookies never authorize cross-origin API reads or writes, even
            # from origins allowed by the service API's CORS policy. Ordinary
            # top-level GET navigation may have an external Referer.
            source = connection.headers.get("origin")
            if source is None and method not in {"GET", "HEAD", "OPTIONS"}:
                source = connection.headers.get("referer")
            if source is not None and not from_here(source, connection):
                await self._reject(scope, receive, send, 403, "Cross-origin admin request denied")
                return

            public_login = SIGN_IN.fullmatch(path) and method in {"GET", "HEAD", "POST"}
            public_asset = path.startswith("/admin/static/") and method in {"GET", "HEAD"}
            if not (public_login or public_asset):
                from src.admin import sign_in_routes

                connection.state.person = await sign_in_routes.person_here(connection)
                if connection.state.person is None:
                    is_admin_api = path == "/admin/api" or path.startswith("/admin/api/")
                    if method in {"GET", "HEAD"} and not is_admin_api:
                        query = scope.get("query_string", b"").decode("latin-1")
                        wanted = path + ("?" + query if query else "")
                        login = root + "/admin/login" + ("" if wanted in ("/admin", "/admin/") else "?next=" + quote(wanted, safe="/"))
                        await RedirectResponse(login, status_code=302)(scope, receive, send)
                    else:
                        await self._reject(scope, receive, send, 401, "Admin login required")
                    return
        else:
            key = connection.headers.get("x-api-key", "")
            # OpenAI SDKs send their application key as Bearer. JWTs remain
            # user identity only: they never satisfy this application gate.
            if not key and (path == "/v1" or path.startswith("/v1/")):
                scheme, _, credential = connection.headers.get("authorization", "").partition(" ")
                if scheme.lower() == "bearer":
                    key = credential
            if not validate_api_key(key):
                await self._reject(scope, receive, send, 403, "Invalid or missing API key")
                return

        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send, status: int, detail: str) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)
