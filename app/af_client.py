"""API-Football client: header auth, strictly budgeted, never retries."""
from __future__ import annotations

import logging

import httpx

from app.af_budget import BudgetExceeded, RequestBudget, quota_from_headers
from app.config import settings

logger = logging.getLogger("af_client")


class AFError(Exception):
    pass


class AFNotConfigured(AFError):
    pass


def _errors_text(errors) -> str | None:
    if not errors:
        return None
    if isinstance(errors, dict):
        return "; ".join(f"{k}: {v}" for k, v in errors.items())
    return "; ".join(str(e) for e in errors)


class ApiFootballClient:
    def __init__(self, budget: RequestBudget, api_key: str = "", base_url: str = "", transport=None, mock: bool = False):
        self.budget = budget
        self.api_key = api_key
        self.base_url = (base_url or "https://v3.football.api-sports.io").rstrip("/")
        self.mock = mock
        self.ids_supported = settings.af_use_ids      # free plan: False (the API refuses the `ids` parameter)
        if mock and transport is None:
            from app import af_mock

            transport = httpx.MockTransport(af_mock.handler)
        self._transport = transport

    @property
    def configured(self) -> bool:
        return self.mock or bool(self.api_key)

    async def get(self, path: str, params: dict | None = None) -> dict:
        """One budgeted GET. Raises BudgetExceeded (no request made), AFNotConfigured or AFError."""
        if not self.configured:
            raise AFNotConfigured("API_FOOTBALL_KEY is not set")
        await self.budget.acquire()                      # may raise BudgetExceeded
        status = results = remaining = limit = None
        error_text = None
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=20.0) as http:
                resp = await http.get(
                    f"{self.base_url}/{path.lstrip('/')}", params=params or {},
                    headers={"x-apisports-key": self.api_key or "mock"},
                )
            status = resp.status_code
            remaining, limit = quota_from_headers(resp.headers)
            try:
                body = resp.json()
            except ValueError:
                body = {}
            results = body.get("results") if isinstance(body, dict) else None
            error_text = _errors_text(body.get("errors")) if isinstance(body, dict) else None
        except httpx.HTTPError as exc:
            error_text = f"network error: {type(exc).__name__}"
            await self.budget.record(path, params, None, None, error_text, None, None)
            raise AFError(error_text) from exc
        await self.budget.record(path, params, status, results, error_text, remaining, limit)
        if status != 200:
            raise AFError(f"HTTP {status}")
        if error_text:
            self.budget.note_api_error(body.get("errors"))
            raise AFError(error_text)
        return body

    # -------------------------------------------------------------- endpoints
    async def status(self) -> dict:
        return await self.get("status")

    async def fixtures_by_date(self, date: str) -> list[dict]:
        """Every fixture on a UTC date (one request, no pagination parameter in their docs)."""
        return (await self.get("fixtures", {"date": date, "timezone": "UTC"})).get("response") or []

    async def fixtures_by_ids(self, ids: list[int]) -> list[dict]:
        """Up to 20 fixtures in one request."""
        if not 0 < len(ids) <= 20:
            raise ValueError("fixtures?ids takes between 1 and 20 ids")
        return (await self.get("fixtures", {"ids": "-".join(str(i) for i in ids), "timezone": "UTC"})).get("response") or []

    async def odds_for_fixture(self, fixture_id: int, bet: int = 1) -> list[dict]:
        """Pre-match odds of one fixture for one bet (1 = Match Winner), every bookmaker, one request."""
        return (await self.get("odds", {"fixture": fixture_id, "bet": bet})).get("response") or []

    async def fixture_by_id(self, fixture_id: int) -> dict | None:
        rows = (await self.get("fixtures", {"id": fixture_id, "timezone": "UTC"})).get("response") or []
        return rows[0] if rows else None


_budget = RequestBudget(settings.af_daily_cap, settings.af_minute_cap, settings.af_plan_limit)
budget = _budget
client = ApiFootballClient(_budget, settings.af_api_key, settings.af_base_url, mock=settings.af_mock)
