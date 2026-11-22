"""API-key auth for REST and MCP (on when DOCAI_API_KEY is set) plus the edge middleware for internet exposure.

Keys: DOCAI_API_KEY is the bootstrap admin key; named keys live hashed in ops.api_keys (`docai keys create`).
Scopes: read (GETs and read-only POSTs like /search) < write (everything else, and MCP, which has write tools)
< admin (/keys). The browser cookie set by the web UI is only accepted on GET/HEAD (file previews, plain links).
"""
import hashlib
import hmac
import secrets
import time
from http.cookies import SimpleCookie
from urllib.parse import unquote

from starlette.responses import JSONResponse

from .config import settings

OPEN_PATHS = {"/health"}
SCOPES = {"read": 1, "write": 2, "admin": 3}
READ_POSTS = {"/search", "/search/compact", "/documents", "/clauses", "/listings/check"}


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key() -> str:
    return "dk_" + secrets.token_urlsafe(30)


def needed_scope(method: str, path: str) -> str:
    if path == "/keys" or path.startswith("/keys/"):
        return "admin"
    if path == "/mcp" or path.startswith("/mcp/"):
        return "write"
    if method in ("GET", "HEAD", "OPTIONS") or path in READ_POSTS:
        return "read"
    return "write"


def _db_key(given: str) -> dict | None:
    """Named key lookup on every request (so revocation is immediate); last_used_at written at most once a minute."""
    try:
        from .db import conn
        with conn() as c:
            row = c.execute("""SELECT id, name, scope, last_used_at < now() - interval '1 minute'
                                      OR last_used_at IS NULL AS stale
                               FROM ops.api_keys WHERE key_hash=%s AND revoked_at IS NULL""", (hash_key(given),)).fetchone()
            if row and row["stale"]:
                c.execute("UPDATE ops.api_keys SET last_used_at=now() WHERE id=%s", (row["id"],))
    except Exception:
        return None
    return {"name": row["name"], "scope": row["scope"]} if row else None


def forget_cache() -> None:      # no cache any more; kept for callers
    pass


def identify(headers: dict, method: str = "GET") -> dict | None:
    """{name, scope} for the key in the request, {name:'open', scope:'admin'} when auth is off, None when invalid."""
    key = settings().api_key
    if not key:
        return {"name": "open", "scope": "admin"}
    given = headers.get("x-api-key") or ""
    auth = headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        given = auth[7:].strip()
    if not given and method in ("GET", "HEAD") and headers.get("cookie"):   # web UI: plain links / iframes
        c = SimpleCookie()
        try:
            c.load(headers["cookie"])
        except Exception:
            pass
        given = unquote(c["docai_key"].value) if "docai_key" in c else ""
    if not given:
        return None
    if hmac.compare_digest(given.encode(), key.encode()):
        return {"name": "admin", "scope": "admin"}
    return _db_key(given)


def _key_ok(headers) -> bool:          # kept for callers that only need yes/no
    return identify(headers) is not None


def _headers(scope) -> dict:
    return {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}


class ApiKeyMiddleware:
    """Pure ASGI middleware (works for FastAPI and the MCP streamable-HTTP app, including streaming)."""

    def __init__(self, app, open_paths: set[str] | None = None):
        self.app = app
        self.open_paths = OPEN_PATHS if open_paths is None else open_paths

    async def __call__(self, scope, receive, send):
        # /.well-known/* stays open (404): a 401 there makes MCP clients start an OAuth sign-in docai doesn't offer
        if scope["type"] == "http" and scope["path"] not in self.open_paths and scope["method"] != "OPTIONS" \
                and not scope["path"].startswith("/.well-known/"):
            who = identify(_headers(scope), scope["method"])
            if who is None:
                await JSONResponse({"detail": "missing or invalid API key"}, status_code=401)(scope, receive, send)
                return
            need = needed_scope(scope["method"], scope["path"])
            if SCOPES[who["scope"]] < SCOPES[need]:
                await JSONResponse({"detail": f"key '{who['name']}' has scope {who['scope']}, needs {need}"},
                                   status_code=403)(scope, receive, send)
                return
            scope.setdefault("state", {})["docai_key"] = who["name"]
        await self.app(scope, receive, send)


class RateLimitMiddleware:
    """Fixed one-minute window per key name (or client IP). In-process: each server replica counts on its own."""

    def __init__(self, app, open_paths: set[str] | None = None):
        self.app = app
        self.open_paths = OPEN_PATHS if open_paths is None else open_paths
        self.windows: dict[str, tuple[int, int]] = {}

    async def __call__(self, scope, receive, send):
        limit = settings().rate_limit_per_minute
        if scope["type"] == "http" and limit and scope["path"] not in self.open_paths:
            who = (scope.get("state") or {}).get("docai_key")
            if who in (None, "open"):                     # auth off: one bucket per client address
                who = "ip:" + (scope.get("client") or ("?",))[0]
            minute = int(time.time() // 60)
            w, n = self.windows.get(who, (minute, 0))
            n = n + 1 if w == minute else 1
            self.windows[who] = (minute, n)
            if len(self.windows) > 10000:
                self.windows = {k: v for k, v in self.windows.items() if v[0] == minute}
            if n > limit:
                await JSONResponse({"detail": f"rate limit {limit}/min exceeded"}, status_code=429,
                                   headers={"Retry-After": str(60 - int(time.time()) % 60)})(scope, receive, send)
                return
        await self.app(scope, receive, send)


class BodyLimitMiddleware:
    """413 for bodies over DOCAI_MAX_BODY_MB (by Content-Length, and counted for chunked uploads)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = int(settings().max_body_mb * 1024 * 1024)
        cl = _headers(scope).get("content-length")
        too_big = JSONResponse({"detail": f"request body over {settings().max_body_mb:g} MB"}, status_code=413)
        if cl and cl.isdigit() and int(cl) > limit:
            return await too_big(scope, receive, send)
        seen = 0

        async def counted():
            nonlocal seen
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > limit:
                    raise _TooBig
            return msg
        try:
            await self.app(scope, counted, send)
        except _TooBig:
            await too_big(scope, receive, send)


class _TooBig(Exception):
    pass


class VersionPrefixMiddleware:
    """/v1/... is the stable address for outside integrations; it serves the same routes as the unprefixed paths."""

    def __init__(self, app, prefix: str = "/v1"):
        self.app = app
        self.prefix = prefix

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (scope["path"] == self.prefix or scope["path"].startswith(self.prefix + "/")):
            scope = dict(scope)
            scope["path"] = scope["path"][len(self.prefix):] or "/"
            if scope.get("raw_path"):
                scope["raw_path"] = scope["raw_path"][len(self.prefix):] or b"/"
        await self.app(scope, receive, send)


# ── named keys (CLI `docai keys …`, REST /keys with an admin key) ──
def create_key(name: str, scope: str = "read") -> dict:
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
    from .db import conn
    key = new_key()
    with conn() as c:
        if c.execute("SELECT 1 FROM ops.api_keys WHERE name=%s", (name,)).fetchone():
            raise ValueError(f"a key named {name!r} exists (revoke it first)")
        row = c.execute("""INSERT INTO ops.api_keys (name, key_hash, prefix, scope) VALUES (%s,%s,%s,%s)
                           RETURNING id, name, scope, prefix, created_at""", (name, hash_key(key), key[:8], scope)).fetchone()
    return {**row, "key": key, "note": "shown once; store it now"}


def list_keys() -> list[dict]:
    from .db import conn
    with conn() as c:
        return c.execute("""SELECT id, name, scope, prefix, created_at, last_used_at, revoked_at
                            FROM ops.api_keys ORDER BY revoked_at NULLS FIRST, name""").fetchall()


def revoke_key(key_id: int | None = None, name: str | None = None) -> dict:
    from .db import conn
    with conn() as c:
        row = c.execute("""UPDATE ops.api_keys SET revoked_at=now()
                           WHERE (id=%s OR name=%s) AND revoked_at IS NULL RETURNING id, name""", (key_id, name)).fetchone()
    if not row:
        raise LookupError("no active key with that id/name")
    forget_cache()
    return {**row, "revoked": True}
