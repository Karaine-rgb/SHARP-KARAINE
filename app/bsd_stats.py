"""Team statistics on demand, from BSD: averages over a team's last N games split by venue and by opponent strength,
the league table with season xG, team ratings, season totals of every player, and the full statistics and shot map of one
finished game. Descriptive only.

Nothing here is written to the database: answers are kept in memory for a few hours (a finished game for a day), so a
restart simply reads them again. Cost when nothing is in memory: 2 requests for the match context (event, league ratings),
then 2 for team averages, 1 for the table, 1-2 for a squad, 2 for the list of games and 2 for one game."""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from app import bsd_client as _bsd
from app import db
from app.bsd_client import BsdError
from app.bsd_views import _flatten_standings

logger = logging.getLogger("bsd_stats")

HOUR = timedelta(hours=1)
MAX_CACHED = 400
_cache: OrderedDict[tuple, tuple[datetime, object]] = OrderedDict()
_locks: dict[tuple, asyncio.Lock] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _cached(key: tuple, ttl: timedelta, load):
    """The stored answer while it is fresh, else one load (two callers asking at once share it). Errors are not stored."""
    lock = _locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = _cache.get(key)
        if hit and _now() < hit[0]:
            _cache.move_to_end(key)
            return hit[1]
        value = await load()
        _cache[key] = (_now() + ttl, value)
        _cache.move_to_end(key)
        while len(_cache) > MAX_CACHED:
            old, _ = _cache.popitem(last=False)
            if old in _locks and not _locks[old].locked():
                del _locks[old]
        return value


def clear() -> None:
    _cache.clear()
    _locks.clear()


# --------------------------------------------------------------------------------------------- the statistics and their names
# BSD sends duels, crosses, dribbles, long balls and final-third passes as "won/total (pct)". Its averages over several games are
# the mean of the PERCENTAGE, not of the count (checked against single games), so they are labelled as success rates here.
GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ("Attack", [
        ("expected_goals", "Expected goals (xG)", "dec"), ("expected_goals_on_target", "xG on target", "dec"),
        ("total_shots", "Shots", "count"), ("shots_on_target", "Shots on target", "count"), ("shots_off_target", "Shots off target", "count"),
        ("blocked_shots", "Shots blocked", "count"), ("shots_inside_box", "Shots inside the box", "count"),
        ("shots_outside_box", "Shots outside the box", "count"), ("big_chances", "Big chances", "count"),
        ("big_chances_scored", "Big chances scored", "count"), ("big_chances_missed", "Big chances missed", "count"),
        ("hit_woodwork", "Hit the woodwork", "count"), ("touches_in_penalty_area", "Touches in the box", "count"),
        ("through_balls", "Through balls", "count"), ("offsides", "Offsides", "count")]),
    ("Passing", [
        ("ball_possession", "Possession", "pct"), ("passes", "Passes", "count"), ("accurate_passes", "Accurate passes", "count"),
        ("pass_accuracy_pct", "Pass accuracy", "pct"), ("final_third_entries", "Final-third entries", "count"),
        ("final_third_phase", "Final-third passes completed", "ratio"), ("crosses", "Crosses completed", "ratio"),
        ("long_balls", "Long balls completed", "ratio"), ("dispossessed", "Dispossessed", "count")]),
    ("Defending", [
        ("tackles", "Tackles", "count"), ("total_tackles", "Total tackles", "count"), ("tackles_won", "Tackles won", "pct"),
        ("interceptions", "Interceptions", "count"), ("recoveries", "Ball recoveries", "count"), ("clearances", "Clearances", "count"),
        ("errors_lead_to_a_shot", "Errors leading to a shot", "count"), ("errors_lead_to_a_goal", "Errors leading to a goal", "count"),
        ("goalkeeper_saves", "Goalkeeper saves", "count"), ("total_saves", "Total saves", "count"), ("big_saves", "Big saves", "count"),
        ("goals_prevented", "Goals prevented by the goalkeeper", "dec"), ("penalty_saves", "Penalty saves", "count"), ("high_claims", "High claims", "count"), ("punches", "Punches", "count")]),
    ("Duels and set pieces", [
        ("duels", "Duels won", "pct"), ("ground_duels", "Ground duels won", "ratio"), ("aerial_duels", "Aerial duels won", "ratio"),
        ("dribbles", "Dribbles completed", "ratio"), ("corner_kicks", "Corners", "count"), ("free_kicks", "Free kicks", "count"),
        ("fouled_in_final_third", "Fouled in the final third", "count"), ("throw_ins", "Throw-ins", "count"), ("goal_kicks", "Goal kicks", "count")]),
    ("Discipline and other", [
        ("fouls", "Fouls", "count"), ("yellow_cards", "Yellow cards", "count"), ("red_cards", "Red cards", "count"),
        ("average_rating", "Average player rating", "dec"), ("number_of_sprints", "Sprints", "count"),
        ("distance_covered", "Distance covered", "text"), ("sprinting", "Distance sprinting", "text"),
        ("high_speed_running", "High-speed running", "text"), ("top_speed", "Top speed", "text")]),
    # BSD passes these on from its live feed without defining them, and the percentages do not match the counts
    ("Live-feed counters (not defined by BSD)", [
        ("attack", "Attacks", "count"), ("dangerous_attack", "Dangerous attacks", "count"), ("ball_safe", "Safe possession", "count"),
        ("attack_pct", "Attacks, feed's %", "pct"), ("dangerous_attack_pct", "Dangerous attacks, feed's %", "pct"), ("ball_safe_pct", "Safe possession, feed's %", "pct")]),
]
_KNOWN = {k for _, items in GROUPS for k, _, _ in items} | {"xg"}
_SAME_AS = {"total_tackles": "tackles", "total_saves": "goalkeeper_saves"}      # BSD sends these twice; the copy is shown only if it differs
SPLITS = ("overall", "home", "away", "vs_stronger", "vs_weaker")


def _fl(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _catalogue(keys: set[str]) -> list[dict]:
    """The groups with the statistics that are present, plus anything BSD adds later under its own name."""
    out = []
    for title, items in GROUPS:
        rows = [{"key": k, "label": label, "kind": kind} for k, label, kind in items if k in keys]
        if rows:
            out.append({"title": title, "stats": rows})
    extra = sorted(keys - _KNOWN)
    if extra:
        out.append({"title": "More", "stats": [{"key": k, "label": k.replace("_", " ").capitalize(), "kind": "dec"} for k in extra]})
    return out


def parse_team_form(resp: dict) -> dict:
    """One team's window: for every split the results and {stat: [average, games it was reported in]}."""
    splits = {}
    for name in SPLITS:
        s = (resp or {}).get(name) or {}
        raw = s.get("stats") or {}
        stats = {}
        for k, v in raw.items():
            avg, n = (_fl(v.get("average")), v.get("matches")) if isinstance(v, dict) else (None, None)
            if avg is not None and n:
                stats[k] = [avg, int(n)]
        splits[name] = {"matches": s.get("matches") or 0, "won": s.get("won") or 0, "drawn": s.get("drawn") or 0, "lost": s.get("lost") or 0,
                        "goals_for": s.get("goals_for") or 0, "goals_against": s.get("goals_against") or 0, "form": s.get("form") or "",
                        "points_per_match": _fl(s.get("points_per_match")), "stats": stats}
    # some leagues have no measured xG; BSD then estimates it and sends it only as "xg"
    estimated = "expected_goals" not in splits["overall"]["stats"] and "xg" in splits["overall"]["stats"]
    for s in splits.values():
        if estimated and "xg" in s["stats"]:
            s["stats"]["expected_goals"] = s["stats"]["xg"]
        s["stats"].pop("xg", None)
    for copy, original in _SAME_AS.items():
        if all(s["stats"].get(copy) == s["stats"].get(original) for s in splits.values()):
            for s in splits.values():
                s["stats"].pop(copy, None)
    return {"name": resp.get("team_name"), "from": str(resp.get("from_date") or "")[:10], "to": str(resp.get("to_date") or "")[:10],
            "xg_estimated": estimated, "splits": splits}


# --------------------------------------------------------------------------------------------- the match and its teams
async def _context(matchup_id: int) -> dict:
    row = await db.fetchrow(
        """select l.event_id, l.home_team_id, l.away_team_id, l.bsd_home, l.bsd_away, m.start_time
           from bsd_event_links l join matchups m on m.id = l.matchup_id where l.matchup_id = $1""", matchup_id)
    if row is None:
        raise LookupError("link the match to a BSD event first")
    # BSD's own names: its team ids follow BSD's home/away order, which a hand-made link can have the other way round
    return {"event_id": row["event_id"], "kickoff": row["start_time"],
            "teams": {"home": {"id": row["home_team_id"], "name": row["bsd_home"] or "Home team"}, "away": {"id": row["away_team_id"], "name": row["bsd_away"] or "Away team"}}}


async def _event(event_id: int) -> dict:
    async def load():
        return await _bsd.client.event(event_id) or {}
    return await _cached(("event", event_id), 6 * HOUR, load)


async def _league_ratings(league_id: int) -> list[dict]:
    return await _cached(("ratings", league_id), 6 * HOUR, lambda: _bsd.client.ratings(league_id=league_id))


async def _team_rating(team_id: int, league_id: int | None) -> dict | None:
    """BSD's rating row of a team: from the league's list, or looked up by itself when the match is a cup or European tie."""
    if league_id is not None:
        r = next((x for x in await _league_ratings(league_id) if (x.get("team") or {}).get("id") == team_id), None)
        if r:
            return r
    rows = await _cached(("rating", team_id), 6 * HOUR, lambda: _bsd.client.ratings(team_id=team_id))
    return rows[0] if rows else None


async def _home_league(team_id: int, event_league: int | None) -> int | None:
    """The league the team belongs to (the match itself may be a cup tie)."""
    try:
        r = await _team_rating(team_id, event_league)
    except BsdError as exc:
        logger.info("no rating for team %s: %s", team_id, exc)
        r = None
    return ((r or {}).get("league") or {}).get("id") or event_league


async def _standings(league_id: int) -> dict:
    return await _cached(("table", league_id), 2 * HOUR, lambda: _bsd.client.league_standings(league_id))


def _need(team: dict) -> int:
    if not team["id"]:
        raise LookupError(f"BSD gives no team id for {team['name']}")
    return team["id"]


# --------------------------------------------------------------------------------------------- what the panel asks for
async def team_stats(matchup_id: int, last: int = 10, league_only: bool = True) -> dict:
    ctx = await _context(matchup_id)
    event_league = (await _event(ctx["event_id"])).get("league_id") if league_only else None
    # once the match has started, the window stops before it, so it still shows what was known going in
    before = ctx["kickoff"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if ctx["kickoff"] <= _now() else None
    teams = {}
    for side, t in ctx["teams"].items():
        tid = _need(t)
        lid = await _home_league(tid, event_league) if league_only else None
        resp = await _cached(("form", tid, last, lid, before), 3 * HOUR,
                             lambda tid=tid, lid=lid: _bsd.client.team_form(tid, last, league_id=lid, before=before))
        teams[side] = {**parse_team_form(resp), "name": t["name"], "league_only": lid is not None}
    keys = {k for t in teams.values() for s in t["splits"].values() for k in s["stats"]}
    return {"last": last, "league_only": league_only, "before_kickoff": before is not None, "teams": teams, "groups": _catalogue(keys)}


def _table_rows(data: dict) -> list[dict]:
    out = []
    for r in _flatten_standings(data)[0]:
        zone = r.get("zone") if isinstance(r.get("zone"), dict) else {}
        out.append({"position": r.get("position"), "team_id": r.get("team_id"), "team": r.get("team_name"), "group": r.get("group_name"),
                    "played": r.get("played"), "won": r.get("won"), "drawn": r.get("drawn"), "lost": r.get("lost"), "gf": r.get("gf"), "ga": r.get("ga"),
                    "gd": r.get("gd"), "points": r.get("pts"), "xgf": _fl(r.get("xgf")), "xga": _fl(r.get("xga")), "xgd": _fl(r.get("xgd")),
                    "xg_games": r.get("xg_games"), "form": r.get("form"), "zone": (zone or {}).get("label"), "zone_type": (zone or {}).get("type")})
    return out


async def league_tables(matchup_id: int) -> dict:
    ctx = await _context(matchup_id)
    event_league = (await _event(ctx["event_id"])).get("league_id")
    leagues, tables = [], []
    for t in ctx["teams"].values():
        lid = await _home_league(_need(t), event_league)
        if lid is not None and lid not in leagues:
            leagues.append(lid)
    for lid in leagues:
        data = await _standings(lid)
        rows = _table_rows(data)
        if rows:
            name = next((((x.get("league") or {}).get("name")) for x in await _league_ratings(lid)), None)
            tables.append({"league_id": lid, "league": name, "season": (data.get("season") or {}).get("name"), "rows": rows})
    return {"team_ids": {s: t["id"] for s, t in ctx["teams"].items()}, "tables": tables}


def _rating_row(r: dict) -> dict:
    return {"team_id": (r.get("team") or {}).get("id"), "team": (r.get("team") or {}).get("name"), "league": (r.get("league") or {}).get("name"),
            "attack": _fl(r.get("attack")), "defence": _fl(r.get("defence")), "rating": _fl(r.get("rating")), "goals_for": _fl(r.get("goals_for")),
            "goals_against": _fl(r.get("goals_against")), "rank": r.get("rank_in_league"), "of": r.get("league_teams"),
            "global_rating": _fl(r.get("global_rating")), "global_rank": r.get("global_rank"), "matches": _fl(r.get("effective_matches"))}


async def ratings(matchup_id: int) -> dict:
    ctx = await _context(matchup_id)
    event_league = (await _event(ctx["event_id"])).get("league_id")
    teams, leagues = {}, []
    for side, t in ctx["teams"].items():
        r = await _team_rating(_need(t), event_league)
        teams[side] = {**_rating_row(r), "name": t["name"]} if r else None
        lid = ((r or {}).get("league") or {}).get("id")
        if lid is not None and lid not in leagues:
            leagues.append(lid)
    lists = []
    for lid in leagues:
        rows = [_rating_row(x) for x in await _league_ratings(lid)]
        if rows:
            lists.append({"league": rows[0]["league"], "rows": rows})
    return {"team_ids": {s: t["id"] for s, t in ctx["teams"].items()}, "teams": teams, "leagues": lists}


async def players(matchup_id: int, side: str) -> dict:
    ctx = await _context(matchup_id)
    t = ctx["teams"][side]
    tid = _need(t)
    ev = await _event(ctx["event_id"])
    lid = await _home_league(tid, ev.get("league_id"))
    season = None
    if lid is not None and lid != ev.get("league_id"):          # a cup tie: the season that matters is the one of the team's own league
        season = ((await _standings(lid)).get("season") or {}).get("id")
    season = season or ev.get("season_id")
    if not season:
        raise LookupError("BSD gives no season for this match")
    data = await _cached(("players", tid, season), 6 * HOUR, lambda: _bsd.client.team_player_stats(tid, season))
    out = []
    for p in data.get("players") or []:
        who = p.get("player") or {}
        out.append({"id": who.get("id"), "name": who.get("name") or who.get("short_name") or "?",
                    **{k: v for k, v in p.items() if k != "player" and isinstance(v, (int, float)) and not isinstance(v, bool)}})
    out.sort(key=lambda p: (-(p.get("minutes") or 0), p["name"]))
    return {"side": side, "names": {k: x["name"] for k, x in ctx["teams"].items()}, "players": out}


_DONE = ("finished", "ft", "aet", "penalties")


def _game(f: dict) -> dict:
    return {"event_id": f.get("id"), "date": str(f.get("event_date") or ""), "home": f.get("home_team"), "away": f.get("away_team"),
            "home_score": f.get("home_score"), "away_score": f.get("away_score")}


async def matches(matchup_id: int) -> dict:
    ctx = await _context(matchup_id)
    now = _now()
    until = min(ctx["kickoff"].astimezone(timezone.utc), now)
    d0, d1 = (until - timedelta(days=130)).date().isoformat(), until.date().isoformat()
    out = {}
    for side, t in ctx["teams"].items():
        tid = _need(t)
        fx = await _cached(("fixtures", tid, d0, d1), 2 * HOUR, lambda tid=tid: _bsd.client.team_fixtures(tid, d0, d1, limit=100))
        done = [f for f in fx if str(f.get("status") or "").lower() in _DONE and f.get("id") is not None and f["id"] != ctx["event_id"] and f.get("home_score") is not None]
        done.sort(key=lambda f: str(f.get("event_date") or ""), reverse=True)
        out[side] = {"name": t["name"], "games": [_game(f) for f in done[:10]]}
    this = None
    if ctx["kickoff"] <= now:
        # asked afresh while the result may still be missing from the stored copy
        ev = await _cached(("event-now", ctx["event_id"]), timedelta(minutes=10), lambda: _bsd.client.event(ctx["event_id"])) or {}
        if str(ev.get("status") or "").lower() in _DONE and ev.get("home_score") is not None:
            this = _game(ev)
    return {"teams": out, "this_match": this}


def _stat_value(v):
    """(shown text, number to compare) of one single-match statistic: 45, {"value": 4, "total": 19, "pct": 21} or "121.4 km"."""
    if isinstance(v, dict):
        if v.get("total") is not None and v.get("value") is not None:
            return {"won": v["value"], "total": v["total"], "pct": _fl(v.get("pct"))}
        return _fl(v.get("actual"))
    if isinstance(v, str):
        return v[:30]
    return _fl(v)


def parse_match(data: dict, lineups: dict | None) -> dict:
    """The statistics of the match and of each half, and the shots with the shooter's name where the lineups give it."""
    stats = (data or {}).get("stats") or {}
    periods, keys = {}, set()
    for name, block in (("match", stats), ("first_half", stats.get("first_half")), ("second_half", stats.get("second_half"))):
        sides = {}
        for side in ("home", "away"):
            raw = dict((block or {}).get(side) or {})
            if _fl(raw.get("expected_goals")) is None and isinstance(raw.get("xg"), dict):
                raw["expected_goals"] = raw["xg"].get("actual")
            raw.pop("xg", None)
            sides[side] = {k: x for k, x in ((k, _stat_value(v)) for k, v in raw.items()) if x is not None}
        for copy, original in _SAME_AS.items():
            if all(s.get(copy) == s.get(original) for s in sides.values()):
                for s in sides.values():
                    s.pop(copy, None)
        if sides["home"] or sides["away"]:
            periods[name] = sides
            keys |= set(sides["home"]) | set(sides["away"])
    names = {}
    for side in ("home", "away"):
        team = ((lineups or {}).get("lineups") or {}).get(side) or {}
        for p in (team.get("players") or []) + (team.get("substitutes") or []):
            if p.get("id") is not None:
                names[p["id"]] = p.get("name") or p.get("short_name")
    shots = []
    for s in (data or {}).get("shotmap") or []:
        pos = s.get("pos") or {}
        if s.get("sit") == "shootout":                     # a shoot-out kick is not a shot of the match
            continue
        # x is the distance from the goal being attacked and y runs from the attacking side's left (0) to its right (100), as % of the
        # pitch. Checked on 15 real games: penalties sit at x=11.5, and left-sided players shoot from low y, right-sided ones from high
        # (BSD's average_positions run the other way: there low y is the right side).
        shots.append({"home": bool(s.get("home")), "minute": s.get("min"), "added": s.get("added"), "x": _fl(pos.get("x")), "y": _fl(pos.get("y")),
                      "xg": _fl(s.get("xg")), "xgot": _fl(s.get("xgot")), "estimated": bool(s.get("xg_estimated")), "outcome": s.get("type"),
                      "situation": s.get("sit"), "body": s.get("body"), "own_goal": s.get("gtype") == "own" or s.get("sit") == "own-goal",
                      "player": names.get(s.get("player_id"))})
    shots.sort(key=lambda s: ((s["minute"] or 0), (s["added"] or 0)))
    return {"periods": periods, "groups": _catalogue(keys), "shots": shots, "xg_estimated": bool((data or {}).get("xg_estimated"))}


async def match_stats(matchup_id: int, event_id: int) -> dict:
    listing = await matches(matchup_id)
    games = [g for t in listing["teams"].values() for g in t["games"]] + ([listing["this_match"]] if listing["this_match"] else [])
    game = next((g for g in games if g["event_id"] == event_id), None)
    if game is None:
        raise LookupError("that game is not one of the two teams' recent finished games")
    try:
        recent = _now() - datetime.fromisoformat(game["date"].replace("Z", "+00:00")) < timedelta(hours=24)
    except ValueError:
        recent = True

    async def load():
        stats = await _bsd.client.event_stats(event_id)
        try:
            lineups = await _bsd.client.event_lineups(event_id) if stats.get("shotmap") else None
        except BsdError as exc:
            logger.info("lineups unavailable for %s: %s", event_id, exc)
            lineups = None
        return parse_match(stats, lineups)
    # BSD can still fill in a game in the hours after it ends
    return {"game": game, **await _cached(("match", event_id), HOUR if recent else 24 * HOUR, load)}


# --------------------------------------------------------------------------------------------- what "Ask AI" gets
def _slim(s: dict) -> dict:
    """One split reduced to what says how a team plays."""
    n, st = s["matches"], s["stats"]
    avg = lambda k: (st.get(k) or [None])[0]
    return {"matches": n, "ppg": s["points_per_match"], "gf": s["goals_for"] / n if n else None, "ga": s["goals_against"] / n if n else None, "xg": avg("expected_goals"),
            "shots": avg("total_shots"), "on_target": avg("shots_on_target"), "big_chances": avg("big_chances"), "box_touches": avg("touches_in_penalty_area"), "possession": avg("ball_possession")}


def _rank(rows: list[tuple], team_id, high_is_best: bool) -> tuple[int, int] | None:
    """(place, teams) of a team among (team id, value) pairs; None unless every team has a value."""
    vals = dict(rows)
    if vals.get(team_id) is None or any(v is None for v in vals.values()) or len(vals) < 4:
        return None
    mine = vals[team_id]
    return 1 + sum(1 for v in vals.values() if (v > mine if high_is_best else v < mine)), len(vals)


async def performance(matchup_id: int, last: int = 10) -> dict:
    """Per side: averages over its last league games (all, at the venue that fits this match, against teams above / below it), its season xG with its
    place in the league, and the places of its attack and defence ratings. A part BSD cannot give is None."""
    async def part(work):
        try:
            return await work
        except (BsdError, LookupError) as exc:
            logger.info("performance data incomplete for match %s: %s", matchup_id, exc)
            return None
    form, tables, rates = await part(team_stats(matchup_id, last)), await part(league_tables(matchup_id)), await part(ratings(matchup_id))
    out = {}
    for side in ("home", "away"):
        d = {"estimated": False, "overall": None, "venue": None, "vs_stronger": None, "vs_weaker": None, "season": None, "rating": None}
        if form:
            t = form["teams"][side]
            d["estimated"] = t["xg_estimated"]
            d.update({k: _slim(t["splits"][side if k == "venue" else k]) for k in ("overall", "venue", "vs_stronger", "vs_weaker")})
        for t in (tables or {}).get("tables", []):
            tid = tables["team_ids"][side]
            r = next((x for x in t["rows"] if x["team_id"] == tid), None)
            if r and r["xgf"] is not None and r["xga"] is not None and r["played"]:
                per = lambda k: [(x["team_id"], x[k] / (x["xg_games"] or x["played"]) if x[k] is not None and (x["xg_games"] or x["played"]) else None) for x in t["rows"]]
                d["season"] = {"league_id": t["league_id"], "position": r["position"], "played": r["played"], "drawn": r.get("drawn"), "xg_games": r["xg_games"] or r["played"], "gf": r["gf"], "ga": r["ga"], "xgf": r["xgf"], "xga": r["xga"],
                               "created": _rank(per("xgf"), tid, True), "allowed": _rank(per("xga"), tid, False)}
                break
        for l in (rates or {}).get("leagues", []):
            tid = rates["team_ids"][side]
            a, b = (_rank([(x["team_id"], x[k]) for x in l["rows"]], tid, k == "attack") for k in ("attack", "defence"))
            if a and b:
                d["rating"] = {"attack": a, "defence": b}
                break
        out[side] = d
    return out


async def game_xg(event_id: int) -> dict | None:
    """The expected goals of one finished game: {home, away, estimated}, or None when BSD has none."""
    async def load():
        data = await _bsd.client.event_stats(event_id) or {}
        xg = []
        for side in ("home", "away"):
            s = (data.get("stats") or {}).get(side) or {}
            v = _fl(s.get("expected_goals"))
            xg.append(v if v is not None else _fl((s.get("xg") or {}).get("actual")) if isinstance(s.get("xg"), dict) else None)
        return {"home": xg[0], "away": xg[1], "estimated": bool(data.get("xg_estimated"))} if None not in xg else None
    return await _cached(("xg", event_id), 24 * HOUR, load)
