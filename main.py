"""FastAPI app: REST/WebSocket API + static dashboard, single Railway service."""
from __future__ import annotations

import hashlib
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from app import auth as auth_mod
from app import db, pinnacle_leagues, round_delete
from app.bsd_api import router as bsd_router
from app.brief_api import router as brief_router
from app.bsd_jobs import jobs as bsd_jobs
from app.api import router as api_router
from app.config import settings
from app.poller import poller

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

FRONTEND_DIR = Path(__file__).parent / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init_pool()
    await db.ensure_schema()
    await pinnacle_leagues.seed_once()
    round_delete.start_purge()  # finish any deletion interrupted by a restart
    await poller.start()
    await bsd_jobs.start()
    yield
    await bsd_jobs.stop()
    await poller.stop()
    await db.close_pool()


# The screens the phone keeps (frontend/sw.js). Everything else is fetched when needed.
SHELL = ("styles.css", "app.js", "team_stats.js", "pwa.js", "vendor/lightweight-charts-4.1.3.js", "fonts/plex-latin.woff2", "fonts/plex-latin-ext.woff2")


def build_id() -> str:
    """Changes whenever a screen file changes, so phones fetch the new ones after a deploy. Read on every call: under 1 MB and only when the app is opened."""
    h = hashlib.sha256()
    for name in ("index.html", "sw.js", *SHELL):
        h.update((FRONTEND_DIR / name).read_bytes())
    return h.hexdigest()[:12]


auth = auth_mod.Auth(settings.app_password)
app = FastAPI(title="Sharp Karaine", lifespan=lifespan)
app.add_middleware(auth_mod.AuthMiddleware, auth=auth, build=build_id)
app.include_router(api_router)
app.include_router(bsd_router)
app.include_router(brief_router)
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.get("/healthz")
async def healthz():
    return {"ok": True}


def _page(name: str) -> str:
    return (FRONTEND_DIR / name).read_text(encoding="utf-8")


@app.get("/")
async def index():
    return HTMLResponse(_page("index.html").replace("__BUILD__", build_id()), headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
async def service_worker():
    b = build_id()
    # The style sheet asks for the fonts without a version, so they are kept under that address.
    files = ["/static/" + n + ("" if n.startswith("fonts/") else f"?v={b}") for n in SHELL]
    return Response(_page("sw.js").replace("__BUILD__", b).replace("__SHELL__", json.dumps(files)), media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
async def manifest():
    return Response(_page("manifest.webmanifest"), media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


@app.get("/login")
async def login_page(request: Request):
    if not auth.enabled or auth.expires(request.cookies.get(auth_mod.COOKIE)):
        return RedirectResponse("/", 303)
    return auth_mod.login_response(_page("login.html"))


@app.post("/login")
async def login(request: Request):
    return await auth_mod.sign_in(request, auth, _page("login.html"))


@app.post("/logout")
async def logout(request: Request):
    return auth_mod.sign_out(request)


@app.get("/api/app/status")
async def app_status():
    return {"password_set": auth.enabled, "password_short": auth.enabled and len(auth.password) < auth_mod.SHORT_PASSWORD}
