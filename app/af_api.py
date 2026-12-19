"""REST endpoints for the API-Football integration."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import af_client, af_service
from app.af_budget import BudgetExceeded
from app.af_client import AFError, AFNotConfigured
from app.config import settings

router = APIRouter(prefix="/api/apifootball")


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, AFNotConfigured):
        return HTTPException(status_code=503, detail="API_FOOTBALL_KEY is not set on the server")
    if isinstance(exc, BudgetExceeded):
        return HTTPException(status_code=429, detail=str(exc))
    if isinstance(exc, (af_service.OutsideWindow, af_service.KickedOff)):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=502, detail=f"API-Football: {exc}")


@router.get("/status")
async def status():
    c = af_client.client
    try:
        odds_used = await af_service.odds_used_today()
    except Exception:
        odds_used = None
    return {"configured": c.configured, "mock": c.mock, "auto_results": settings.af_auto_results,
            "auto_odds": settings.af_auto_odds, "odds_daily_budget": settings.af_odds_daily_budget, "odds_used_today": odds_used,
            **c.budget.snapshot()}


@router.post("/resume")
async def resume():
    """Clear the 'account suspended' stop after fixing it with API-Football. The next request tells
    whether it really is reinstated (and stops again if not)."""
    af_client.client.budget.resume()
    return {"ok": True}


@router.get("/link")
async def link_get(matchup_id: int):
    return await af_service.get_link(matchup_id)


@router.get("/link/plan")
async def link_plan(round_label: str):
    return await af_service.link_plan(round_label)


class RoundBody(BaseModel):
    round_label: str


@router.post("/link/auto")
async def link_auto(body: RoundBody):
    try:
        return await af_service.auto_link(body.round_label)
    except (AFError, BudgetExceeded, LookupError) as exc:
        raise _http(exc)


@router.get("/link/candidates")
async def link_candidates(matchup_id: int):
    try:
        return await af_service.candidates_for(matchup_id)
    except (AFError, BudgetExceeded, LookupError) as exc:
        raise _http(exc)


class LinkBody(BaseModel):
    matchup_id: int
    fixture_id: int


@router.put("/link")
async def link_manual(body: LinkBody):
    try:
        return await af_service.manual_link(body.matchup_id, body.fixture_id)
    except (AFError, BudgetExceeded, LookupError) as exc:
        raise _http(exc)


@router.delete("/link")
async def link_remove(matchup_id: int):
    await af_service.unlink(matchup_id)
    return {"ok": True}


@router.get("/results/plan")
async def results_plan(round_label: str):
    return await af_service.results_plan(round_label)


class ResultsBody(BaseModel):
    round_label: str
    include_typed: bool = False


@router.post("/results/fetch")
async def results_fetch(body: ResultsBody):
    try:
        return await af_service.fetch_results(body.round_label, include_typed=body.include_typed, max_requests=25)
    except (AFError, BudgetExceeded, LookupError) as exc:
        raise _http(exc)


@router.get("/odds")
async def odds_get(matchup_id: int):
    return await af_service.odds_panel(matchup_id)


class OddsBody(BaseModel):
    matchup_id: int


@router.post("/odds/fetch")
async def odds_fetch(body: OddsBody):
    try:
        return await af_service.fetch_odds(body.matchup_id)
    except (AFError, BudgetExceeded, LookupError) as exc:
        raise _http(exc)


@router.get("/odds/plan")
async def odds_plan(round_label: str):
    return await af_service.odds_plan(round_label)


@router.post("/odds/fetch-round")
async def odds_fetch_round(body: RoundBody):
    try:
        return await af_service.fetch_odds_round(body.round_label, max_requests=20)
    except (AFError, BudgetExceeded, LookupError) as exc:
        raise _http(exc)
