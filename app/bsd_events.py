"""Reading BSD events: parsing, a short-lived per-day cache, and the regular-time result."""
from __future__ import annotations

import time
from datetime import datetime, timezone

# BSD documents these as "common values"; the REST docs also use a second naming (upcoming/live/finished...),
# so both are accepted. Anything unrecognised is treated as "not finished".
SCHEDULED = {"notstarted", "upcoming", "scheduled", "tbd"}
LIVE = {"inprogress", "1st_half", "halftime", "2nd_half", "live", "extra_time", "penalty_shootout", "break"}
FINISHED = {"finished", "ft"}
EXTRA = {"aet", "penalties", "pen", "after_extra_time", "after_penalties"}
VOID = {"postponed", "cancelled", "canceled", "abandoned", "suspended", "unresolved"}


def _dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_event(raw: dict) -> dict | None:
    """Flatten one BSD event object; None if it lacks an id or team names."""
    try:
        eid = int(raw["id"])
        home, away = raw["home_team"], raw["away_team"]
    except (KeyError, TypeError, ValueError):
        return None
    if not home or not away:
        return None
    status = str(raw.get("status") or "").lower()
    if status in FINISHED:
        state = "finished"
    elif status in EXTRA:
        state = "extra_time"
    elif status in VOID:
        state = "void"
    elif status in LIVE:
        state = "live"
    elif status in SCHEDULED:
        state = "scheduled"
    else:
        state = "unknown"
    return {
        "id": eid, "kickoff": _dt(raw.get("event_date")), "home": home, "away": away,
        "home_team_id": raw.get("home_team_id"), "away_team_id": raw.get("away_team_id"), "league_id": raw.get("league_id"),
        "country": None, "league": None, "status": status, "state": state,
        "ft_home": raw.get("home_score"), "ft_away": raw.get("away_score"),
        "extra_time_score": raw.get("extra_time_score"), "penalty_shootout": raw.get("penalty_shootout"),
    }


def parse_many(rows: list[dict]) -> list[dict]:
    return [e for e in (parse_event(r) for r in rows) if e]


def result_of(ev: dict) -> dict:
    """The regular-time result of a parsed event.

    A plain finished match: BSD's score at full time. After extra time or penalties the tool does NOT guess:
    BSD documents `home_score` as "goals at full time" next to a separate extra-time score and does not say
    whether it includes extra-time goals, and the jackpot is settled on 90 minutes, so such a match is
    reported (state "extra_time") for the score to be typed in by hand.
    """
    state = ev["state"]
    if state == "finished":
        h, a = ev.get("ft_home"), ev.get("ft_away")
        if h is None or a is None:
            return {"state": "finished", "home": None, "away": None}
        return {"state": "finished", "home": int(h), "away": int(a)}
    if state in ("extra_time", "void", "live", "scheduled"):
        return {"state": state, "home": None, "away": None}
    return {"state": "unknown", "home": None, "away": None}


class DayCache:
    """Event lists by UTC date, kept for a few hours so picking a candidate by hand costs no request."""

    def __init__(self, ttl_seconds: float = 3 * 3600, now_fn=time.monotonic):
        self.ttl = ttl_seconds
        self._now = now_fn
        self._days: dict[str, tuple[float, list[dict]]] = {}

    def get(self, date: str) -> list[dict] | None:
        hit = self._days.get(date)
        if hit and self._now() - hit[0] < self.ttl:
            return hit[1]
        return None

    def put(self, date: str, events: list[dict]) -> None:
        self._days[date] = (self._now(), events)

    def find(self, event_id: int) -> dict | None:
        for _, events in self._days.values():
            for e in events:
                if e["id"] == event_id:
                    return e
        return None

    def clear(self) -> None:
        self._days.clear()


day_cache = DayCache()
