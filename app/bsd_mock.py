"""Offline stand-in for BSD (BSD_MOCK=1): lets the dashboard be tried without spending a request.
Shapes follow BSD's OpenAPI description. Point BSD_MOCK_EVENTS_FILE at a JSON list of BSD event objects
to serve your own events instead of the generic ones."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

import httpx


def _event(eid: int, date: str, hour: int, home: str, away: str, hg=None, ag=None) -> dict:
    ko = datetime.fromisoformat(f"{date}T{hour:02d}:00:00+00:00")
    done = ko < datetime.now(timezone.utc) and hg is not None
    return {"id": eid, "league_id": 1, "season_id": 1, "home_team_id": eid * 10 + 1, "home_team": home, "away_team_id": eid * 10 + 2,
            "away_team": away, "event_date": ko.isoformat(), "status": "finished" if done else "notstarted",
            "home_score": hg if done else None, "away_score": ag if done else None, "extra_time_score": None, "penalty_shootout": None}


_SEEN: dict[int, dict] = {}


def _day(date: str) -> list[dict]:
    path = os.environ.get("BSD_MOCK_EVENTS_FILE")
    if path:
        with open(path, encoding="utf-8") as fh:
            return [e for e in json.load(fh) if e["event_date"].startswith(date)]
    base = 700000 + int(date.replace("-", "")) % 1000 * 10
    return [_event(base + i, date, h, home, away, 2, 1) for i, (h, home, away) in enumerate(
        [(12, "Mock Home FC", "Mock Away"), (15, "Sample United", "Demo City"), (17, "Example Town", "Test Rovers")])]


def _mock_teams() -> list[tuple[int, str]]:
    """The teams of the events served so far: they make up the mock league."""
    out: dict[int, str] = {}
    for e in _SEEN.values():
        out[e["home_team_id"]] = e["home_team"]
        out[e["away_team_id"]] = e["away_team"]
    return list(out.items())


def _standings() -> dict:
    rows = [{"position": i + 1, "team_id": t, "team_name": n, "played": 10, "won": 7 - i % 7, "drawn": 2, "lost": 1 + i % 7, "gf": 20 - i, "ga": 9 + i, "gd": 11 - 2 * i,
             "pts": 3 * (7 - i % 7) + 2, "xgf": round(18.5 - i * 0.8, 1), "xga": round(10.2 + i * 0.7, 1), "xgd": round(8.3 - i * 1.5, 1), "xg_games": 10, "form": "WWDLW",
             "zone": {"label": "Promotion", "type": "promotion"} if i < 2 else None} for i, (t, n) in enumerate(_mock_teams())]
    return {"league_id": 1, "season": {"id": 1, "name": "Mock League 26/27"}, "grouped": False, "standings": rows, "zones": []}


def _rating(team_id: int, rank: int) -> dict:
    return {"team": {"id": team_id, "name": dict(_mock_teams()).get(team_id, "Mock team")}, "league": {"id": 1, "name": "Mock League"}, "as_of": "2026-12-31",
            "attack": round(1.3 - rank * 0.05, 4), "defence": round(0.75 + rank * 0.04, 4), "goals_for": round(1.9 - rank * 0.06, 3), "goals_against": round(1.0 + rank * 0.05, 3),
            "rating": round(0.9 - rank * 0.11, 3), "rank_in_league": rank, "league_teams": max(rank, len(_mock_teams())), "global_rating": 1700.0 - rank * 20, "global_rank": 100 + rank,
            "effective_matches": 41.3}


def _form(team_id: int, last: int) -> dict:
    def block(n: int, k: float) -> dict:
        stat = {key: {"average": round(v * k, 2), "total": round(v * k * n, 2), "matches": n} for key, v in
                {"xg": 1.5, "expected_goals": 1.5, "total_shots": 12.4, "shots_on_target": 4.6, "ball_possession": 51.0, "pass_accuracy_pct": 80.0, "corner_kicks": 5.2,
                 "crosses": 24.0, "fouls": 11.0, "yellow_cards": 1.8, "goalkeeper_saves": 3.1, "tackles": 15.0}.items()} if n else {}
        return {"matches": n, "won": n // 2, "drawn": n // 4, "lost": n - n // 2 - n // 4, "goals_for": round(1.6 * k * n), "goals_against": n, "form": ("WDWL" * 10)[:n],
                "points_per_match": 1.7 if n else None, "stats": stat}
    return {"team_id": team_id, "team_name": dict(_mock_teams()).get(team_id, "Mock team"), "requested": last, "from_date": "2026-09-20T15:00:00+00:00",
            "to_date": "2026-12-20T15:00:00+00:00", "overall": block(last, 1), "home": block(last - last // 2, 1.15), "away": block(last // 2, 0.85),
            "vs_stronger": block(last // 3, 0.7), "vs_weaker": block(last - last // 3, 1.1)}


def _players(team_id: int) -> dict:
    return {"team_id": team_id, "season_id": 1, "count": 14, "players": [
        {"player": {"id": team_id * 100 + i, "name": f"Mock Player {i}"}, "matches": 18 - i, "minutes": 1500 - 90 * i, "avg_rating": round(7.3 - i * 0.04, 2), "goals": max(0, 9 - i),
         "goal_assist": i % 4, "total_shots": max(0, 40 - 3 * i), "expected_goals": round(max(0.0, 7.5 - i * 0.7), 2), "expected_assists": round(i % 4 * 0.8, 2), "key_pass": i,
         "total_tackle": 2 * i, "saves": 50 if i == 1 else 0, "yellow_card": i % 3, "red_card": 0} for i in range(1, 15)]}


def _fixtures(team_id: int, params: dict) -> dict:
    """Six finished games before the end of the window; they can be opened one by one."""
    end = datetime.fromisoformat(params.get("date_to", datetime.now(timezone.utc).date().isoformat())[:10] + "T15:00:00+00:00")
    name, rows = dict(_mock_teams()).get(team_id, "Mock team"), []
    for i in range(6):
        home = i % 2 == 0
        e = _event(team_id * 100 + i, (end - timedelta(days=7 * (i + 1))).date().isoformat(), 15, name if home else f"Opponent {i}", f"Opponent {i}" if home else name, 2, i % 3)
        e.update({"home_team_id" if home else "away_team_id": team_id, "league_id": 1, "status": "finished", "home_score": 2, "away_score": i % 3})
        rows.append(e)
    return {"count": len(rows), "next": None, "previous": None, "results": rows}


def _match_stats(event_id: int) -> dict:
    side = lambda k: {"ball_possession": round(50 * k), "total_shots": 5, "shots_on_target": 2, "xg": {"actual": round(1.2 * k, 2)}, "expected_goals": round(1.2 * k, 2),
                      "crosses": {"value": 4, "total": 19, "pct": 21}, "corner_kicks": 5, "fouls": 11, "distance_covered": "108.2 km"}
    shots = [{"min": 7 + 8 * i, "home": i % 2 == 0, "type": ("goal", "save", "miss", "block", "post")[i % 5], "sit": "regular", "body": "right-foot", "xg": round(0.03 + 0.06 * i, 3),
              "xgot": None, "pos": {"x": 6 + 2.2 * i, "y": 30 + 4.5 * i, "z": 0}, "player_id": i + 1 if i % 2 == 0 else 101 + i, "xg_estimated": False} for i in range(10)]
    return {"event_id": event_id, "stats": {"home": side(1.1), "away": side(0.9), "first_half": {"home": side(1), "away": side(1)}, "second_half": {"home": side(1.1), "away": side(0.9)}},
            "xg_estimated": False, "shotmap": shots, "momentum": [], "average_positions": {}, "xg_per_minute": []}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    params = dict(request.url.params)
    headers = {"RateLimit-Policy": '"football";q=7500;w=86400', "RateLimit": '"football";r=7400;t=40000'}

    def ok(body):
        return httpx.Response(200, headers=headers, json=body)

    if path.rstrip("/").endswith("/events") and "date_from" in params:
        rows = _day(params["date_from"][:10])
        for e in rows:
            _SEEN[e["id"]] = e
        return ok({"count": len(rows), "next": None, "previous": None, "results": rows})
    m = re.search(r"/events/(\d+)(?:/(odds|lineups|prediction|polymarket|h2h|stats))?/?$", path)
    if m:
        eid, sub = int(m.group(1)), m.group(2)
        if sub == "odds":
            base = 1.8 + (eid % 7) / 10
            now = datetime.now(timezone.utc).isoformat()
            return ok({"event_id": eid, "odds": {"home_win": round(base, 2), "draw": 3.4, "away_win": 4.2, "over_25_goals": 1.9, "under_25_goals": 1.9,
                                                  "over_15_goals": None, "over_35_goals": None, "under_15_goals": None, "under_35_goals": None,
                                                  "btts_yes": None, "btts_no": None},
                       "last_update_at": now, "last_change_at": now, "next_update_at": None, "update_interval_seconds": 3600, "update_reason": "mock"})
        if sub == "prediction":
            h = 44.0 + (eid % 7)
            return ok({"id": eid, "updated_at": datetime.now(timezone.utc).isoformat(), "event": {"id": eid},
                       "markets": {"match_result": {"prob_home": h, "prob_draw": 26.0, "prob_away": round(74.0 - h, 1), "predicted": "H"},
                                   "expected_goals": {"home": 1.7, "away": 1.1}, "over_under": {"prob_over_25": 55.0}, "btts": {"prob_yes": 52.0},
                                   "score": {"most_likely": "1-1"}}, "model": {"confidence": 0.5, "version": "mock"}})
        if sub == "polymarket":
            if eid % 3 == 0:
                return httpx.Response(404, json={"error": True, "status": 404, "detail": "No Polymarket markets available for this event."})
            return ok({"event_id": eid, "markets": {"1x2": {"home": 0.48, "draw": 0.27, "away": 0.26}, "over_under": {"over_25": 0.5}, "btts": {"yes": 0.5}},
                       "liquidity": {"liquidity_clob": 1200.0, "volume_24hr": 40.0}})
        if sub == "stats":
            return ok(_match_stats(eid))
        if sub == "h2h":
            return ok({"total_matches": 6, "home_wins": 3, "draws": 2, "away_wins": 1, "avg_total_goals": 2.7,
                       "recent_matches": [{"home": "Mock Home FC", "away": "Mock Away", "date": "2026-03-01T15:00:00+00:00", "score": "2-1"}]})
        if sub == "lineups":
            return ok({"event_id": eid, "lineup_status": "predicted", "beta": True, "updated_at": datetime.now(timezone.utc).isoformat(),
                       "lineups": {"home": {"team_id": eid * 10 + 1, "team_name": "Home", "formation": "4-3-3", "confidence": 0.7,
                                            "players": [{"id": i, "name": f"Home Player {i}", "position": "M", "jersey_number": i} for i in range(1, 12)], "substitutes": []},
                                   "away": {"team_id": eid * 10 + 2, "team_name": "Away", "formation": "4-4-2", "confidence": 0.6,
                                            "players": [{"id": 100 + i, "name": f"Away Player {i}", "position": "M", "jersey_number": i} for i in range(1, 12)], "substitutes": []}},
                       "unavailable_players": {"home": [{"id": eid * 100 + 9, "name": "Mock Winger", "status": "injured", "reason": "Muscle Injury"}], "away": []}})
        ev = _SEEN.get(eid)
        if ev is None:
            return httpx.Response(404, json={"error": True, "status": 404, "detail": "Not found."})
        return ok(ev)
    if re.search(r"/leagues/\d+/standings/?$", path):
        return ok(_standings())
    if re.search(r"/teams/\d+/fixtures/?$", path):
        return ok(_fixtures(int(re.search(r"/teams/(\d+)/", path).group(1)), params))
    m = re.search(r"/teams/(\d+)/player-stats/?$", path)
    if m:
        return ok(_players(int(m.group(1))))
    if re.search(r"/ratings/?$", path):
        teams = [int(params["team_id"])] if "team_id" in params else [t for t, _ in _mock_teams()]
        return ok({"count": len(teams), "next": None, "previous": None, "results": [_rating(t, i + 1) for i, t in enumerate(teams)]})
    m = re.search(r"/referees/(\d+)/?$", path)
    if m:
        return ok({"id": int(m.group(1)), "name": "Mock Referee", "matches": 100, "avg_yellow_per_match": 4.0, "avg_red_per_match": 0.2, "avg_goals_per_match": 2.6, "avg_fouls_per_match": 22.0})
    m = re.search(r"/leagues/(\d+)/?$", path)
    if m:
        return ok({"id": int(m.group(1)), "name": "Mock League"})
    m = re.search(r"/teams/(\d+)/form/?$", path)
    if m:
        if int(params.get("last", 10)) != 5 or "league_id" in params or "date_to" in params:
            return ok(_form(int(m.group(1)), int(params.get("last", 10))))
        return ok({"team_id": int(m.group(1)), "from_date": "2026-11-20T15:00:00+00:00", "to_date": "2026-12-12T15:00:00+00:00",
                   "overall": {"matches": 5, "won": 3, "drawn": 1, "lost": 1, "goals_for": 8, "goals_against": 4, "form": "WWDLW", "points_per_match": 2.0}})
    m = re.search(r"/teams/(\d+)/squad/?$", path)
    if m:
        tid = int(m.group(1))
        return ok({"team_id": tid, "count": 2, "players": [
            {"id": tid * 100 + 1, "name": "Mock Striker", "short_name": "M. Striker", "position": "F", "availability": "injured", "injury_type": "Knee Injury", "injury_expected_return": "2027-01-10"},
            {"id": tid * 100 + 2, "name": "Mock Keeper", "short_name": "M. Keeper", "position": "G", "availability": "available", "injury_type": "", "injury_expected_return": None}]})
    return httpx.Response(404, json={"error": True, "status": 404, "detail": "Not found."})
