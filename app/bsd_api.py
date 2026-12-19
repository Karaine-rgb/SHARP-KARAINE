"""REST endpoints for the BSD integration."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import bsd_client, bsd_service
from app.bsd_budget import BudgetExceeded
from app.bsd_client import BsdError, BsdNotConfigured, BsdPlanError
from app.config import settings

router = APIRouter(prefix="/api/bsd")


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, BsdNotConfigured):
        return HTTPException(status_code=503, detail="BSD_API_TOKEN is not set on the server")
    if isinstance(exc, BudgetExceeded):
        return HTTPException(status_code=429, detail=str(exc))
    if isinstance(exc, BsdPlanError):
        return HTTPException(status_code=402, detail=str(exc))
    if isinstance(exc, LookupError):
        return HTTPException(status_code=404, detail=str(exc))
    return HTTPException(status_code=502, detail=f"BSD: {exc}")


_ERRORS = (BsdError, BudgetExceeded, LookupError)


@router.get("/status")
async def status():
    c = bsd_client.client
    return {"configured": c.configured, "mock": c.mock, "auto_results": settings.bsd_auto_results, "auto_news": settings.bsd_auto_news,
            "auto_odds": settings.bsd_auto_odds, **c.budget.snapshot()}


@router.post("/resume")
async def resume():
    """Clear the 'account suspended' stop after sorting it out with BSD; the next request shows whether it worked."""
    bsd_client.client.budget.resume()
    return {"ok": True}


@router.get("/link")
async def link_get(matchup_id: int):
    return await bsd_service.get_link(matchup_id)


@router.get("/link/plan")
async def link_plan(round_label: str):
    return await bsd_service.link_plan(round_label)


class RoundBody(BaseModel):
    round_label: str


@router.post("/link/auto")
async def link_auto(body: RoundBody):
    try:
        return await bsd_service.auto_link(body.round_label)
    except _ERRORS as exc:
        raise _http(exc)


@router.get("/link/candidates")
async def link_candidates(matchup_id: int):
    try:
        return await bsd_service.candidates_for(matchup_id)
    except _ERRORS as exc:
        raise _http(exc)


class LinkBody(BaseModel):
    matchup_id: int
    event_id: int


@router.put("/link")
async def link_manual(body: LinkBody):
    try:
        return await bsd_service.manual_link(body.matchup_id, body.event_id)
    except _ERRORS as exc:
        raise _http(exc)


@router.delete("/link")
async def link_remove(matchup_id: int):
    await bsd_service.unlink(matchup_id)
    return {"ok": True}


@router.get("/results/plan")
async def results_plan(round_label: str):
    return await bsd_service.results_plan(round_label)


class ResultsBody(BaseModel):
    round_label: str
    include_typed: bool = False


@router.post("/results/fetch")
async def results_fetch(body: ResultsBody):
    try:
        return await bsd_service.fetch_results(body.round_label, include_typed=body.include_typed, max_requests=200)
    except _ERRORS as exc:
        raise _http(exc)


class MatchBody(BaseModel):
    matchup_id: int


@router.get("/news")
async def news_get(matchup_id: int):
    return await bsd_service.news_panel(matchup_id)


@router.post("/news/refresh")
async def news_refresh(body: MatchBody):
    try:
        return await bsd_service.refresh_news(body.matchup_id)
    except _ERRORS as exc:
        raise _http(exc)


@router.get("/odds")
async def odds_get(matchup_id: int):
    return await bsd_service.odds_panel(matchup_id)


@router.post("/odds/fetch")
async def odds_fetch(body: MatchBody):
    try:
        return await bsd_service.fetch_odds(body.matchup_id)
    except _ERRORS as exc:
        raise _http(exc)


@router.post("/refresh-round")
async def refresh_round(body: RoundBody):
    """Refresh team news and consensus odds of the round's linked matches that are due."""
    try:
        news = await bsd_service.refresh_news_round(body.round_label, max_matches=30)
        odds = await bsd_service.fetch_odds_round(body.round_label, max_matches=60)
        return {"news": news, "odds": odds, "requests_used": news["requests_used"] + odds["requests_used"]}
    except _ERRORS as exc:
        raise _http(exc)
