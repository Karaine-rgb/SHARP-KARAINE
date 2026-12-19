"""REST endpoints for the match brief: the copy-able prompt and the optional "Ask AI"."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import bsd_service, db, match_brief
from app.ai_budget import AiBudgetExceeded, AiError

router = APIRouter(prefix="/api/brief")

MAX_ROUND_MATCHES = 24


class MatchBody(BaseModel):
    matchup_id: int


@router.get("/status")
async def status():
    return await match_brief.status()


@router.get("/prompt")
async def prompt(matchup_id: int):
    """The facts about one match and a ready-to-paste prompt for Gemini (or any chat that can search the web)."""
    try:
        facts = match_brief.render_facts(await match_brief.build_pack(matchup_id))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    text = match_brief.gemini_prompt(facts)
    return {"facts": facts, "prompt": text, "chars": len(text)}


@router.get("/round-prompt")
async def round_prompt(round_label: str | None = None):
    cond, params = ("m.is_monitored = true", []) if round_label is None else bsd_service._round_condition(round_label)
    rows = await db.fetch(
        f"select m.id from matchups m where {cond} and m.mjp_round_label is distinct from '__deleting__' order by m.start_time limit {MAX_ROUND_MATCHES}", *params)
    if not rows:
        raise HTTPException(status_code=404, detail="no matches in this round")
    blocks = [match_brief.render_facts(await match_brief.build_pack(r["id"])) for r in rows]
    text = match_brief.round_prompt(blocks, round_label)
    return {"prompt": text, "matches": len(blocks), "chars": len(text)}


@router.post("/ask")
async def ask(body: MatchBody):
    try:
        return await match_brief.ask(body.matchup_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except AiBudgetExceeded as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    except AiError as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@router.get("/latest")
async def latest(matchup_id: int):
    return {"brief": await match_brief.latest(matchup_id)}
