"""Optional API-key check for REST and MCP (enabled when DOCAI_API_KEY is set)."""
import hmac
from http.cookies import SimpleCookie
from urllib.parse import unquote

from starlette.responses import JSONResponse

from .config import settings

OPEN_PATHS = {"/health"}


def _key_ok(headers) -> bool:
    key = settings().api_key
    if not key:
        return True
    given = headers.get("x-api-key") or ""
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        given = auth[7:].strip()
    if not given and headers.get("cookie"):   # the web UI sets it so plain links / iframes (file previews) work
        c = SimpleCookie()
        try:
            c.load(headers["cookie"])
        except Exception:
            pass
        given = unquote(c["docai_key"].value) if "docai_key" in c else ""
    return hmac.compare_digest(given.encode(), key.encode())


class ApiKeyMiddleware:
    """Pure ASGI middleware (works for FastAPI and the MCP streamable-HTTP app, including streaming)."""

    def __init__(self, app, open_paths: set[str] | None = None):
        self.app = app
        self.open_paths = OPEN_PATHS if open_paths is None else open_paths

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] not in self.open_paths:
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            if not _key_ok(headers):
                await JSONResponse({"detail": "missing or invalid API key"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)
