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
from app.config import settings

logger = logging.getLogger("af_service")

RESULT_DELAY = timedelta(minutes=105)      # earliest sensible time to ask for a full-time score
RESULT_WINDOW = timedelta(days=14)


class OutsideWindow(AFError):
    """The free plan only allows looking fixtures up by date from yesterday to tomorrow."""


def _client() -> ApiFootballClient:
    return _af.client


def _in_window(date: str) -> bool:
    today = datetime.now(timezone.utc).date()
    return abs((datetime.fromisoformat(date).date() - today).days) <= settings.af_date_window_days


def _link_from(date: str) -> str:
    return (datetime.fromisoformat(date).date() - timedelta(days=settings.af_date_window_days)).isoformat()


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
    in_window = [d for d in dates if _in_window(d)]
    outside = [d for d in dates if not _in_window(d)]
    uncached = [d for d in in_window if af_fixtures.day_cache.get(d) is None]
    b = _client().budget
    return {
        "unlinked": len(rows), "linkable": sum(1 for r in rows if _date_of(r["start_time"]) in in_window),
        "later": sum(1 for r in rows if _date_of(r["start_time"]) in outside),
        "later_from": _link_from(outside[0]) if outside else None,
        "dates": in_window, "requests_needed": len(uncached),
        "budget_remaining": b.remaining(), "affordable": len(uncached) <= b.remaining(),
    }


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
    all_rows = await _unlinked(round_label)
    rows = [r for r in all_rows if _in_window(_date_of(r["start_time"]))]
    later = [{"matchup_id": r["id"], "home": r["home_team"], "away": r["away_team"], "link_from": _link_from(_date_of(r["start_time"]))}
             for r in all_rows if r not in rows]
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
    return {"requests_used": _client().budget.used_today - before, "linked": linked, "needs_manual": manual, "later": later, "errors": errors}


async def candidates_for(matchup_id: int) -> dict:
    """Possible fixtures for one match (uses the cached match-day list; one request if not cached)."""
    r = await db.fetchrow("select id, home_team, away_team, league_name, start_time from matchups where id = $1", matchup_id)
    if r is None:
        raise LookupError("no such match")
    date = _date_of(r["start_time"])
    if not _in_window(date) and af_fixtures.day_cache.get(date) is None:
        raise OutsideWindow(f"the free plan can only look up fixtures from yesterday to tomorrow - try again from {_link_from(date)}")
    before = _client().budget.used_today
    errors: list[str] = []
    fixtures = await _day(date, errors)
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


STALE_AFTER = timedelta(minutes=50)


async def _due_rows(round_label: str | None, include_typed: bool, only_stale: bool) -> list:
    now = datetime.now(timezone.utc)
    if round_label is None:
        cond, params = "true", []
    else:
        cond, params = _round_condition(round_label)
    rows = await db.fetch(
        f"""select m.id, m.home_team, m.away_team, m.home_score, m.away_score, m.score_source,
                   l.fixture_id, l.status_short, l.status_checked_at
            from matchups m join af_fixture_links l on l.matchup_id = m.id
            where {cond} and m.mjp_round_label is distinct from '__deleting__'
              and m.start_time <= ${len(params) + 1} and m.start_time >= ${len(params) + 2}
            order by m.start_time""",
        *params, now - RESULT_DELAY, now - RESULT_WINDOW,
    )
    due = []
    for r in rows:
        has_score = r["home_score"] is not None and r["away_score"] is not None
        if not (include_typed or not has_score or (r["score_source"] == "api" and r["status_short"] not in af_fixtures.FINISHED)):
            continue
        if only_stale and r["status_checked_at"] is not None and now - r["status_checked_at"] < STALE_AFTER:
            continue                                   # looked at it recently and it was not finished
        due.append(r)
    return due


def _cost(n_matches: int) -> int:
    return -(-n_matches // 20) if _client().ids_supported else n_matches


async def results_plan(round_label: str | None, include_typed: bool = False) -> dict:
    due = await _due_rows(round_label, include_typed, only_stale=False)
    b = _client().budget
    need = _cost(len(due))
    return {"due": len(due), "requests_needed": need, "budget_remaining": b.remaining(),
            "minutes": max(1, -(-need // max(1, b.minute_cap))) if need else 0, "one_per_match": not _client().ids_supported}


async def _fetch_fixtures(chunk: list) -> list[dict]:
    """Fixtures for the matches in `chunk`: one request per 20 if the plan allows `ids`, else one per match."""
    client = _client()
    if client.ids_supported:
        try:
            return af_fixtures.parse_many(await client.fixtures_by_ids([r["fixture_id"] for r in chunk]))
        except AFError as exc:
            if "ids parameter" not in str(exc).lower():
                raise
            logger.warning("API-Football refused the ids parameter on this plan; fetching one fixture at a time from now on")
            client.ids_supported = False
    out = []
    for r in chunk:
        raw = await client.fixture_by_id(r["fixture_id"])
        if raw:
            fx = af_fixtures.parse_fixture(raw)
            if fx:
                out.append(fx)
    return out


async def fetch_results(round_label: str | None = None, include_typed: bool = False, only_stale: bool = False,
                        max_requests: int | None = None) -> dict:
    """Fetch full-time scores for linked matches that should have finished. Never overwrites a typed
    score (a differing one is reported as a conflict). On the free plan this is one request per match;
    with `ids` available, one per 20. `max_requests` stops early and reports what is left."""
    due = await _due_rows(round_label, include_typed, only_stale)
    report = {"requests_used": 0, "checked": 0, "updated": [], "same": 0, "conflicts": [],
              "not_finished": [], "void": [], "missing": [], "errors": [], "left_for_later": 0}
    if not due:
        return report
    per = 20 if _client().ids_supported else 1
    before = _client().budget.used_today
    fetched: list[dict] = []
    done_rows: list = []
    for i in range(0, len(due), per):
        chunk = due[i : i + per]
        if max_requests is not None and _client().budget.used_today - before >= max_requests:
            report["left_for_later"] = len(due) - i
            break
        try:
            fixtures = await _fetch_fixtures(chunk)
        except BudgetExceeded as exc:
            report["errors"].append(str(exc))
            report["left_for_later"] = len(due) - i
            break
        except AFError as exc:
            report["errors"].append(str(exc))
            continue
        fetched.extend(fixtures)
        done_rows.extend(chunk)
    by_fixture = {f["id"]: f for f in fetched}
    report["checked"] = len(done_rows)
    for r in done_rows:
        fx = by_fixture.get(r["fixture_id"])
        if fx is None:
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
