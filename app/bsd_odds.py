"""BSD consensus odds (free) compared with Pinnacle's fair price. Pure functions.

BSD's free tier gives ONE consensus price per market across the bookmakers it collects (per-bookmaker
prices are a paid add-on and are not used). Its odds are refreshed on its own schedule - tens of minutes
near kickoff, hours earlier - and each response says when the prices last actually changed and when they
are next due, so the comparison is made against Pinnacle as it stood at the time of that last change, not
Pinnacle's latest price (which would mostly measure staleness).

value_pct = consensus odd x Pinnacle fair probability - 1, in percent: positive means the consensus pays
more than Pinnacle's own fair price for that outcome. Descriptive only: nothing here has been shown to
predict results.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.odds import fair_probs_from_decimal_odds

OFF_MARKET_PP = 3.0     # consensus fair probability this far from Pinnacle's on any outcome is flagged


def _dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_consensus(resp: dict) -> dict | None:
    """The 1X2 consensus (and over/under 2.5 when priced) of one event; None if the 1X2 is not priced."""
    odds = (resp or {}).get("odds") or {}
    try:
        prices = [float(odds["home_win"]), float(odds["draw"]), float(odds["away_win"])]
    except (KeyError, TypeError, ValueError):
        return None
    if any(p <= 1.0 for p in prices):
        return None

    def opt(key):
        v = odds.get(key)
        return float(v) if isinstance(v, (int, float)) and v > 1.0 else None

    return {"odds": prices, "fair": fair_probs_from_decimal_odds(prices), "margin_pct": (sum(1.0 / p for p in prices) - 1.0) * 100.0,
            "over25": opt("over_25_goals"), "under25": opt("under_25_goals"),
            "last_change_at": _dt(resp.get("last_change_at")), "last_update_at": _dt(resp.get("last_update_at")),
            "next_update_at": _dt(resp.get("next_update_at")), "interval_seconds": resp.get("update_interval_seconds")}


def compare(consensus_fair: list[float], consensus_odds: list[float], pinnacle: dict | None) -> dict:
    """Differences of the consensus from Pinnacle's fair probabilities ({"fair": [h, d, a]})."""
    if not pinnacle:
        return {"delta_pp": [None] * 3, "value_pct": [None] * 3, "off_market": False}
    ref = pinnacle["fair"]
    delta = [(consensus_fair[i] - ref[i]) * 100.0 for i in range(3)]
    return {"delta_pp": delta, "value_pct": [(consensus_odds[i] * ref[i] - 1.0) * 100.0 for i in range(3)],
            "off_market": max(abs(d) for d in delta) >= OFF_MARKET_PP}


def refresh_interval(hours_to_kickoff: float) -> timedelta:
    """How often a match's consensus is worth re-reading when BSD gave no next-update time."""
    if hours_to_kickoff <= 3:
        return timedelta(minutes=30)
    if hours_to_kickoff <= 24:
        return timedelta(hours=2)
    if hours_to_kickoff <= 72:
        return timedelta(hours=6)
    return timedelta(hours=12)


def plan_refresh(matches: list[dict], now: datetime, requests_available: int, max_n: int = 20) -> list[dict]:
    """Which linked matches to refresh now. matches: [{"matchup_id", "kickoff", "last_fetch", "next_update_at"}].

    Due when BSD's own next-update time has passed, or - without one - when the time since the last fetch
    reaches the interval for that distance to kickoff. Never started matches' odds only: kicked-off matches
    are skipped. Most overdue first, then nearest kickoff, limited by the requests available and max_n.
    """
    due = []
    for m in matches:
        hours = (m["kickoff"] - now).total_seconds() / 3600.0
        if hours <= 0:
            continue
        if m["last_fetch"] is None:
            ratio = float("inf")
        elif m.get("next_update_at") is not None:
            if now < m["next_update_at"]:
                continue
            ratio = 1.0 + (now - m["next_update_at"]).total_seconds() / 3600.0
        else:
            ratio = (now - m["last_fetch"]) / refresh_interval(hours)
            if ratio < 1.0:
                continue
        due.append((ratio, hours, m))
    due.sort(key=lambda t: (-t[0] if t[0] != float("inf") else float("-inf"), t[1]))
    return [m for _, _, m in due[: max(0, min(max_n, requests_available))]]
