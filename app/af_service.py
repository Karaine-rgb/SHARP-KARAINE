"""API-Football jobs against the database: linking matches to fixtures and fetching scores.

Every function that can spend a request says so and checks the budget first. Linking is by
one request per match day (all fixtures of that UTC date); scores are one request per 20 matches.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from app import af_fixtures, af_link, af_results, db
from app.af_budget import BudgetExceeded
from app.af_client import AFError, ApiFootballClient
from app import af_client as _af

logger = logging.getLogger("af_service")

RESULT_DELAY = timedelta(minutes=105)      # earliest sensible time to ask for a full-time score
RESULT_WINDOW = timedelta(days=14)


def _client() -> ApiFootballClient:
    return _af.client


def _round_condition(round_label: str | None) -> tuple[str, list]:
    if round_label is None:
        return "m.is_monitored = true", []
    if round_label == "(unlabeled)":
        return "m.mjp_round_label is null", []
    return "m.mjp_round_label = $1", [round_label]


async def _unlinked(round_label: str | None):
    cond, params = _round_condition(round_label)
    return await db.fetch(
        f"""select m.id, m.home_team, m.away_team, m.league_name, m.start_time
            from matchups m left join af_fixture_links l on l.matchup_id = m.id
            where {cond} and l.matchup_id is null order by m.start_time""",
        *params,
    )


def _date_of(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).date().isoformat()


async def link_plan(round_label: str | None) -> dict:
    rows = await _unlinked(round_label)
    dates = sorted({_date_of(r["start_time"]) for r in rows})
    uncached = [d for d in dates if af_fixtures.day_cache.get(d) is None]
    b = _client().budget
    return {"unlinked": len(rows), "dates": dates, "requests_needed": len(uncached),
            "budget_remaining": b.remaining(), "affordable": len(uncached) <= b.remaining()}


async def _day(date: str, errors: list) -> list[dict] | None:
    cached = af_fixtures.day_cache.get(date)
    if cached is not None:
        return cached
    try:
        fixtures = af_fixtures.parse_many(await _client().fixtures_by_date(date))
    except BudgetExceeded:
        raise
    except AFError as exc:
        errors.append(f"{date}: {exc}")
        return None
    af_fixtures.day_cache.put(date, fixtures)
    return fixtures


def _country_hint(league_name: str | None) -> str | None:
    return (league_name or "").split(" - ")[0] or None


async def _store_link(matchup_id: int, fx: dict, score: float | None, source: str) -> None:
    await db.execute(
        """insert into af_fixture_links (matchup_id, fixture_id, af_home, af_away, af_league, af_kickoff, match_score, source, status_short)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9)
           on conflict (matchup_id) do update set fixture_id = excluded.fixture_id, af_home = excluded.af_home,
             af_away = excluded.af_away, af_league = excluded.af_league, af_kickoff = excluded.af_kickoff,
             match_score = excluded.match_score, source = excluded.source, linked_at = now(), status_short = excluded.status_short""",
        matchup_id, fx["id"], fx["home"], fx["away"], f"{fx.get('country') or ''} - {fx.get('league') or ''}".strip(" -"),
        fx["kickoff"], score, source, fx.get("status"),
    )


def _cand_json(c: dict) -> dict:
    f = c["fixture"]
    return {"fixture_id": f["id"], "home": f["home"], "away": f["away"], "league": f.get("league"),
            "country": f.get("country"), "kickoff": f["kickoff"].isoformat() if f["kickoff"] else None,
            "score": c["score"], "swapped": c["swapped"]}


async def auto_link(round_label: str | None) -> dict:
    """Link every unlinked match of the round that has one clear candidate. Spends one request per
    uncached match day."""
    plan = await link_plan(round_label)
    if not plan["affordable"]:
        raise BudgetExceeded(f"linking needs {plan['requests_needed']} request(s) but only {plan['budget_remaining']} are left today")
    rows = await _unlinked(round_label)
    before = _client().budget.used_today
    errors: list[str] = []
    linked, manual = [], []
    taken = {r["fixture_id"] for r in await db.fetch("select fixture_id from af_fixture_links")}
    for r in rows:
        fixtures = await _day(_date_of(r["start_time"]), errors)
        if fixtures is None:
            manual.append({"matchup_id": r["id"], "home": r["home_team"], "away": r["away_team"], "candidates": [], "why": "fixtures for that day could not be loaded"})
            continue
        cands = af_link.rank_candidates(r["home_team"], r["away_team"], r["start_time"], _country_hint(r["league_name"]), fixtures)
        verdict, best = af_link.decide(cands)
        if verdict == "auto" and best["fixture"]["id"] in taken:
            verdict = "manual"
        if verdict == "auto":
            await _store_link(r["id"], best["fixture"], best["score"], "auto")
            taken.add(best["fixture"]["id"])
            linked.append({"matchup_id": r["id"], "home": r["home_team"], "away": r["away_team"], **_cand_json(best)})
        else:
            manual.append({"matchup_id": r["id"], "home": r["home_team"], "away": r["away_team"],
                           "candidates": [_cand_json(c) for c in cands[:3]],
                           "why": "no clear match" if cands else "no fixture within 3 hours of kickoff"})
    return {"requests_used": _client().budget.used_today - before, "linked": linked, "needs_manual": manual, "errors": errors}


async def candidates_for(matchup_id: int) -> dict:
    """Possible fixtures for one match (uses the cached match-day list; one request if not cached)."""
    r = await db.fetchrow("select id, home_team, away_team, league_name, start_time from matchups where id = $1", matchup_id)
    if r is None:
        raise LookupError("no such match")
    before = _client().budget.used_today
    errors: list[str] = []
    fixtures = await _day(_date_of(r["start_time"]), errors)
    if fixtures is None:
        raise AFError(errors[0] if errors else "could not load fixtures")
    cands = af_link.rank_candidates(r["home_team"], r["away_team"], r["start_time"], _country_hint(r["league_name"]), fixtures, max_gap_h=24.0)
    return {"requests_used": _client().budget.used_today - before, "candidates": [_cand_json(c) for c in cands[:8]]}


async def manual_link(matchup_id: int, fixture_id: int) -> dict:
    if await db.fetchrow("select 1 from matchups where id = $1", matchup_id) is None:
        raise LookupError("no such match")
    before = _client().budget.used_today
    fx = af_fixtures.day_cache.find(fixture_id)
    if fx is None:
        raw = await _client().fixture_by_id(fixture_id)
        fx = af_fixtures.parse_fixture(raw) if raw else None
    if fx is None:
        raise LookupError("API-Football has no fixture with that id")
    await _store_link(matchup_id, fx, None, "manual")
    return {"requests_used": _client().budget.used_today - before, "fixture_id": fixture_id, "home": fx["home"], "away": fx["away"]}


async def unlink(matchup_id: int) -> None:
    await db.execute("delete from af_fixture_links where matchup_id = $1", matchup_id)


async def fetch_results(round_label: str | None = None, include_typed: bool = False) -> dict:
    """Fetch full-time scores for linked matches that should have finished. Never overwrites a typed
    score (a differing one is reported as a conflict). One request per 20 matches."""
    now = datetime.now(timezone.utc)
    if round_label is None:
        cond, params = "true", []
    else:
        cond, params = _round_condition(round_label)
    rows = await db.fetch(
        f"""select m.id, m.home_team, m.away_team, m.home_score, m.away_score, m.score_source, l.fixture_id, l.status_short
            from matchups m join af_fixture_links l on l.matchup_id = m.id
            where {cond} and m.mjp_round_label is distinct from '__deleting__'
              and m.start_time <= ${len(params) + 1} and m.start_time >= ${len(params) + 2}""",
        *params, now - RESULT_DELAY, now - RESULT_WINDOW,
    )
    due = []
    for r in rows:
        has_score = r["home_score"] is not None and r["away_score"] is not None
        if include_typed or not has_score or (r["score_source"] == "api" and r["status_short"] not in af_fixtures.FINISHED):
            due.append(r)
    report = {"requests_used": 0, "checked": len(due), "updated": [], "same": 0, "conflicts": [],
              "not_finished": [], "void": [], "missing": [], "errors": []}
    if not due:
        return report
    before = _client().budget.used_today
    by_fixture = {}
    for i in range(0, len(due), 20):
        chunk = due[i : i + 20]
        try:
            parsed = af_fixtures.parse_many(await _client().fixtures_by_ids([r["fixture_id"] for r in chunk]))
        except BudgetExceeded as exc:
            report["errors"].append(str(exc))
            break
        except AFError as exc:
            report["errors"].append(str(exc))
            continue
        by_fixture.update({f["id"]: f for f in parsed})
    for r in due:
        fx = by_fixture.get(r["fixture_id"])
        if fx is None:
            if not report["errors"]:
                report["missing"].append(r["id"])
            continue
        await db.execute("update af_fixture_links set status_short = $1, status_checked_at = now() where matchup_id = $2", fx["status"], r["id"])
        res = af_fixtures.result_of(fx)
        label = f"{r['home_team']} v {r['away_team']}"
        if res["state"] == "void":
            report["void"].append({"matchup_id": r["id"], "match": label, "status": fx["status"]})
            continue
        if res["state"] != "finished":
            report["not_finished"].append({"matchup_id": r["id"], "match": label, "status": fx["status"]})
            continue
        action = af_results.decide_score_update(r["home_score"], r["away_score"], r["score_source"], res["home"], res["away"])
        if action == "set":
            await db.execute("update matchups set home_score = $1, away_score = $2, score_source = 'api' where id = $3", res["home"], res["away"], r["id"])
            report["updated"].append({"matchup_id": r["id"], "match": label, "score": f"{res['home']}-{res['away']}"})
        elif action == "same":
            report["same"] += 1
        elif action == "conflict":
            report["conflicts"].append({"matchup_id": r["id"], "match": label, "typed": f"{r['home_score']}-{r['away_score']}", "api": f"{res['home']}-{res['away']}"})
    report["requests_used"] = _client().budget.used_today - before
    return report


async def get_link(matchup_id: int) -> dict:
    r = await db.fetchrow(
        """select fixture_id, af_home, af_away, af_league, af_kickoff, match_score, source, status_short
           from af_fixture_links where matchup_id = $1""", matchup_id)
    if r is None:
        return {"linked": False}
    return {"linked": True, "fixture_id": r["fixture_id"], "home": r["af_home"], "away": r["af_away"], "league": r["af_league"],
            "kickoff": r["af_kickoff"].isoformat() if r["af_kickoff"] else None, "score": r["match_score"],
            "source": r["source"], "status": r["status_short"]}
