import time

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import main
from app import auth as A

PW = "correct horse 1"
HTML = {"accept": "text/html"}


@pytest.fixture
def locked(monkeypatch):
    """The real app with a password, without starting the database or the poller."""
    auth = A.Auth(f" {PW}\n")                                   # a pasted line end in the Railway variable does no harm
    monkeypatch.setattr(main, "auth", auth)
    stack = A.AuthMiddleware(main.app.router, auth, main.build_id)
    return TestClient(stack, base_url="https://tool.test", follow_redirects=False)


def sign_in(c, pw=PW, **headers):
    return c.post("/login", data={"username": "x", "password": pw}, headers=headers)


def test_every_route_is_closed_without_a_session(locked):
    seen = 0
    for r in main.app.routes:
        for method in getattr(r, "methods", None) or []:
            path = r.path.replace("{matchup_id}", "1").replace("{league_id}", "1").replace("{round_label}", "x")
            if A.is_open(path) or method == "HEAD":
                continue
            res = locked.request(method, path)
            assert res.status_code == 401 and res.json() == {"detail": "Signed out. Sign in again."}, (method, path)
            seen += 1
    assert seen > 50
    for p in ("/static/app.js", "/static/index.html", "/static/icons/../app.js", "/static/icons/%2e%2e/app.js", "/sw.js", "/openapi.json", "/docs", "/nothing"):
        assert locked.get(p).status_code == 401, p
    with pytest.raises(WebSocketDisconnect):
        with locked.websocket_connect("/api/ws"):
            pass


def test_what_stays_open(locked):
    for p in ("/login", "/healthz", "/manifest.webmanifest", "/static/icons/icon-192.png", "/static/fonts/plex-latin.woff2"):
        assert locked.get(p).status_code == 200, p
    r = locked.get("/", headers=HTML)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert PW not in locked.get("/login").text


def test_signing_in_and_out(locked):
    bad = sign_in(locked, "wrong")
    assert bad.status_code == 401 and "not right" in bad.text and "set-cookie" not in bad.headers
    ok = sign_in(locked, PW + " ")                              # phone keyboards add a space
    cookie = ok.headers["set-cookie"]
    assert ok.status_code == 303 and ok.headers["location"] == "/" and all(x in cookie for x in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/"))
    page = locked.get("/", headers=HTML)
    assert page.status_code == 200 and "__BUILD__" not in page.text and f"app.js?v={main.build_id()}" in page.text
    assert locked.get("/api/app/status").json() == {"password_set": True, "password_short": False}
    assert locked.get("/login").headers["location"] == "/"
    with locked.websocket_connect("wss://tool.test/api/ws") as ws:
        ws.send_text("ping")
    assert locked.post("/logout").headers["location"] == "/login"
    assert locked.get("/api/app/status").status_code == 401


def test_the_cookie_is_only_marked_secure_over_https(monkeypatch):
    auth = A.Auth(PW)
    monkeypatch.setattr(main, "auth", auth)
    c = TestClient(A.AuthMiddleware(main.app.router, auth), base_url="http://localhost", follow_redirects=False)
    assert "Secure" not in sign_in(c).headers["set-cookie"]
    assert "Secure" in sign_in(c, **{"x-forwarded-proto": "https"}).headers["set-cookie"]          # Railway ends https before the app


def test_forged_old_and_foreign_sessions_are_refused():
    a = A.Auth(PW)
    t = a.issue()
    until, nonce, sig = t.split(".")
    assert a.expires(t) and a.expires(None) is None and a.expires("") is None and a.expires("..") is None and a.expires("x.y.é") is None
    assert a.expires(f"{int(until) + 1}.{nonce}.{sig}") is None                                       # a longer life does not fit the signature
    assert a.expires(a.issue(time.time() - A.SESSION_SECONDS - 1)) is None
    assert A.Auth("another password").expires(t) is None                                            # a new password signs every device out
    assert A.Auth("").expires(A.Auth("").issue()) is None and not A.Auth("  ").enabled and not A.Auth(None).check("")


def test_a_session_in_use_is_renewed(locked, monkeypatch):
    sign_in(locked)
    assert "set-cookie" not in locked.get("/api/app/status").headers
    locked.cookies.set(A.COOKIE, main.auth.issue(time.time() - 2 * A.RENEW_AFTER), domain="tool.test")
    assert A.COOKIE in locked.get("/api/app/status").headers["set-cookie"]


def test_guessing_is_slowed_down(locked):
    for _ in range(A.MAX_PER_CLIENT):
        assert sign_in(locked, "guess", **{"x-real-ip": "9.9.9.9"}).status_code == 401
    r = sign_in(locked, PW, **{"x-real-ip": "9.9.9.9"})
    assert r.status_code == 429 and "Try again in" in r.text
    assert sign_in(locked, PW, **{"x-real-ip": "1.1.1.1"}).status_code == 303                      # someone else is not locked out
    at = A.Attempts()
    for i in range(A.MAX_TOTAL):
        at.add(f"10.0.0.{i}", now=1000.0 + i)
    assert at.wait("fresh", now=1100.0) > 0 and at.wait("fresh", now=1000.0 + A.MAX_TOTAL + A.WINDOW) == 0


def test_an_oversized_form_is_not_read(locked):
    assert locked.post("/login", content=b"password=" + b"x" * 100_000).status_code == 401


def test_other_websites_cannot_send_requests(locked):
    sign_in(locked)
    for site in ("cross-site", "same-site"):
        assert locked.get("/api/app/status", headers={"sec-fetch-site": site, "sec-fetch-mode": "cors"}).status_code == 403
        assert locked.post("/logout", headers={"sec-fetch-site": site, "sec-fetch-mode": "navigate"}).status_code == 403
        with pytest.raises(WebSocketDisconnect):
            with locked.websocket_connect("/api/ws", headers={"sec-fetch-site": site, "sec-fetch-mode": "websocket"}):
                pass
    assert locked.get("/", headers={"sec-fetch-site": "cross-site", "sec-fetch-mode": "navigate", **HTML}).status_code == 200      # a link from a chat


def test_headers(locked):
    sign_in(locked)
    h = locked.get("/api/app/status").headers
    assert h["cache-control"] == "no-store" and h["referrer-policy"] == "same-origin" and h["x-frame-options"] == "DENY" and "noindex" in h["x-robots-tag"]
    h = locked.get("/static/app.js").headers
    assert h["cache-control"] == "no-cache" and h["x-build"] == main.build_id()


def test_without_a_password_everything_works_as_before_and_the_page_can_say_so(monkeypatch):
    auth = A.Auth("")
    monkeypatch.setattr(main, "auth", auth)
    c = TestClient(A.AuthMiddleware(main.app.router, auth, main.build_id), follow_redirects=False)
    assert c.get("/", headers=HTML).status_code == 200 and c.get("/api/app/status").json() == {"password_set": False, "password_short": False}
    assert c.get("/login").headers["location"] == "/" and sign_in(c, "").headers["location"] == "/"
    with c.websocket_connect("/api/ws"):
        pass


def test_the_service_worker_keeps_screens_and_never_data(locked):
    sign_in(locked)
    sw = locked.get("/sw.js")
    assert sw.headers["content-type"].startswith("text/javascript") and "__BUILD__" not in sw.text and "__SHELL__" not in sw.text and main.build_id() in sw.text
    import json
    import re
    files = json.loads(re.search(r"const SHELL = (\[.*?\]);", sw.text)[1])
    assert files and all(f.startswith("/static/") and locked.get(f).status_code == 200 for f in files)
    page = locked.get("/", headers=HTML).text
    used = re.findall(r'(?:src|href)="(/static/[^"]+\?v=[^"]+)"', page)
    assert used and set(used) <= set(files)                      # every versioned file the page asks for is kept under the same address
    assert "https://unpkg" not in page and "googleapis" not in page


def test_the_middleware_is_on_the_real_app():
    assert any(m.cls is A.AuthMiddleware for m in main.app.user_middleware)
