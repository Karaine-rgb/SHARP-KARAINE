"""One password for the whole tool.

Set APP_PASSWORD (a Railway variable) and every page, API call, download and the live connection needs a signed-in device; only the
sign-in page and the files a browser fetches to draw and install the app are open. Without the variable nothing changes, and the
dashboard says so in a red bar.

Nothing is stored: a signed-in device holds a cookie that is signed with a key made from the password. Changing the password (Railway
restarts the service) therefore signs every device out.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from collections import deque
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect, Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

logger = logging.getLogger("auth")

COOKIE = "sk_session"
SESSION_SECONDS = 90 * 86400          # renewed while the app is in use, so a phone in regular use stays signed in
RENEW_AFTER = 86400
SHORT_PASSWORD = 10
WINDOW = 15 * 60                      # wrong passwords are counted over this many seconds
MAX_PER_CLIENT, MAX_TOTAL = 8, 60     # the total holds even when an attacker changes address; signed-in devices are never affected
MAX_BODY = 4096

OPEN_PATHS = {"/login", "/logout", "/healthz", "/manifest.webmanifest", "/favicon.ico"}
OPEN_PREFIXES = ("/static/icons/", "/static/fonts/")


class Attempts:
    """Wrong passwords in the last WINDOW seconds, in memory."""

    def __init__(self) -> None:
        self.failed: deque[tuple[float, str]] = deque()

    def wait(self, client: str, now: float | None = None) -> int:
        """Seconds until this client may try again; 0 when it may try now."""
        now = time.time() if now is None else now
        while self.failed and self.failed[0][0] <= now - WINDOW:
            self.failed.popleft()
        mine = [t for t, c in self.failed if c == client]
        until = 0.0
        if len(mine) >= MAX_PER_CLIENT:
            until = mine[-MAX_PER_CLIENT] + WINDOW
        if len(self.failed) >= MAX_TOTAL:
            until = max(until, self.failed[-MAX_TOTAL][0] + WINDOW)
        return max(0, int(until - now) + 1) if until else 0

    def add(self, client: str, now: float | None = None) -> None:
        self.failed.append((time.time() if now is None else now, client))


class Auth:
    def __init__(self, password: str | None) -> None:
        self.password = (password or "").strip()
        self.attempts = Attempts()
        # A slow hash: whoever gets hold of a cookie cannot cheaply try out passwords against its signature.
        self.key = hashlib.scrypt(self.password.encode(), salt=b"sharp-karaine/session/v1", n=2**14, r=8, p=1, dklen=32) if self.password else b""
        if not self.password:
            logger.warning("APP_PASSWORD is not set: anyone with the link can use this tool")

    @property
    def enabled(self) -> bool:
        return bool(self.password)

    def check(self, given: str) -> bool:
        return self.enabled and hmac.compare_digest(given.strip().encode(), self.password.encode())

    def _sign(self, body: str) -> str:
        return hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()

    def issue(self, now: float | None = None) -> str:
        body = f"{int((time.time() if now is None else now) + SESSION_SECONDS)}.{secrets.token_hex(8)}"
        return f"{body}.{self._sign(body)}"

    def expires(self, token: str | None, now: float | None = None) -> int | None:
        """When a session ends; None if it is not valid (any more)."""
        body, _, sig = (token or "").rpartition(".")
        if not self.enabled or not body or not hmac.compare_digest(sig.encode(), self._sign(body).encode()):
            return None
        until = int(body.split(".")[0])
        return until if until > (time.time() if now is None else now) else None


def is_open(path: str) -> bool:
    return path in OPEN_PATHS or (path.startswith(OPEN_PREFIXES) and ".." not in path)


def _cookie(headers: Headers) -> str | None:
    try:
        jar = SimpleCookie(headers.get("cookie", ""))
    except CookieError:
        return None
    return jar[COOKIE].value if COOKIE in jar else None


def _is_https(scope, headers: Headers) -> bool:
    return scope.get("scheme") in ("https", "wss") or headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"


def _from_another_site(method: str | None, headers: Headers) -> bool:
    """Another website making the browser send a request here. Opening a link to the tool is fine."""
    return headers.get("sec-fetch-site") in ("cross-site", "same-site") and not (method == "GET" and headers.get("sec-fetch-mode") == "navigate")


def _cookie_header(value: str, max_age: int, https: bool) -> str:
    return f"{COOKIE}={value}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if https else "")


def client_id(request: Request) -> str:
    """Who is trying a password. Behind Railway's proxy the socket address is the proxy's, so the address the proxy adds last is used."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    return request.headers.get("x-real-ip") or forwarded or (request.client.host if request.client else "?")


class AuthMiddleware:
    """Everything that is not listed as open needs a session: a new route is covered without anyone having to think of it."""

    def __init__(self, app, auth: Auth, build=lambda: "") -> None:
        self.app, self.auth, self.build = app, auth, build

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers, path = Headers(scope=scope), scope["path"]
        until = self.auth.expires(_cookie(headers)) if self.auth.enabled else None
        refused = None
        if _from_another_site(scope.get("method"), headers):
            refused = JSONResponse({"detail": "Request from another site refused."}, 403)
        elif self.auth.enabled and until is None and not is_open(path):
            wants_page = scope.get("method") == "GET" and not path.startswith(("/api", "/static")) and "text/html" in headers.get("accept", "")
            refused = RedirectResponse("/login", 303) if wants_page else JSONResponse({"detail": "Signed out. Sign in again."}, 401)
        if scope["type"] == "websocket":
            if refused is not None:
                await receive()
                return await send({"type": "websocket.close", "code": 1008})
            return await self.app(scope, receive, send)

        renew = until is not None and path != "/logout" and until - time.time() < SESSION_SECONDS - RENEW_AFTER

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                h = MutableHeaders(scope=message)
                h["X-Content-Type-Options"] = "nosniff"
                h["X-Frame-Options"] = "DENY"
                h["Referrer-Policy"] = "same-origin"          # the sites that Ask AI links to never learn this address
                h["X-Robots-Tag"] = "noindex, nofollow"
                h.setdefault("Cache-Control", "no-cache" if path.startswith("/static/") and message["status"] < 400 else "no-store")
                if path == "/" or path.startswith("/static/"):
                    h["X-Build"] = self.build()
                if renew:
                    h.append("Set-Cookie", _cookie_header(self.auth.issue(), SESSION_SECONDS, _is_https(scope, headers)))
            await send(message)

        await (refused or self.app)(scope, receive, send_with_headers)


async def _body(request: Request) -> bytes | None:
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > MAX_BODY:
            return None
    return data


def login_response(page: str, error: str = "", status: int = 200) -> Response:
    return HTMLResponse(page.replace("<!--ERROR-->", f'<p class="error" role="alert">{error}</p>' if error else ""), status)


async def sign_in(request: Request, auth: Auth, page: str) -> Response:
    """The sign-in form was sent."""
    if not auth.enabled:
        return RedirectResponse("/", 303)
    who = client_id(request)
    wait = auth.attempts.wait(who)
    if wait:
        return login_response(page, f"Too many wrong passwords. Try again in {-(-wait // 60)} min.", 429)
    try:
        body = await _body(request)
    except ClientDisconnect:
        return Response(status_code=400)
    given = parse_qs(body.decode("utf-8", "replace")).get("password", [""])[0] if body else ""
    if not auth.check(given):
        auth.attempts.add(who)
        logger.warning("sign-in refused: wrong password")
        return login_response(page, "That password is not right.", 401)
    done = RedirectResponse("/", 303)
    done.headers["Set-Cookie"] = _cookie_header(auth.issue(), SESSION_SECONDS, _is_https(request.scope, request.headers))
    return done


def sign_out(request: Request) -> Response:
    out = RedirectResponse("/login", 303)
    out.headers["Set-Cookie"] = _cookie_header("", 0, _is_https(request.scope, request.headers))
    return out
