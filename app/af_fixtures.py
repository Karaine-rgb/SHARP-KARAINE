"""Reading API-Football fixtures: parsing, a short-lived per-day cache, and results."""
from __future__ import annotations

import time
from datetime import datetime, timezone

FINISHED = {"FT", "AET", "PEN"}
VOID = {"PST", "CANC", "ABD", "AWD", "WO"}
LIVE = {"1H", "HT", "2H", "ET", "BT", "P", "SUSP", "INT", "LIVE"}


def _dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_fixture(raw: dict) -> dict | None:
    """Flatten one API-Football fixture object (shape per their docs); None if it has no id/teams."""
    try:
        fx, lg, teams = raw["fixture"], raw.get("league") or {}, raw["teams"]
        fid = int(fx["id"])
        home, away = teams["home"]["name"], teams["away"]["name"]
    except (KeyError, TypeError, ValueError):
        return None
    score = raw.get("score") or {}
    goals = raw.get("goals") or {}
    ft = score.get("fulltime") or {}
    return {
        "id": fid, "kickoff": _dt(fx.get("date")), "home": home, "away": away,
        "league": lg.get("name"), "country": lg.get("country"),
        "status": (fx.get("status") or {}).get("short"),
        "ft_home": ft.get("home"), "ft_away": ft.get("away"),
        "goals_home": goals.get("home"), "goals_away": goals.get("away"),
    }


def parse_many(rows: list[dict]) -> list[dict]:
    return [f for f in (parse_fixture(r) for r in rows) if f]


def result_of(fx: dict) -> dict:
    """The regular-time result of a parsed fixture.

    state: finished | live | scheduled | void. A finished match uses score.fulltime, which is the
    90-minute score also for matches that went to extra time or penalties (the jackpot is settled
    on 90 minutes). If a finished match carries no fulltime score the result is left unknown
    rather than guessed from the final goals.
    """
    st = fx.get("status")
    if st in FINISHED:
        h, a = fx.get("ft_home"), fx.get("ft_away")
        if h is None or a is None:
            if st == "FT" and fx.get("goals_home") is not None and fx.get("goals_away") is not None:
                h, a = fx["goals_home"], fx["goals_away"]      # plain full time: goals are the 90-minute score
            else:
                return {"state": "finished", "home": None, "away": None}
        return {"state": "finished", "home": int(h), "away": int(a)}
    if st in VOID:
        return {"state": "void", "home": None, "away": None}
    if st in LIVE:
        return {"state": "live", "home": None, "away": None}
    return {"state": "scheduled", "home": None, "away": None}


class DayCache:
    """Fixture lists by UTC date, kept for a few hours so picking a candidate by hand costs no request."""

    def __init__(self, ttl_seconds: float = 3 * 3600, now_fn=time.monotonic):
        self.ttl = ttl_seconds
        self._now = now_fn
        self._days: dict[str, tuple[float, list[dict]]] = {}

    def get(self, date: str) -> list[dict] | None:
        hit = self._days.get(date)
        if hit and self._now() - hit[0] < self.ttl:
            return hit[1]
        return None

    def put(self, date: str, fixtures: list[dict]) -> None:
        self._days[date] = (self._now(), fixtures)

    def find(self, fixture_id: int) -> dict | None:
        for _, fixtures in self._days.values():
            for f in fixtures:
                if f["id"] == fixture_id:
                    return f
        return None

    def clear(self) -> None:
        self._days.clear()


day_cache = DayCache()
