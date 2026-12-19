"""Offline stand-in for BSD (BSD_MOCK=1): lets the dashboard be tried without spending a request.
Shapes follow BSD's OpenAPI description. Point BSD_MOCK_EVENTS_FILE at a JSON list of BSD event objects
to serve your own events instead of the generic ones."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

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
    m = re.search(r"/events/(\d+)(?:/(odds|lineups|prediction|polymarket|h2h))?/?$", path)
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
        return ok({"league_id": 1, "standings": [], "zones": []})
    if re.search(r"/teams/\d+/fixtures/?$", path):
        return ok({"count": 0, "next": None, "results": []})
    m = re.search(r"/referees/(\d+)/?$", path)
    if m:
        return ok({"id": int(m.group(1)), "name": "Mock Referee", "matches": 100, "avg_yellow_per_match": 4.0, "avg_red_per_match": 0.2, "avg_goals_per_match": 2.6, "avg_fouls_per_match": 22.0})
    m = re.search(r"/leagues/(\d+)/?$", path)
    if m:
        return ok({"id": int(m.group(1)), "name": "Mock League"})
    m = re.search(r"/teams/(\d+)/form/?$", path)
    if m:
        return ok({"team_id": int(m.group(1)), "from_date": "2026-11-20T15:00:00+00:00", "to_date": "2026-12-12T15:00:00+00:00",
                   "overall": {"matches": 5, "won": 3, "drawn": 1, "lost": 1, "goals_for": 8, "goals_against": 4, "form": "WWDLW", "points_per_match": 2.0}})
    m = re.search(r"/teams/(\d+)/squad/?$", path)
    if m:
        tid = int(m.group(1))
        return ok({"team_id": tid, "count": 2, "players": [
            {"id": tid * 100 + 1, "name": "Mock Striker", "short_name": "M. Striker", "position": "F", "availability": "injured", "injury_type": "Knee Injury", "injury_expected_return": "2027-01-10"},
            {"id": tid * 100 + 2, "name": "Mock Keeper", "short_name": "M. Keeper", "position": "G", "availability": "available", "injury_type": "", "injury_expected_return": None}]})
    return httpx.Response(404, json={"error": True, "status": 404, "detail": "Not found."})
