"""REST endpoints for the BSD integration."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app import bsd_client, bsd_extra, bsd_service, bsd_stats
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


async def _stats(work):
    """Statistics are read from BSD on demand and kept in memory, never in the database."""
    before = bsd_client.client.budget.used_today
    try:
        out = await work
    except _ERRORS as exc:
        raise _http(exc)
    return {**out, "requests_used": max(0, bsd_client.client.budget.used_today - before)}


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


@router.get("/news/events")
async def news_events(matchup_id: int):
    return await bsd_service.news_events(matchup_id)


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


@router.get("/views")
async def views_get(matchup_id: int):
    """Pinnacle, BSD consensus, BSD model and Polymarket side by side, schedule alerts, form and head-to-head."""
    return await bsd_extra.views_panel(matchup_id)


@router.post("/views/refresh")
async def views_refresh(body: MatchBody):
    """Read forecasts + Polymarket (2 requests), the schedule (1) and, if older than a day, form/head-to-head (3)."""
    try:
        before = bsd_client.client.budget.used_today
        out = {"forecasts": await bsd_extra.fetch_forecasts(body.matchup_id), "schedule": await bsd_extra.check_schedule(body.matchup_id)}
        ctx_age = await bsd_extra.db.fetchval("select now() - context_checked_at from bsd_event_links where matchup_id = $1", body.matchup_id)
        if ctx_age is None or ctx_age >= bsd_extra.CONTEXT_TTL:
            out["context"] = await bsd_extra.fetch_context(body.matchup_id)
        out["requests_used"] = bsd_client.client.budget.used_today - before
        return out
    except _ERRORS as exc:
        raise _http(exc)


@router.get("/stats/team")
async def stats_team(matchup_id: int, last: int = Query(10, ge=1, le=40), league_only: bool = True):
    """Both teams' averages over their last N games, split by overall / home / away / stronger / weaker opponents."""
    return await _stats(bsd_stats.team_stats(matchup_id, last, league_only))


@router.get("/stats/table")
async def stats_table(matchup_id: int):
    """The league table (both tables when the teams play in different leagues), with season xG for and against."""
    return await _stats(bsd_stats.league_tables(matchup_id))


@router.get("/stats/ratings")
async def stats_ratings(matchup_id: int):
    return await _stats(bsd_stats.ratings(matchup_id))


@router.get("/stats/players")
async def stats_players(matchup_id: int, side: Literal["home", "away"]):
    return await _stats(bsd_stats.players(matchup_id, side))


@router.get("/stats/matches")
async def stats_matches(matchup_id: int):
    """The finished games whose full statistics can be opened (each team's latest ten, and this match once it is over)."""
    return await _stats(bsd_stats.matches(matchup_id))


@router.get("/stats/match")
async def stats_match(matchup_id: int, event_id: int):
    return await _stats(bsd_stats.match_stats(matchup_id, event_id))


@router.get("/sources/scorecard")
async def sources_scorecard():
    """How each probability source did on settled linked matches (see bsd_views.score_sources)."""
    return await bsd_extra.sources_scorecard()


@router.post("/refresh-round")
async def refresh_round(body: RoundBody):
    """Refresh team news, consensus odds, forecasts and schedule checks of the round's linked matches that are due."""
    try:
        news = await bsd_service.refresh_news_round(body.round_label, max_matches=30)
        odds = await bsd_service.fetch_odds_round(body.round_label, max_matches=60)
        forecasts = await bsd_extra.refresh_forecasts_round(body.round_label, max_matches=60)
        schedule = await bsd_extra.check_schedule_round(body.round_label, max_matches=60)
        context = await bsd_extra.refresh_context_round(body.round_label, max_matches=30)
        used = sum(x["requests_used"] for x in (news, odds, forecasts, schedule, context))
        return {"news": news, "odds": odds, "forecasts": forecasts, "schedule": schedule, "context": context, "requests_used": used}
    except _ERRORS as exc:
        raise _http(exc)
