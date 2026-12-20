"""BSD jobs against the database: linking matches to BSD events, scores, team news (injuries and
lineups) and consensus odds. Every function that can spend a request checks the budget first (via the
client). Free access allows 7,500 requests a day, so none of this is rationed tightly; the cap and the
refresh intervals just keep it polite."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from app import bsd_events, bsd_news, bsd_odds, db, name_match as af_link
from app import bsd_client as _bsd
from app.score_rules import decide_score_update
from app.bsd_budget import BudgetExceeded
from app.bsd_client import BsdClient, BsdError

logger = logging.getLogger("bsd_service")

RESULT_DELAY = timedelta(minutes=105)      # earliest sensible time to ask for a full-time score
RESULT_WINDOW = timedelta(days=14)
STALE_AFTER = timedelta(minutes=50)        # the background pass skips a match checked more recently than this


def _client() -> BsdClient:
    return _bsd.client


def _round_condition(round_label: str | None) -> tuple[str, list]:
    if round_label is None:
        return "m.is_monitored = true", []
    if round_label == "(unlabeled)":
        return "m.mjp_round_label is null", []
    return "m.mjp_round_label = $1", [round_label]


def _date_of(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).date().isoformat()


# ------------------------------------------------------------------------------------------ linking
async def _unlinked(round_label: str | None):
    cond, params = _round_condition(round_label)
    return await db.fetch(
        f"""select m.id, m.home_team, m.away_team, m.league_name, m.start_time
            from matchups m left join bsd_event_links l on l.matchup_id = m.id
            where {cond} and l.matchup_id is null order by m.start_time""", *params)


async def link_plan(round_label: str | None) -> dict:
    rows = await _unlinked(round_label)
    dates = sorted({_date_of(r["start_time"]) for r in rows})
    uncached = [d for d in dates if bsd_events.day_cache.get(d) is None]
    b = _client().budget
    return {"unlinked": len(rows), "dates": dates, "requests_needed": len(uncached) * 2,   # a day is usually 1-3 pages; 2 is the estimate
            "budget_remaining": b.remaining(), "affordable": len(uncached) * 2 <= b.remaining()}


async def _day(date: str, errors: list) -> list[dict] | None:
    cached = bsd_events.day_cache.get(date)
    if cached is not None:
        return cached
    try:
        events = bsd_events.parse_many(await _client().events_on(date))
    except BudgetExceeded:
        raise
    except BsdError as exc:
        errors.append(f"{date}: {exc}")
        return None
    bsd_events.day_cache.put(date, events)
    return events


async def _store_link(matchup_id: int, ev: dict, score: float | None, source: str) -> None:
    await db.execute(
        """insert into bsd_event_links (matchup_id, event_id, home_team_id, away_team_id, bsd_home, bsd_away, bsd_kickoff, match_score, source, status)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
           on conflict (matchup_id) do update set event_id = excluded.event_id, home_team_id = excluded.home_team_id,
             away_team_id = excluded.away_team_id, bsd_home = excluded.bsd_home, bsd_away = excluded.bsd_away,
             bsd_kickoff = excluded.bsd_kickoff, match_score = excluded.match_score, source = excluded.source,
             linked_at = now(), status = excluded.status""",
        matchup_id, ev["id"], ev.get("home_team_id"), ev.get("away_team_id"), ev["home"], ev["away"], ev["kickoff"], score, source, ev.get("status"))


def _cand_json(c: dict) -> dict:
    e = c["fixture"]
    return {"event_id": e["id"], "home": e["home"], "away": e["away"], "kickoff": e["kickoff"].isoformat() if e["kickoff"] else None,
            "score": c["score"], "swapped": c["swapped"]}


async def auto_link(round_label: str | None) -> dict:
    """Link every unlinked match of the round that has one clear candidate (day lists are cached)."""
    plan = await link_plan(round_label)
    if not plan["affordable"]:
        raise BudgetExceeded(f"linking needs about {plan['requests_needed']} request(s) but only {plan['budget_remaining']} are left today")
    rows = await _unlinked(round_label)
    before = _client().budget.used_today
    errors: list[str] = []
    linked, manual = [], []
    taken = {r["event_id"] for r in await db.fetch("select event_id from bsd_event_links")}
    for r in rows:
        events = await _day(_date_of(r["start_time"]), errors)
        if events is None:
            manual.append({"matchup_id": r["id"], "home": r["home_team"], "away": r["away_team"], "candidates": [], "why": "events for that day could not be loaded"})
            continue
        cands = af_link.rank_candidates(r["home_team"], r["away_team"], r["start_time"], None, [{**e, "country": None} for e in events])
        verdict, best = af_link.decide(cands)
        if verdict == "auto" and best["fixture"]["id"] in taken:
            verdict = "manual"
        if verdict == "auto":
            await _store_link(r["id"], best["fixture"], best["score"], "auto")
            taken.add(best["fixture"]["id"])
            linked.append({"matchup_id": r["id"], "home": r["home_team"], "away": r["away_team"], **_cand_json(best)})
        else:
            manual.append({"matchup_id": r["id"], "home": r["home_team"], "away": r["away_team"], "candidates": [_cand_json(c) for c in cands[:3]],
                           "why": "no clear match" if cands else "no event within 3 hours of kickoff"})
    return {"requests_used": _client().budget.used_today - before, "linked": linked, "needs_manual": manual, "errors": errors}


async def candidates_for(matchup_id: int) -> dict:
    r = await db.fetchrow("select id, home_team, away_team, league_name, start_time from matchups where id = $1", matchup_id)
    if r is None:
        raise LookupError("no such match")
    before = _client().budget.used_today
    errors: list[str] = []
    events = await _day(_date_of(r["start_time"]), errors)
    if events is None:
        raise BsdError(errors[0] if errors else "could not load events")
    cands = af_link.rank_candidates(r["home_team"], r["away_team"], r["start_time"], None, [{**e, "country": None} for e in events], max_gap_h=24.0)
    return {"requests_used": _client().budget.used_today - before, "candidates": [_cand_json(c) for c in cands[:8]]}


async def manual_link(matchup_id: int, event_id: int) -> dict:
    if await db.fetchrow("select 1 from matchups where id = $1", matchup_id) is None:
        raise LookupError("no such match")
    before = _client().budget.used_today
    ev = bsd_events.day_cache.find(event_id)
    if ev is None:
        raw = await _client().event(event_id)
        ev = bsd_events.parse_event(raw) if raw else None
    if ev is None:
        raise LookupError("BSD has no event with that id")
    await _store_link(matchup_id, ev, None, "manual")
    return {"requests_used": _client().budget.used_today - before, "event_id": event_id, "home": ev["home"], "away": ev["away"]}


async def unlink(matchup_id: int) -> None:
    await db.execute("delete from bsd_event_links where matchup_id = $1", matchup_id)


async def get_link(matchup_id: int) -> dict:
    r = await db.fetchrow("select event_id, bsd_home, bsd_away, bsd_kickoff, match_score, source, status from bsd_event_links where matchup_id = $1", matchup_id)
    if r is None:
        return {"linked": False}
    return {"linked": True, "event_id": r["event_id"], "home": r["bsd_home"], "away": r["bsd_away"],
            "kickoff": r["bsd_kickoff"].isoformat() if r["bsd_kickoff"] else None, "score": r["match_score"], "source": r["source"], "status": r["status"]}


# ------------------------------------------------------------------------------------------ scores
async def _due_rows(round_label: str | None, include_typed: bool, only_stale: bool) -> list:
    now = datetime.now(timezone.utc)
    cond, params = ("true", []) if round_label is None else _round_condition(round_label)
    rows = await db.fetch(
        f"""select m.id, m.home_team, m.away_team, m.home_score, m.away_score, m.score_source,
                   l.event_id, l.status, l.status_checked_at
            from matchups m join bsd_event_links l on l.matchup_id = m.id
            where {cond} and m.mjp_round_label is distinct from '__deleting__'
              and m.start_time <= ${len(params) + 1} and m.start_time >= ${len(params) + 2}
            order by m.start_time""", *params, now - RESULT_DELAY, now - RESULT_WINDOW)
    due = []
    for r in rows:
        has_score = r["home_score"] is not None and r["away_score"] is not None
        finished = (r["status"] or "") in bsd_events.FINISHED
        if not (include_typed or not has_score or (r["score_source"] == "api" and not finished)):
            continue
        if only_stale and r["status_checked_at"] is not None and now - r["status_checked_at"] < STALE_AFTER:
            continue
        due.append(r)
    return due


async def results_plan(round_label: str | None, include_typed: bool = False) -> dict:
    due = await _due_rows(round_label, include_typed, only_stale=False)
    b = _client().budget
    return {"due": len(due), "requests_needed": len(due), "budget_remaining": b.remaining()}


async def fetch_results(round_label: str | None = None, include_typed: bool = False, only_stale: bool = False,
                        max_requests: int | None = None) -> dict:
    """Fetch the full-time score of linked matches that should have finished: one request per match.
    A typed score is never overwritten (a different BSD score is reported as a conflict). Matches that went
    to extra time are reported, not scored (see bsd_events.result_of)."""
    due = await _due_rows(round_label, include_typed, only_stale)
    report = {"requests_used": 0, "checked": 0, "updated": [], "same": 0, "conflicts": [], "not_finished": [],
              "void": [], "extra_time": [], "missing": [], "errors": [], "left_for_later": 0}
    if not due:
        return report
    b = _client().budget
    before = b.used_today
    for i, r in enumerate(due):
        if max_requests is not None and b.used_today - before >= max_requests:
            report["left_for_later"] = len(due) - i
            break
        try:
            raw = await _client().event(r["event_id"])
        except BudgetExceeded as exc:
            report["errors"].append(str(exc))
            report["left_for_later"] = len(due) - i
            break
        except BsdError as exc:
            report["errors"].append(f"{r['home_team']} v {r['away_team']}: {exc}")
            continue
        report["checked"] += 1
        ev = bsd_events.parse_event(raw) if raw else None
        if ev is None:
            report["missing"].append(r["id"])
            continue
        await db.execute("update bsd_event_links set status = $1, status_checked_at = now() where matchup_id = $2", ev["status"], r["id"])
        res = bsd_events.result_of(ev)
        label = f"{r['home_team']} v {r['away_team']}"
        if res["state"] == "void":
            report["void"].append({"matchup_id": r["id"], "match": label, "status": ev["status"]})
        elif res["state"] == "extra_time":
            report["extra_time"].append({"matchup_id": r["id"], "match": label, "status": ev["status"]})
        elif res["state"] != "finished":
            report["not_finished"].append({"matchup_id": r["id"], "match": label, "status": ev["status"]})
        else:
            action = decide_score_update(r["home_score"], r["away_score"], r["score_source"], res["home"], res["away"])
            if action == "set":
                await db.execute("update matchups set home_score = $1, away_score = $2, score_source = 'api' where id = $3", res["home"], res["away"], r["id"])
                report["updated"].append({"matchup_id": r["id"], "match": label, "score": f"{res['home']}-{res['away']}"})
            elif action == "same":
                report["same"] += 1
            elif action == "conflict":
                report["conflicts"].append({"matchup_id": r["id"], "match": label, "typed": f"{r['home_score']}-{r['away_score']}", "api": f"{res['home']}-{res['away']}"})
    report["requests_used"] = b.used_today - before
    return report


# ------------------------------------------------------------------------------------------ team news
async def _store_absences(matchup_id: int, side: str, current: list[dict], mark_gone: bool = True) -> None:
    for a in current:
        await db.execute(
            """insert into bsd_absences (matchup_id, side, player_id, name, position, availability, injury_type, expected_return)
               values ($1,$2,$3,$4,$5,$6,$7,$8)
               on conflict (matchup_id, player_id) do update set side = excluded.side, name = excluded.name, position = excluded.position,
                 availability = excluded.availability, injury_type = excluded.injury_type, expected_return = excluded.expected_return,
                 last_seen = now(), gone_at = null""",
            matchup_id, side, a["player_id"], a["name"], a["position"], a["availability"], a["injury_type"], a["expected_return"])
    if mark_gone:
        await db.execute(
            "update bsd_absences set gone_at = now() where matchup_id = $1 and side = $2 and gone_at is null and player_id <> all($3::bigint[])",
            matchup_id, side, [a["player_id"] for a in current])


async def refresh_news(matchup_id: int) -> dict:
    """Read both squads (availability with return dates) and the lineups (per-match unavailable list and the
    lineups themselves) of one linked match: 3 requests. A side whose squad could not be read is only added to,
    never marked as 'back', since half the picture cannot show who has returned."""
    link = await db.fetchrow("select l.event_id, l.home_team_id, l.away_team_id from bsd_event_links l where l.matchup_id = $1", matchup_id)
    if link is None:
        raise LookupError("link the match to a BSD event first")
    b = _client().budget
    before = b.used_today
    out = {"absent": {"home": None, "away": None}, "lineup_status": None, "errors": []}
    squads: dict[str, list[dict] | None] = {"home": None, "away": None}
    for side, tid in (("home", link["home_team_id"]), ("away", link["away_team_id"])):
        if not tid:
            continue
        try:
            squads[side] = bsd_news.parse_squad_absences(await _client().team_squad(tid))
        except BudgetExceeded:
            raise
        except BsdError as exc:
            out["errors"].append(f"{side} squad: {exc}")
    lineups = None
    try:
        lineups = bsd_news.parse_lineups(await _client().event_lineups(link["event_id"]))
        await db.execute(
            """insert into bsd_lineups (matchup_id, status, updated_at, data) values ($1,$2,$3,$4)
               on conflict (matchup_id) do update set fetched_at = now(), status = excluded.status, updated_at = excluded.updated_at, data = excluded.data""",
            matchup_id, lineups["status"], bsd_odds._dt(lineups["updated_at"]), json.dumps(lineups))
        out["lineup_status"] = lineups["status"]
    except BudgetExceeded:
        raise
    except BsdError as exc:
        out["errors"].append(f"lineups: {exc}")
    for side in ("home", "away"):
        squad = squads[side]
        extra = lineups["unavailable"][side] if lineups else []
        if squad is None and not extra:
            continue
        current = bsd_news.merge_absences(squad or [], extra)
        await _store_absences(matchup_id, side, current, mark_gone=squad is not None and lineups is not None)
        out["absent"][side] = len(current)
    await db.execute("update bsd_event_links set news_checked_at = now(), news_first_checked_at = coalesce(news_first_checked_at, now()) where matchup_id = $1", matchup_id)
    out["requests_used"] = b.used_today - before
    return out


async def news_panel(matchup_id: int) -> dict:
    link = await db.fetchrow("select event_id, bsd_home, bsd_away, news_checked_at, news_first_checked_at from bsd_event_links where matchup_id = $1", matchup_id)
    if link is None:
        return {"linked": False}
    rows = await db.fetch(
        """select side, player_id, name, position, availability, injury_type, expected_return, first_seen, last_seen, gone_at
           from bsd_absences where matchup_id = $1 order by side, availability, name""", matchup_id)
    baseline = link.get("news_first_checked_at") or min((r["first_seen"] for r in rows), default=None)
    absences = {"home": [], "away": []}
    returned = {"home": 0, "away": 0}
    for r in rows:
        if r["gone_at"] is not None:
            returned[r["side"]] += 1
            continue
        absences[r["side"]].append({
            "player_id": r["player_id"], "name": r["name"], "position": r["position"], "availability": r["availability"], "injury_type": r["injury_type"],
            "expected_return": r["expected_return"].isoformat() if r["expected_return"] else None, "first_seen": r["first_seen"].isoformat(),
            # an absence already there when we first looked is old news, not something that happened since
            "new_since_first_check": baseline is not None and (r["first_seen"] - baseline).total_seconds() > 300})
    lu = await db.fetchrow("select fetched_at, status, data from bsd_lineups where matchup_id = $1", matchup_id)
    return {"linked": True, "home": link["bsd_home"], "away": link["bsd_away"],
            "checked_at": link["news_checked_at"].isoformat() if link["news_checked_at"] else None,
            "absences": absences, "returned_since": returned,
            "lineups": (json.loads(lu["data"]) if lu else None), "lineups_fetched_at": lu["fetched_at"].isoformat() if lu else None}


async def news_events(matchup_id: int) -> dict:
    """The absence events (already out at the first check / went out / came back) for the 1X2 chart."""
    link = await db.fetchrow(
        """select l.event_id, l.news_first_checked_at, m.home_team, m.away_team
           from matchups m join bsd_event_links l on l.matchup_id = m.id where m.id = $1""", matchup_id)
    if link is None:
        return {"linked": False, "events": []}
    rows = await db.fetch(
        """select side, name, availability, injury_type, first_seen, gone_at from bsd_absences where matchup_id = $1 order by first_seen""", matchup_id)
    return {"linked": True, "home": link["home_team"], "away": link["away_team"], "events": bsd_news.absence_events([dict(r) for r in rows], link.get("news_first_checked_at"))}


# ------------------------------------------------------------------------------------------ consensus odds
_PIN = """select captured_at, home_price, draw_price, away_price, fair_home_prob, fair_draw_prob, fair_away_prob
          from market_snapshots where matchup_id = $1 and market_type = 'moneyline' and period = 0 and is_alternate = false
            and status is distinct from 'suspended' and fair_home_prob is not null and draw_price is not null"""


def _pin_json(row) -> dict | None:
    if row is None:
        return None
    return {"fair": [row["fair_home_prob"], row["fair_draw_prob"], row["fair_away_prob"]],
            "odds": [row["home_price"], row["draw_price"], row["away_price"]],
            "margin_pct": (sum(1.0 / row[k] for k in ("home_price", "draw_price", "away_price")) - 1.0) * 100.0,
            "captured_at": row["captured_at"].isoformat()}


async def fetch_odds(matchup_id: int) -> dict:
    """Read and store the consensus 1X2 / over-under 2.5 of one linked match (one request). A snapshot is stored
    only when the prices changed."""
    link = await db.fetchrow(
        "select l.event_id, m.start_time from matchups m join bsd_event_links l on l.matchup_id = m.id where m.id = $1", matchup_id)
    if link is None:
        raise LookupError("link the match to a BSD event first")
    b = _client().budget
    before = b.used_today
    cons = bsd_odds.parse_consensus(await _client().event_odds(link["event_id"]))
    stored = False
    if cons is not None:
        last = await db.fetchrow(
            "select home_odd, draw_odd, away_odd, over25_odd, under25_odd from bsd_odds_snapshots where matchup_id = $1 order by captured_at desc limit 1", matchup_id)
        same = last is not None and [last["home_odd"], last["draw_odd"], last["away_odd"], last["over25_odd"], last["under25_odd"]] == cons["odds"] + [cons["over25"], cons["under25"]]
        if not same:
            await db.execute(
                """insert into bsd_odds_snapshots (matchup_id, event_id, last_change_at, last_update_at, next_update_at, home_odd, draw_odd, away_odd,
                                                   over25_odd, under25_odd, fair_home, fair_draw, fair_away, margin_pct)
                   values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)""",
                matchup_id, link["event_id"], cons["last_change_at"], cons["last_update_at"], cons["next_update_at"], *cons["odds"],
                cons["over25"], cons["under25"], *cons["fair"], cons["margin_pct"])
            stored = True
    await db.execute("update bsd_event_links set odds_checked_at = now(), odds_next_at = $2 where matchup_id = $1",
                     matchup_id, cons["next_update_at"] if cons else None)
    return {"requests_used": b.used_today - before, "priced": cons is not None, "stored": stored}


async def odds_panel(matchup_id: int) -> dict:
    link = await db.fetchrow("select event_id from bsd_event_links where matchup_id = $1", matchup_id)
    if link is None:
        return {"linked": False}
    latest = await db.fetchrow(
        """select captured_at, last_change_at, last_update_at, next_update_at, home_odd, draw_odd, away_odd, over25_odd, under25_odd,
                  fair_home, fair_draw, fair_away, margin_pct from bsd_odds_snapshots where matchup_id = $1 order by captured_at desc limit 1""", matchup_id)
    pin_latest = await db.fetchrow(_PIN + " order by captured_at desc limit 1", matchup_id)
    if latest is None:
        return {"linked": True, "priced": False, "pinnacle_latest": _pin_json(pin_latest)}
    first = await db.fetchrow("select fair_home, fair_draw, fair_away, captured_at from bsd_odds_snapshots where matchup_id = $1 order by captured_at asc limit 1", matchup_id)
    n = await db.fetchval("select count(*) from bsd_odds_snapshots where matchup_id = $1", matchup_id)
    changed = latest["last_change_at"] or latest["last_update_at"] or latest["captured_at"]
    pin_then = await db.fetchrow(_PIN + " and captured_at <= $2 order by captured_at desc limit 1", matchup_id, changed)
    ref = _pin_json(pin_then) or _pin_json(pin_latest)
    fair = [latest["fair_home"], latest["fair_draw"], latest["fair_away"]]
    odds = [latest["home_odd"], latest["draw_odd"], latest["away_odd"]]
    cmp = bsd_odds.compare(fair, odds, ref)
    move = [(fair[i] - first[k]) * 100.0 for i, k in enumerate(("fair_home", "fair_draw", "fair_away"))] if n > 1 else None
    now = datetime.now(timezone.utc)
    return {"linked": True, "priced": True, "odds": odds, "fair": fair, "margin_pct": latest["margin_pct"],
            "over25": latest["over25_odd"], "under25": latest["under25_odd"], **cmp, "move_pp": move, "snapshots": int(n),
            "pinnacle": ref, "pinnacle_is_same_time": pin_then is not None, "pinnacle_latest": _pin_json(pin_latest),
            "last_change_at": changed.isoformat(), "next_update_at": latest["next_update_at"].isoformat() if latest["next_update_at"] else None,
            "age_hours": round((now - changed).total_seconds() / 3600.0, 2)}


# ------------------------------------------------------------------------------------------ background passes
async def _upcoming_links(round_label: str | None) -> list:
    cond, params = ("m.is_monitored = true", []) if round_label is None else _round_condition(round_label)
    return await db.fetch(
        f"""select m.id as matchup_id, m.start_time as kickoff, l.news_checked_at, l.odds_checked_at, l.odds_next_at,
                   l.forecast_checked_at, l.schedule_checked_at, l.context_checked_at
            from matchups m join bsd_event_links l on l.matchup_id = m.id
            where {cond} and m.start_time > now() and m.mjp_round_label is distinct from '__deleting__' order by m.start_time""", *params)


async def refresh_news_round(round_label: str | None = None, max_matches: int = 6, reserve: int = 500) -> dict:
    rows = await _upcoming_links(round_label)
    b = _client().budget
    matches = [{"matchup_id": r["matchup_id"], "kickoff": r["kickoff"], "last_fetch": r["news_checked_at"], "next_update_at": None} for r in rows]
    chosen = bsd_odds.plan_refresh(matches, datetime.now(timezone.utc), max(0, (b.remaining() - reserve) // 3), max_n=max_matches)
    report = {"requests_used": 0, "refreshed": [], "errors": []}
    before = b.used_today
    for m in chosen:
        try:
            out = await refresh_news(m["matchup_id"])
        except BudgetExceeded as exc:
            report["errors"].append(str(exc))
            break
        except (BsdError, LookupError) as exc:
            report["errors"].append(f"match {m['matchup_id']}: {exc}")
            continue
        report["refreshed"].append({"matchup_id": m["matchup_id"], **{k: out[k] for k in ("absent", "lineup_status")}})
        report["errors"].extend(out["errors"])
    report["requests_used"] = b.used_today - before
    return report


async def fetch_odds_round(round_label: str | None = None, max_matches: int = 12, reserve: int = 500) -> dict:
    rows = await _upcoming_links(round_label)
    b = _client().budget
    matches = [{"matchup_id": r["matchup_id"], "kickoff": r["kickoff"], "last_fetch": r["odds_checked_at"], "next_update_at": r["odds_next_at"]} for r in rows]
    chosen = bsd_odds.plan_refresh(matches, datetime.now(timezone.utc), max(0, b.remaining() - reserve), max_n=max_matches)
    report = {"requests_used": 0, "fetched": [], "errors": []}
    before = b.used_today
    for m in chosen:
        try:
            out = await fetch_odds(m["matchup_id"])
        except BudgetExceeded as exc:
            report["errors"].append(str(exc))
            break
        except (BsdError, LookupError) as exc:
            report["errors"].append(f"match {m['matchup_id']}: {exc}")
            continue
        report["fetched"].append({"matchup_id": m["matchup_id"], "priced": out["priced"], "stored": out["stored"]})
    report["requests_used"] = b.used_today - before
    return report
