"""The rest of BSD's free data, joined to what the tool already holds about a match: BSD's goals-model
forecast, Polymarket prices, head-to-head and form, schedule changes (kickoff moved / postponed), a side-by-side
"market views" panel next to Pinnacle's fair probabilities, and a per-source scorecard that measures, over
settled matches, whether any of it does better than Pinnacle. Descriptive only.

Request cost per linked match: forecasts 2 (model + Polymarket), schedule 1, context 3 (head-to-head + two
teams' form, at most once a day). With the 7,500-a-day free allowance and a ~17-match round that is a few hundred
a day at most; the background passes use BSD's own cadence plus the same reserve as the other jobs."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

from app import bsd_client as _bsd
from app import bsd_events, bsd_odds, bsd_views, db, team_research
from app.bsd_budget import BudgetExceeded
from app.bsd_client import BsdClient, BsdError
from app.bsd_service import _PIN, _pin_json, _upcoming_links

logger = logging.getLogger("bsd_extra")

CONTEXT_TTL = timedelta(hours=24)
SCHEDULE_EVERY = timedelta(hours=3)


def _client() -> BsdClient:
    return _bsd.client


def _same(a: dict | None, b: dict, keys: tuple[str, ...]) -> bool:
    if a is None:
        return False
    return all(abs((a[k] or 0.0) - (b[k] or 0.0)) < 5e-4 for k in keys)


# --------------------------------------------------------------------------------------------- forecasts
async def _store_forecast(matchup_id: int, event_id: int, source: str, probs: list[float], extra: dict, detail: dict) -> bool:
    last = await db.fetchrow(
        """select p_home, p_draw, p_away, xg_home, xg_away, over25, btts from bsd_forecasts
           where matchup_id = $1 and source = $2 order by captured_at desc limit 1""", matchup_id, source)
    new = {"p_home": probs[0], "p_draw": probs[1], "p_away": probs[2], "xg_home": extra.get("xg_home"), "xg_away": extra.get("xg_away"),
           "over25": extra.get("over25"), "btts": extra.get("btts")}
    if _same(last, new, tuple(new)):
        return False
    await db.execute(
        """insert into bsd_forecasts (matchup_id, event_id, source, p_home, p_draw, p_away, xg_home, xg_away, over25, btts, detail)
           values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)""",
        matchup_id, event_id, source, *new.values(), json.dumps(detail))
    return True


async def fetch_forecasts(matchup_id: int) -> dict:
    """Read BSD's forecast and Polymarket prices for one linked match (2 requests); a row is stored only when the
    numbers moved."""
    link = await db.fetchrow("select event_id from bsd_event_links where matchup_id = $1", matchup_id)
    if link is None:
        raise LookupError("link the match to a BSD event first")
    b = _client().budget
    before = b.used_today
    eid = link["event_id"]
    out = {"model": False, "polymarket": False, "stored": []}
    pred = bsd_views.parse_prediction(await _client().event_prediction(eid))
    if pred is not None:
        out["model"] = True
        if await _store_forecast(matchup_id, eid, "model", pred["probs"], pred,
                                 {"likely_score": pred["likely_score"], "confidence": pred["confidence"], "version": pred["version"]}):
            out["stored"].append("model")
    poly = bsd_views.parse_polymarket(await _client().event_polymarket(eid))
    if poly is not None:
        out["polymarket"] = True
        if await _store_forecast(matchup_id, eid, "polymarket", poly["probs"], poly,
                                 {"raw_sum": poly["raw_sum"], "liquidity": poly["liquidity"], "volume_24h": poly["volume_24h"]}):
            out["stored"].append("polymarket")
    await db.execute("update bsd_event_links set forecast_checked_at = now() where matchup_id = $1", matchup_id)
    out["requests_used"] = b.used_today - before
    return out


# --------------------------------------------------------------------------------------------- schedule
async def check_schedule(matchup_id: int) -> dict:
    """One request: has BSD moved this match's kickoff, postponed it or dropped it?"""
    row = await db.fetchrow(
        """select l.event_id, l.bsd_kickoff, m.start_time from bsd_event_links l join matchups m on m.id = l.matchup_id
           where l.matchup_id = $1""", matchup_id)
    if row is None:
        raise LookupError("link the match to a BSD event first")
    b = _client().budget
    before = b.used_today
    raw = await _client().event(row["event_id"])
    ev = bsd_events.parse_event(raw) if raw else None
    if ev is None:
        alerts = [{"kind": "missing", "old": "", "new": "missing", "text": "BSD no longer returns this event"}]
    else:
        alerts = bsd_views.schedule_alerts(row["bsd_kickoff"], row["start_time"], ev)
    new = []
    for a in alerts:
        got = await db.fetchval(
            """insert into bsd_alerts (matchup_id, kind, old_value, new_value, text) values ($1,$2,$3,$4,$5)
               on conflict (matchup_id, kind, old_value, new_value) do nothing returning id""",
            matchup_id, a["kind"], a["old"] or "", a["new"] or "", a["text"])
        if got is not None:
            new.append(a)
    if ev is not None and ev["kickoff"] is not None:
        await db.execute("update bsd_event_links set bsd_kickoff = $2, schedule_checked_at = now() where matchup_id = $1", matchup_id, ev["kickoff"])
    else:
        await db.execute("update bsd_event_links set schedule_checked_at = now() where matchup_id = $1", matchup_id)
    return {"requests_used": b.used_today - before, "alerts": alerts, "new_alerts": new}


# --------------------------------------------------------------------------------------------- context
async def fetch_context(matchup_id: int) -> dict:
    """Head-to-head and each team's last-5 form (3 requests)."""
    link = await db.fetchrow("select event_id, home_team_id, away_team_id from bsd_event_links where matchup_id = $1", matchup_id)
    if link is None:
        raise LookupError("link the match to a BSD event first")
    b = _client().budget
    before = b.used_today
    h2h = bsd_views.parse_h2h(await _client().event_h2h(link["event_id"]))
    forms = []
    for tid in (link["home_team_id"], link["away_team_id"]):
        forms.append(bsd_views.parse_form(await _client().team_form(tid)) if tid else None)
    await db.execute(
        """insert into bsd_context (matchup_id, fetched_at, h2h, form_home, form_away) values ($1, now(), $2, $3, $4)
           on conflict (matchup_id) do update set fetched_at = now(), h2h = $2, form_home = $3, form_away = $4""",
        matchup_id, json.dumps(h2h), json.dumps(forms[0]), json.dumps(forms[1]))
    await db.execute("update bsd_event_links set context_checked_at = now() where matchup_id = $1", matchup_id)
    situation = False
    try:
        situation = bool((await fetch_situation(matchup_id))["situation"])
    except (BsdError, LookupError) as exc:
        logger.info("situation skipped for %s: %s", matchup_id, exc)
    research = False
    try:
        research = bool((await fetch_research(matchup_id))["research"])
    except (BsdError, LookupError) as exc:
        logger.info("research skipped for %s: %s", matchup_id, exc)
    return {"requests_used": b.used_today - before, "h2h": h2h is not None, "form_home": forms[0] is not None, "form_away": forms[1] is not None, "situation": situation, "research": research}


_standings_cache: dict[int, tuple[datetime, dict]] = {}
_league_names: dict[int, str] = {}
STANDINGS_TTL = timedelta(hours=6)


async def fetch_situation(matchup_id: int) -> dict:
    """Stakes, schedule and conditions: the event detail (weather, pitch, derby, travel, coaches, referee id), the league table,
    each team's fixtures from 14 days before to 10 days after kickoff (rest and congestion) and the referee's record.
    About 5-8 requests; the league table is shared by every match of the league for six hours."""
    row = await db.fetchrow(
        """select l.event_id, l.home_team_id, l.away_team_id, m.start_time from bsd_event_links l join matchups m on m.id = l.matchup_id
           where l.matchup_id = $1""", matchup_id)
    if row is None:
        raise LookupError("link the match to a BSD event first")
    b = _client().budget
    before = b.used_today
    c = _client()
    ko = row["start_time"]
    raw = await c.event(row["event_id"]) or {}
    lid = raw.get("league_id")
    standings = None
    if lid is not None:
        cached = _standings_cache.get(lid)
        if cached and datetime.now(timezone.utc) - cached[0] < STANDINGS_TTL:
            standings = cached[1]
        else:
            try:
                standings = await c.league_standings(lid)
                _standings_cache[lid] = (datetime.now(timezone.utc), standings)
            except BsdError as exc:
                logger.info("standings unavailable: %s", exc)
    d0, d1 = (ko - timedelta(days=14)).date().isoformat(), (ko + timedelta(days=10)).date().isoformat()
    fx = []
    for tid in (row["home_team_id"], row["away_team_id"]):
        try:
            fx.append(await c.team_fixtures(tid, d0, d1) if tid else [])
        except BsdError as exc:
            logger.info("fixtures unavailable for %s: %s", tid, exc)
            fx.append([])
    for f in fx[0] + fx[1]:
        other = f.get("league_id")
        if other is not None and other != lid and other not in _league_names and len(_league_names) < 500:
            try:
                _league_names[other] = (await c.league(other)).get("name") or ""
            except BsdError:
                _league_names[other] = ""
            if b.used_today - before > 14:
                break
    referee = None
    if raw.get("referee_id"):
        try:
            referee = await c.referee(raw["referee_id"])
        except BsdError:
            pass
    sit = bsd_views.parse_situation(raw, standings, fx[0], fx[1], _league_names, referee, ko)
    sit["fetched_at"] = datetime.now(timezone.utc).isoformat()
    await db.execute(
        """insert into bsd_context (matchup_id, situation) values ($1, $2)
           on conflict (matchup_id) do update set situation = $2""", matchup_id, json.dumps(sit))
    return {"requests_used": b.used_today - before, "situation": sit}


# --------------------------------------------------------------------------------------------- research: form in depth, absentee importance
_rating_cache: dict[int, tuple[datetime, dict]] = {}
_league_rating_at: dict[int, datetime] = {}
RATING_TTL = timedelta(hours=24)
MAX_NEW_INCIDENTS = 24          # finished games never change, so each is read once and kept; this caps one call's cost
MAX_TEAM_RATING_LOOKUPS = 8


def _rating_item(x: dict) -> dict:
    return {"rank_in_league": x.get("rank_in_league"), "league_teams": x.get("league_teams"), "global_rating": x.get("global_rating"), "rating": x.get("rating")}


async def _ratings_for(c, team_ids: set[int], league_id) -> dict[int, dict]:
    """BSD's current strength rating of each team: the league list covers same-league opponents in one request, cup / European
    opponents are looked up one by one (capped)."""
    now = datetime.now(timezone.utc)

    def known():
        return {t: v for t, (at, v) in _rating_cache.items() if now - at < RATING_TTL and t in team_ids}
    if league_id is not None and not (league_id in _league_rating_at and now - _league_rating_at[league_id] < RATING_TTL):
        try:
            for x in await c.ratings(league_id=league_id):
                tid = (x.get("team") or {}).get("id")
                if tid is not None:
                    _rating_cache[tid] = (now, _rating_item(x))
            _league_rating_at[league_id] = now
        except BsdError as exc:
            logger.info("league ratings unavailable: %s", exc)
    missing = [t for t in team_ids if t not in known()]
    for tid in missing[:MAX_TEAM_RATING_LOOKUPS]:
        try:
            rows = await c.ratings(team_id=tid)
        except BsdError:
            continue
        if rows:
            _rating_cache[tid] = (now, _rating_item(rows[0]))
    return known()


async def _incidents_for(c, event_ids: list[int]) -> dict[int, dict]:
    """Compact incident summaries of finished games, from the cache table or read once (never more than MAX_NEW_INCIDENTS a call)."""
    out: dict[int, dict] = {}
    if not event_ids:
        return out
    for r in await db.fetch("select event_id, data from bsd_incidents where event_id = any($1::bigint[])", event_ids):
        out[r["event_id"]] = _loads(r["data"])
    new = 0
    for eid in event_ids:
        if eid in out or new >= MAX_NEW_INCIDENTS:
            continue
        try:
            raw = await c.event_incidents(eid)
        except BsdError as exc:
            logger.info("incidents unavailable for %s: %s", eid, exc)
            continue
        new += 1
        comp = team_research.compact_incidents(raw)
        out[eid] = comp
        await db.execute("insert into bsd_incidents (event_id, data) values ($1, $2) on conflict (event_id) do nothing", eid, json.dumps(comp))
    if new:
        await db.execute("delete from bsd_incidents where fetched_at < now() - interval '150 days'")
    return out


async def fetch_research(matchup_id: int) -> dict:
    """For both teams: the last five games in all competitions and the last five at the relevant venue, each with the opponent's strength
    and what happened (goals, cards, penalties, VAR), plus the season stats of the whole squad (to judge how key an absentee is).
    About 2 fixture lists, up to ~20 match incident lists (kept for good), a few ratings and 2 squad-stats requests."""
    row = await db.fetchrow(
        """select l.event_id, l.home_team_id, l.away_team_id, m.start_time from bsd_event_links l join matchups m on m.id = l.matchup_id
           where l.matchup_id = $1""", matchup_id)
    if row is None:
        raise LookupError("link the match to a BSD event first")
    c = _client()
    b = c.budget
    before = b.used_today
    ko = row["start_time"]
    raw = await c.event(row["event_id"]) or {}
    main_lid, season_id = raw.get("league_id"), raw.get("season_id")
    d0, d1 = (ko - timedelta(days=130)).date().isoformat(), ko.date().isoformat()
    teams = {"home": row["home_team_id"], "away": row["away_team_id"]}
    games, picks = {}, {}
    for side, tid in teams.items():
        fx = []
        if tid:
            try:
                fx = await c.team_fixtures(tid, d0, d1, limit=60)
            except BsdError as exc:
                logger.info("fixtures unavailable for %s: %s", tid, exc)
        g = team_research.finished_before(fx, tid, ko)
        games[side] = g
        picks[side] = {"overall": g[-5:], "venue": [x for x in g if (x.get("home_team_id") == tid) == (side == "home")][-5:]}
    wanted = {f["id"]: f for side in picks for part in picks[side].values() for f in part if f.get("id") is not None}
    incidents = await _incidents_for(c, list(wanted))
    opp_ids = {(f.get("away_team_id") if f.get("home_team_id") == teams[side] else f.get("home_team_id")) for side in picks for part in picks[side].values() for f in part}
    ratings = await _ratings_for(c, {t for t in opp_ids | set(teams.values()) if t is not None}, main_lid)
    names = dict(_league_names)
    for f in wanted.values():
        other = f.get("league_id")
        if other is not None and other != main_lid and other not in names and len(_league_names) < 500:
            try:
                _league_names[other] = (await c.league(other)).get("name") or ""
            except BsdError:
                _league_names[other] = ""
            names[other] = _league_names[other]
    form = {}
    for side, tid in teams.items():
        own = (ratings.get(tid) or {}).get("global_rating")
        def entries(part):
            return [team_research.form_entry(f, tid, incidents.get(f.get("id")), ratings, own, main_lid, names) for f in part]
        form[side] = {"overall": entries(picks[side]["overall"]), "venue": entries(picks[side]["venue"])}
    squads = {}
    for side, tid in teams.items():
        squads[side] = []
        if tid and season_id:
            try:
                squads[side] = team_research.squad_compact(await c.team_player_stats(tid, season_id))
            except BsdError as exc:
                logger.info("squad stats unavailable for %s: %s", tid, exc)
    research = {"fetched_at": datetime.now(timezone.utc).isoformat(), "form": form, "squads": squads,
                "ratings": {side: ratings.get(tid) for side, tid in teams.items()}}
    await db.execute(
        """insert into bsd_context (matchup_id, research) values ($1, $2)
           on conflict (matchup_id) do update set research = $2""", matchup_id, json.dumps(research))
    return {"requests_used": b.used_today - before, "games": {s: len(v["overall"]) for s, v in form.items()}, "research": research}


# --------------------------------------------------------------------------------------------- panel
async def _pin_asof(matchup_id: int, when: datetime | None, latest) -> dict | None:
    if when is not None:
        r = await db.fetchrow(_PIN + " and captured_at <= $2 order by captured_at desc limit 1", matchup_id, when)
        if r is not None:
            return _pin_json(r)
    return _pin_json(latest)


def _loads(v):
    return json.loads(v) if isinstance(v, str) else v


async def views_panel(matchup_id: int) -> dict:
    """Pinnacle, BSD's consensus, BSD's model and Polymarket side by side, plus schedule alerts and context."""
    link = await db.fetchrow(
        "select l.event_id, m.home_team, m.away_team from bsd_event_links l join matchups m on m.id = l.matchup_id where l.matchup_id = $1", matchup_id)
    if link is None:
        return {"linked": False}
    latest_pin = await db.fetchrow(_PIN + " order by captured_at desc limit 1", matchup_id)
    pin = _pin_json(latest_pin)
    rows = [{"name": "pinnacle", "probs": pin["fair"], "at": pin["captured_at"], "delta_pp": [0.0, 0.0, 0.0], "off_market": False,
             "extra": {"margin_pct": pin["margin_pct"]}}] if pin else []
    cons = await db.fetchrow(
        """select captured_at, last_change_at, fair_home, fair_draw, fair_away, margin_pct, over25_odd, under25_odd
           from bsd_odds_snapshots where matchup_id = $1 order by captured_at desc limit 1""", matchup_id)
    if cons is not None:
        when = cons["last_change_at"] or cons["captured_at"]
        ref = await _pin_asof(matchup_id, when, latest_pin)
        probs = [cons["fair_home"], cons["fair_draw"], cons["fair_away"]]
        rows.append({"name": "consensus", "probs": probs, "at": when.isoformat(), **bsd_views.compare_to_pinnacle(probs, ref["fair"] if ref else None),
                     "extra": {"margin_pct": cons["margin_pct"]}})
    for src in ("model", "polymarket"):
        f = await db.fetchrow(
            """select captured_at, p_home, p_draw, p_away, xg_home, xg_away, over25, btts, detail from bsd_forecasts
               where matchup_id = $1 and source = $2 order by captured_at desc limit 1""", matchup_id, src)
        if f is None:
            continue
        ref = await _pin_asof(matchup_id, f["captured_at"], latest_pin)
        probs = [f["p_home"], f["p_draw"], f["p_away"]]
        extra = {"xg_home": f["xg_home"], "xg_away": f["xg_away"], "over25": f["over25"], "btts": f["btts"], **(_loads(f["detail"]) or {})}
        rows.append({"name": src, "probs": probs, "at": f["captured_at"].isoformat(),
                     **bsd_views.compare_to_pinnacle(probs, ref["fair"] if ref else None), "extra": extra})
    alerts = await db.fetch("select kind, old_value, new_value, text, created_at from bsd_alerts where matchup_id = $1 order by created_at desc limit 10", matchup_id)
    ctx = await db.fetchrow("select fetched_at, h2h, form_home, form_away, situation, research from bsd_context where matchup_id = $1", matchup_id)
    return {"linked": True, "home": link["home_team"], "away": link["away_team"], "sources": rows, "agreement": bsd_views.agreement([{"name": r["name"], "probs": r["probs"]} for r in rows]),
            "alerts": [{"kind": a["kind"], "old": a["old_value"], "new": a["new_value"], "text": a["text"], "at": a["created_at"].isoformat()} for a in alerts],
            "context": None if ctx is None else {"fetched_at": ctx["fetched_at"].isoformat(), "h2h": _loads(ctx["h2h"]),
                                                 "form_home": _loads(ctx["form_home"]), "form_away": _loads(ctx["form_away"]), "situation": _loads(ctx["situation"]), "research": _loads(ctx["research"])}}


# --------------------------------------------------------------------------------------------- scorecard
async def sources_scorecard() -> dict:
    """Per source, on settled matches that every source covers: favourite hit rate, Brier score and log-loss of
    the last probabilities stored at or before kickoff. Settled = a final score entered (typed or from BSD)."""
    settled = await db.fetch(
        """select m.id, m.start_time, m.home_score, m.away_score from matchups m join bsd_event_links l on l.matchup_id = m.id
           where m.home_score is not null and m.away_score is not null and m.mjp_round_label is distinct from '__deleting__'""")
    ids = [r["id"] for r in settled]
    sources: dict[int, dict] = {i: {} for i in ids}
    if ids:
        for r in await db.fetch(
                """select distinct on (s.matchup_id) s.matchup_id, s.fair_home_prob, s.fair_draw_prob, s.fair_away_prob
                   from market_snapshots s join matchups m on m.id = s.matchup_id
                   where s.matchup_id = any($1::bigint[]) and s.market_type = 'moneyline' and s.period = 0 and s.is_alternate = false
                     and s.status is distinct from 'suspended' and s.fair_home_prob is not null and s.draw_price is not null
                     and s.captured_at <= m.start_time order by s.matchup_id, s.captured_at desc""", ids):
            sources[r["matchup_id"]]["pinnacle"] = [r["fair_home_prob"], r["fair_draw_prob"], r["fair_away_prob"]]
        for r in await db.fetch(
                """select distinct on (o.matchup_id) o.matchup_id, o.fair_home, o.fair_draw, o.fair_away
                   from bsd_odds_snapshots o join matchups m on m.id = o.matchup_id
                   where o.matchup_id = any($1::bigint[]) and o.captured_at <= m.start_time order by o.matchup_id, o.captured_at desc""", ids):
            sources[r["matchup_id"]]["consensus"] = [r["fair_home"], r["fair_draw"], r["fair_away"]]
        for r in await db.fetch(
                """select distinct on (f.matchup_id, f.source) f.matchup_id, f.source, f.p_home, f.p_draw, f.p_away
                   from bsd_forecasts f join matchups m on m.id = f.matchup_id
                   where f.matchup_id = any($1::bigint[]) and f.captured_at <= m.start_time order by f.matchup_id, f.source, f.captured_at desc""", ids):
            sources[r["matchup_id"]][r["source"]] = [r["p_home"], r["p_draw"], r["p_away"]]
    from app.scorecard import result_side
    matches = [{"result": result_side(r["home_score"], r["away_score"]), "sources": sources[r["id"]]} for r in settled]
    coverage = {n: sum(1 for m in matches if m["sources"].get(n)) for n in ("pinnacle", "consensus", "model", "polymarket")}
    # compare only the sources that exist for at least one settled match; Polymarket is often absent, so it is
    # scored on its own (its matches only) when included - see "compare" below
    out = {"settled_linked": len(matches), "coverage": coverage, "compare": {}}
    for label, names in (("pinnacle_vs_bsd", ("pinnacle", "consensus", "model")), ("with_polymarket", ("pinnacle", "consensus", "model", "polymarket"))):
        sub = [{"result": m["result"], "sources": {n: m["sources"][n] for n in names if m["sources"].get(n)}} for m in matches]
        sub = [m for m in sub if all(n in m["sources"] for n in names)]
        out["compare"][label] = bsd_views.score_sources(sub) if sub else {"matches": 0, "sources": []}
    return out


# --------------------------------------------------------------------------------------------- background passes
async def _round(round_label, key: str, one, requests_each: int, max_matches: int, reserve: int, last_key: str,
                 due_fn=None) -> dict:
    rows = await _upcoming_links(round_label)
    b = _client().budget
    now = datetime.now(timezone.utc)
    matches = [{"matchup_id": r["matchup_id"], "kickoff": r["kickoff"], "last_fetch": r[last_key], "next_update_at": None} for r in rows]
    chosen = due_fn(matches, now) if due_fn else bsd_odds.plan_refresh(matches, now, max(0, (b.remaining() - reserve) // requests_each), max_n=max_matches)
    report = {"requests_used": 0, key: [], "errors": []}
    before = b.used_today
    for m in chosen:
        if b.remaining() - reserve < requests_each:
            break
        try:
            out = await one(m["matchup_id"])
        except BudgetExceeded as exc:
            report["errors"].append(str(exc))
            break
        except (BsdError, LookupError) as exc:
            report["errors"].append(f"match {m['matchup_id']}: {exc}")
            continue
        report[key].append({"matchup_id": m["matchup_id"], **{k: v for k, v in out.items() if k in ("stored", "new_alerts", "model", "polymarket")}})
    report["requests_used"] = b.used_today - before
    return report


async def refresh_forecasts_round(round_label: str | None = None, max_matches: int = 12, reserve: int = 500) -> dict:
    return await _round(round_label, "fetched", fetch_forecasts, 2, max_matches, reserve, "forecast_checked_at")


def _schedule_due(max_n: int):
    def pick(matches, now):
        due = [m for m in matches if m["last_fetch"] is None or now - m["last_fetch"] >= (SCHEDULE_EVERY if (m["kickoff"] - now) > timedelta(hours=6) else timedelta(hours=1))]
        return sorted(due, key=lambda m: m["kickoff"])[:max_n]
    return pick


async def check_schedule_round(round_label: str | None = None, max_matches: int = 30, reserve: int = 500) -> dict:
    return await _round(round_label, "checked", check_schedule, 1, max_matches, reserve, "schedule_checked_at", due_fn=_schedule_due(max_matches))


def _context_due(max_n: int):
    def pick(matches, now):
        due = [m for m in matches if m["last_fetch"] is None or now - m["last_fetch"] >= CONTEXT_TTL]
        return sorted(due, key=lambda m: m["kickoff"])[:max_n]
    return pick


async def refresh_context_round(round_label: str | None = None, max_matches: int = 6, reserve: int = 500) -> dict:
    return await _round(round_label, "fetched", fetch_context, 40, max_matches, reserve, "context_checked_at", due_fn=_context_due(max_matches))
