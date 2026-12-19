"""Odds from other bookmakers (API-Football "Match Winner" = bet id 1): parsing, margins, and a
comparison with Pinnacle's fair price. Pure functions; nothing here talks to the API or the database.

How to read the comparison. API-Football refreshes its odds only every 3 hours, so a bookmaker's price can
differ from Pinnacle's simply because it is older. The reference used is therefore Pinnacle's snapshot
at (or just before) the time of the API-Football update, not Pinnacle's latest price.
value_pct = bookmaker odd x Pinnacle fair probability - 1, in percent: positive means the bookmaker pays
more than Pinnacle's own fair price for that outcome. These are descriptions, not signals: nothing here
has been shown to predict results.
"""
from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

from app.odds import fair_probs_from_decimal_odds

OFF_MARKET_PP = 3.0          # a bookmaker's fair probability this far from Pinnacle's, on any outcome, is flagged
OUTCOMES = ("Home", "Draw", "Away")


def _dt(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_match_winner(items: list[dict]) -> list[dict]:
    """One row per bookmaker that quotes all three outcomes of Match Winner (bet id 1) with odds above 1."""
    rows = []
    for item in items or []:
        fixture_id = (item.get("fixture") or {}).get("id")
        update = _dt(item.get("update"))
        for book in item.get("bookmakers") or []:
            for bet in book.get("bets") or []:
                if bet.get("id") != 1 and str(bet.get("name", "")).lower() != "match winner":
                    continue
                odds = {}
                for v in bet.get("values") or []:
                    try:
                        odds[str(v.get("value"))] = float(v.get("odd"))
                    except (TypeError, ValueError):
                        pass
                if not all(o in odds and odds[o] > 1.0 for o in OUTCOMES):
                    continue
                prices = [odds[o] for o in OUTCOMES]
                fair = fair_probs_from_decimal_odds(prices)
                rows.append({
                    "fixture_id": fixture_id, "update": update, "bookmaker_id": book.get("id"), "bookmaker": book.get("name"),
                    "odds": prices, "fair": fair, "margin_pct": (sum(1.0 / p for p in prices) - 1.0) * 100.0,
                })
                break
    return [r for r in rows if r["bookmaker_id"] is not None and r["bookmaker"]]


def compare(rows: list[dict], reference: dict | None) -> dict:
    """Add, to each row, its difference from the reference (Pinnacle: {"fair": [h,d,a], ...}) and flag the best prices.

    Per row: delta_pp (fair probability minus the reference's, in points), value_pct (see module doc),
    best (is this the highest price quoted for that outcome), off_market.
    """
    best_odd = [max((r["odds"][i] for r in rows), default=None) for i in range(3)]
    for r in rows:
        r["best"] = [r["odds"][i] == best_odd[i] for i in range(3)]
        if reference:
            ref = reference["fair"]
            r["delta_pp"] = [(r["fair"][i] - ref[i]) * 100.0 for i in range(3)]
            r["value_pct"] = [(r["odds"][i] * ref[i] - 1.0) * 100.0 for i in range(3)]
            r["off_market"] = max(abs(d) for d in r["delta_pp"]) >= OFF_MARKET_PP
        else:
            r["delta_pp"] = r["value_pct"] = [None, None, None]
            r["off_market"] = False
    summary = {"best_odds": best_odd, "best_books": [next((r["bookmaker"] for r in rows if r["best"][i]), None) for i in range(3)]}
    if rows:
        summary["consensus_fair"] = [statistics.median(r["fair"][i] for r in rows) for i in range(3)]
        summary["mean_margin_pct"] = statistics.mean(r["margin_pct"] for r in rows)
    return summary


# ------------------------------------------------------------------ refresh planning
def interval_for(hours_to_kickoff: float) -> timedelta:
    """How often a match is worth refreshing: the API only updates every 3 hours, and the market moves
    faster the closer the match is."""
    if hours_to_kickoff <= 3:
        return timedelta(hours=3)
    if hours_to_kickoff <= 24:
        return timedelta(hours=6)
    if hours_to_kickoff <= 72:
        return timedelta(hours=12)
    return timedelta(hours=24)


def plan_refresh(matches: list[dict], now: datetime, requests_available: int, max_n: int = 8) -> list[dict]:
    """Which linked matches to refresh now. matches: [{"matchup_id", "kickoff", "last_fetch"}].

    A match is due when the time since its last fetch reaches its interval. The most overdue go first
    (ties: nearest kickoff), limited by the requests available and max_n. Matches already kicked off are
    never fetched (the odds are pre-match).
    """
    due = []
    for m in matches:
        hours = (m["kickoff"] - now).total_seconds() / 3600.0
        if hours <= 0:
            continue
        interval = interval_for(hours)
        ratio = float("inf") if m["last_fetch"] is None else (now - m["last_fetch"]) / interval
        if ratio >= 1.0:
            due.append((ratio, hours, m))
    due.sort(key=lambda t: (-t[0] if t[0] != float("inf") else float("-inf"), t[1]))
    return [m for _, _, m in due[: max(0, min(max_n, requests_available))]]
