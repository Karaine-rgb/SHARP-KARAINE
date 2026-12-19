"""BSD's other free data, as pure functions: its goals-model forecast, Polymarket prices, head-to-head, team
form, schedule changes, and an honest tally of how each source's 1X2 probabilities did on settled matches.

Everything here is descriptive context shown next to Pinnacle's fair probabilities. Nothing in it has been
shown to predict results; the per-source scorecard exists to find out, over rounds, whether any of it adds
information beyond Pinnacle (see score_sources).
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from app.bsd_events import VOID, _dt

SIDES = ("home", "draw", "away")
KICKOFF_SHIFT = timedelta(minutes=5)      # a BSD kickoff moving by more than this is reported
KICKOFF_VS_PINNACLE = timedelta(minutes=30)
OFF_PP = 3.0                              # a source this far from Pinnacle on any outcome is flagged


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _norm(vals: list[float | None]) -> tuple[list[float], float] | None:
    """(probabilities scaled to sum to 1, the raw sum), or None if any is missing / not positive."""
    if any(v is None or v <= 0 for v in vals):
        return None
    s = sum(vals)
    return [v / s for v in vals], s


# --------------------------------------------------------------------------------------------- forecasts
def parse_prediction(resp: dict) -> dict | None:
    """BSD's own forecast (a Dixon-Coles goals model blended with the de-vigged market consensus; BSD
    percentages are converted to 0-1). None when the 1X2 is missing."""
    m = (resp or {}).get("markets") or {}
    r = m.get("match_result") or {}
    n = _norm([_num(r.get("prob_home")), _num(r.get("prob_draw")), _num(r.get("prob_away"))])
    if n is None:
        return None
    xg = m.get("expected_goals") or {}
    ou = m.get("over_under") or {}
    bt = m.get("btts") or {}
    mod = (resp or {}).get("model") or {}

    def pct(v):
        v = _num(v)
        return None if v is None else v / 100.0

    return {"probs": n[0], "xg_home": _num(xg.get("home")), "xg_away": _num(xg.get("away")), "over25": pct(ou.get("prob_over_25")),
            "btts": pct(bt.get("prob_yes")), "likely_score": (m.get("score") or {}).get("most_likely"),
            "confidence": _num(mod.get("confidence")), "version": mod.get("version"), "updated_at": _dt((resp or {}).get("updated_at"))}


def parse_polymarket(resp: dict) -> dict | None:
    """Polymarket's 1X2 as probabilities (rescaled to sum to 1; the raw sum is kept) with how much money sits
    behind it. None when there is no 1X2 market."""
    m = (resp or {}).get("markets") or {}
    x = m.get("1x2") or {}
    n = _norm([_num(x.get("home")), _num(x.get("draw")), _num(x.get("away"))])
    if n is None:
        return None
    ou = m.get("over_under") or {}
    bt = m.get("btts") or {}
    liq = (resp or {}).get("liquidity") or {}
    return {"probs": n[0], "raw_sum": n[1], "over25": _num(ou.get("over_25")), "btts": _num(bt.get("yes")),
            "liquidity": _num(liq.get("liquidity_clob")), "volume_24h": _num(liq.get("volume_24hr"))}


def compare_to_pinnacle(probs: list[float], pinnacle_fair: list[float] | None) -> dict:
    if not pinnacle_fair:
        return {"delta_pp": [None] * 3, "off_market": False}
    d = [(probs[i] - pinnacle_fair[i]) * 100.0 for i in range(3)]
    return {"delta_pp": d, "off_market": max(abs(x) for x in d) >= OFF_PP}


def agreement(rows: list[dict]) -> dict:
    """Do the sources name the same favourite? rows: [{"name", "probs"}]; the first is the reference (Pinnacle)."""
    picks = {r["name"]: SIDES[max(range(3), key=lambda i: r["probs"][i])] for r in rows if r.get("probs")}
    if len(picks) < 2:
        return {"picks": picks, "same_favourite": None}
    return {"picks": picks, "same_favourite": len(set(picks.values())) == 1}


# --------------------------------------------------------------------------------------------- context
def parse_h2h(resp: dict) -> dict | None:
    if not resp or not resp.get("total_matches"):
        return None
    recent = []
    for x in (resp.get("recent_matches") or [])[:5]:
        recent.append({"date": str(x.get("date") or "")[:10], "home": x.get("home"), "away": x.get("away"), "score": x.get("score")})
    return {"meetings": int(resp["total_matches"]), "home_wins": resp.get("home_wins"), "draws": resp.get("draws"), "away_wins": resp.get("away_wins"),
            "avg_goals": _num(resp.get("avg_total_goals")), "recent": recent}


def parse_form(resp: dict) -> dict | None:
    o = (resp or {}).get("overall") or {}
    if not o.get("matches"):
        return None
    return {"matches": o["matches"], "form": o.get("form"), "won": o.get("won"), "drawn": o.get("drawn"), "lost": o.get("lost"),
            "goals_for": o.get("goals_for"), "goals_against": o.get("goals_against"), "points_per_match": _num(o.get("points_per_match")),
            "from": str(resp.get("from_date") or "")[:10], "to": str(resp.get("to_date") or "")[:10]}


# --------------------------------------------------------------------------------------------- schedule
def schedule_alerts(stored_kickoff: datetime | None, pinnacle_start: datetime | None, ev: dict) -> list[dict]:
    """Things worth knowing about a linked match from its current BSD event: kickoff moved since the last
    check, the match postponed/cancelled/abandoned, or BSD's kickoff far from the one Pinnacle lists."""
    out = []
    ko = ev.get("kickoff")
    if ev.get("state") == "void":
        out.append({"kind": "status", "old": None, "new": ev["status"], "text": f"BSD lists this match as {ev['status']}"})
    if ko and stored_kickoff and abs(ko - stored_kickoff) > KICKOFF_SHIFT:
        out.append({"kind": "kickoff", "old": stored_kickoff.isoformat(), "new": ko.isoformat(), "text": "BSD moved the kickoff"})
    if ko and pinnacle_start and abs(ko - pinnacle_start) > KICKOFF_VS_PINNACLE and not any(a["kind"] == "kickoff" for a in out):
        out.append({"kind": "mismatch", "old": pinnacle_start.isoformat(), "new": ko.isoformat(), "text": "BSD's kickoff differs from Pinnacle's"})
    return out


# --------------------------------------------------------------------------------------------- scorecard
def _brier(p: list[float], res: str) -> float:
    return sum((p[i] - (1.0 if SIDES[i] == res else 0.0)) ** 2 for i in range(3))


def _logloss(p: list[float], res: str) -> float:
    return -math.log(max(p[SIDES.index(res)], 1e-9))


def score_sources(matches: list[dict]) -> dict:
    """matches: [{"result": side, "sources": {name: [ph, pd, pa] | None}}] (settled). Every source is scored only
    on the matches where ALL named sources have a probability, so the columns are directly comparable.
    Reports favourite hit rate, mean Brier score (lower is better; a uniform 1/3-1/3-1/3 forecast scores 0.667)
    and mean log-loss (uniform = 1.099). Descriptive: with a few dozen matches the differences between sources
    are well inside the noise, so the number of matches is always shown."""
    names = sorted({n for m in matches for n in m["sources"]})
    common = [m for m in matches if m["result"] and all(m["sources"].get(n) for n in names)] if names else []
    out = {"matches": len(common), "uniform_brier": 2.0 / 3.0, "uniform_logloss": math.log(3.0), "sources": []}
    for n in names:
        hits = 0
        br = ll = 0.0
        for m in common:
            p = m["sources"][n]
            hits += SIDES[max(range(3), key=lambda i: p[i])] == m["result"]
            br += _brier(p, m["result"])
            ll += _logloss(p, m["result"])
        k = len(common)
        out["sources"].append({"name": n, "favourite_right": hits, "favourite_rate": hits / k if k else None,
                               "brier": br / k if k else None, "logloss": ll / k if k else None})
    return out
