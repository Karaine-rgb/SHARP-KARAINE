"""Client for the BSD sports data API: token auth, strictly budgeted, never retries."""
from __future__ import annotations

import json
import logging
import re

import httpx

from app.bsd_budget import BudgetExceeded, RequestBudget, quota_from_headers
from app.config import settings

logger = logging.getLogger("bsd_client")


class BsdError(Exception):
    pass


class BsdNotConfigured(BsdError):
    pass


class BsdPlanError(BsdError):
    """The endpoint needs a paid add-on (HTTP 402/403)."""


def _ledger_name(path: str) -> str:
    return re.sub(r"/\d+", "/{id}", path.strip("/"))


class BsdClient:
    def __init__(self, budget: RequestBudget, token: str = "", base_url: str = "", transport=None, mock: bool = False):
        self.budget = budget
        self.token = token
        self.base_url = (base_url or "https://sports.bzzoiro.com/api/v2").rstrip("/")
        self.mock = mock
        if mock and transport is None:
            from app import bsd_mock

            transport = httpx.MockTransport(bsd_mock.handler)
        self._transport = transport

    @property
    def configured(self) -> bool:
        return self.mock or bool(self.token)

    async def get(self, path: str, params: dict | None = None) -> dict:
        """One budgeted GET. Raises BudgetExceeded (no request made), BsdNotConfigured, BsdPlanError or BsdError."""
        if not self.configured:
            raise BsdNotConfigured("BSD_API_TOKEN is not set")
        await self.budget.acquire()
        status = None
        text = ""
        remaining = None
        retry_after = None
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=30.0) as http:
                resp = await http.get(f"{self.base_url}/{path.strip('/')}/", params=params or {},
                                      headers={"Authorization": f"Token {self.token or 'mock'}"})
            status = resp.status_code
            remaining, _ = quota_from_headers(resp.headers)
            text = resp.text if status != 200 else ""
            try:
                retry_after = float(resp.headers.get("retry-after")) if resp.headers.get("retry-after") else None
            except ValueError:
                retry_after = None
        except httpx.HTTPError as exc:
            msg = f"network error: {type(exc).__name__}"
            await self.budget.record(_ledger_name(path), params, None, msg, None)
            raise BsdError(msg) from exc
        detail = ""
        if status != 200:
            try:
                detail = str(json.loads(text).get("detail") or text)[:300]
            except ValueError:
                detail = text[:300]
        await self.budget.record(_ledger_name(path), params, status, detail or None, remaining)
        if status == 200:
            try:
                return resp.json()
            except ValueError as exc:
                raise BsdError("the service returned something that is not JSON") from exc
        self.budget.note_error(status, text, retry_after)
        if status in (402, 403):
            raise BsdPlanError(detail or "this endpoint needs a paid add-on")
        if status == 401:
            raise BsdError("BSD rejected the token (401) - check BSD_API_TOKEN")
        raise BsdError(f"HTTP {status}: {detail}")

    # -------------------------------------------------------------- endpoints
    async def events_on(self, date: str) -> list[dict]:
        """Every event kicking off on a UTC date (paged, 200 per request)."""
        out, offset = [], 0
        while True:
            page = await self.get("events", {"date_from": f"{date}T00:00:00Z", "date_to": f"{date}T23:59:59Z", "limit": 200, "offset": offset})
            out.extend(page.get("results") or [])
            if not page.get("next") or len(out) >= int(page.get("count") or 0):
                return out
            offset += 200

    async def event(self, event_id: int) -> dict | None:
        try:
            return await self.get(f"events/{int(event_id)}")
        except BsdError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise

    async def event_odds(self, event_id: int) -> dict:
        return await self.get(f"events/{int(event_id)}/odds")

    async def event_lineups(self, event_id: int) -> dict:
        return await self.get(f"events/{int(event_id)}/lineups")

    async def event_prediction(self, event_id: int) -> dict:
        return await self.get(f"events/{int(event_id)}/prediction")

    async def event_polymarket(self, event_id: int) -> dict | None:
        """Polymarket prices; None when BSD has no market for the event (HTTP 404 - common outside the big leagues)."""
        try:
            return await self.get(f"events/{int(event_id)}/polymarket")
        except BsdError as exc:
            if "HTTP 404" in str(exc):
                return None
            raise

    async def event_h2h(self, event_id: int) -> dict:
        return await self.get(f"events/{int(event_id)}/h2h")

    async def team_form(self, team_id: int, last: int = 5, league_id: int | None = None, before: str | None = None) -> dict:
        """Results and the mean of every match statistic over the last N finished games (`before`: only games kicking off before that time)."""
        params = {"last": int(last)}
        if league_id is not None:
            params["league_id"] = int(league_id)
        if before:
            params["date_to"] = before
        return await self.get(f"teams/{int(team_id)}/form", params)

    async def event_stats(self, event_id: int) -> dict:
        """Both teams' statistics (match and halves) and every shot of one match."""
        return await self.get(f"events/{int(event_id)}/stats")

    async def league_standings(self, league_id: int) -> dict:
        return await self.get(f"leagues/{int(league_id)}/standings")

    async def team_fixtures(self, team_id: int, date_from: str, date_to: str, limit: int = 30) -> list[dict]:
        page = await self.get(f"teams/{int(team_id)}/fixtures", {"date_from": date_from, "date_to": date_to, "limit": limit})
        return page.get("results") or []

    async def event_incidents(self, event_id: int) -> dict:
        return await self.get(f"events/{int(event_id)}/incidents")

    async def ratings(self, *, league_id: int | None = None, team_id: int | None = None) -> list[dict]:
        params = {"limit": 100}
        if league_id is not None:
            params["league_id"] = int(league_id)
        if team_id is not None:
            params["team_id"] = int(team_id)
        return (await self.get("ratings", params)).get("results") or []

    async def team_player_stats(self, team_id: int, season_id: int) -> dict:
        return await self.get(f"teams/{int(team_id)}/player-stats", {"season_id": int(season_id)})

    async def referee(self, referee_id: int) -> dict:
        return await self.get(f"referees/{int(referee_id)}")

    async def league(self, league_id: int) -> dict:
        return await self.get(f"leagues/{int(league_id)}")

    async def team_squad(self, team_id: int) -> dict:
        # unfiltered: BSD's optional played_within_days filter drops long-term injured players (checked live)
        return await self.get(f"teams/{int(team_id)}/squad")


budget = RequestBudget(settings.bsd_daily_cap, settings.bsd_minute_cap, settings.bsd_plan_limit)
client = BsdClient(budget, settings.bsd_token, settings.bsd_base_url, mock=settings.bsd_mock)
