"""Matching a Pinnacle match to an API-Football fixture by team names and kickoff time.

The names rarely agree exactly ("Panathinaikos FC" / "Panathinaikos", "FC Koln" / "1. FC Köln"),
so names are normalised and compared fuzzily. A match is linked automatically only when it is
clearly the best candidate; anything doubtful is left for a manual choice on the dashboard.
The thresholds below were set on illustrative name pairs, not tuned on real data, which is
why a manual override exists.
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher

STOP = {
    "fc", "cf", "afc", "sc", "ac", "as", "ss", "us", "ssc", "fk", "sk", "bk", "if", "ik", "sv", "vfb", "vfl",
    "tsv", "tsg", "fsv", "rcd", "cd", "ud", "ca", "cs", "cp", "club", "de", "la", "el", "the", "of", "and",
    "calcio", "futbol", "football", "sporting", "deportivo", "sad", "ev", "bsc", "rb", "us",
}
ALIASES = {
    "man utd": "manchester united", "man united": "manchester united", "man city": "manchester city",
    "spurs": "tottenham", "psg": "paris saint germain", "wolves": "wolverhampton", "inter": "internazionale",
    "atletico": "atletico madrid", "sheffield utd": "sheffield united", "nottm forest": "nottingham forest",
}

# A reserve, youth or women's side is a different team from the first team of the same club.
RESERVE_MARKERS = {"b", "ii", "iii", "u17", "u18", "u19", "u20", "u21", "u23", "w", "women", "reserves", "youth", "jong", "amateur"}

MAX_KICKOFF_GAP_H = 3.0
AUTO_MIN_SCORE = 0.80      # average of the two team-name scores
AUTO_MIN_EACH = 0.65       # and each team on its own
AUTO_MIN_LEAD = 0.10       # best must beat the runner-up by this much


def normalize(name: str) -> tuple[str, ...]:
    text = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = ALIASES.get(text, text)
    tokens = [t for t in text.split() if t not in STOP and not t.isdigit()]
    return tuple(tokens)


def name_score(a: str, b: str) -> float:
    ta, tb = normalize(a), normalize(b)
    if not ta or not tb:
        return 0.0
    if RESERVE_MARKERS.intersection(ta) != RESERVE_MARKERS.intersection(tb):
        return min(0.5, SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio())
    ratio = SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    best = []
    for tok in short:
        best.append(max(SequenceMatcher(None, tok, other).ratio() for other in long_))
    token_score = sum(best) / len(best)
    size_factor = 0.85 + 0.15 * len(short) / len(long_)       # a one-word name inside a longer one scores a bit lower
    return max(ratio, token_score * size_factor if token_score >= 0.85 else 0.0)


def rank_candidates(home: str, away: str, kickoff: datetime, country_hint: str | None, fixtures: list[dict],
                    max_gap_h: float = MAX_KICKOFF_GAP_H) -> list[dict]:
    """Candidates sorted best first. Each: fixture, score, home_score, away_score, gap_h, swapped."""
    out = []
    for f in fixtures:
        if f.get("kickoff") is None:
            continue
        gap_h = abs((f["kickoff"] - kickoff).total_seconds()) / 3600.0
        if gap_h > max_gap_h:
            continue
        sh, sa = name_score(home, f["home"]), name_score(away, f["away"])
        straight = (sh + sa) / 2
        swapped = (name_score(home, f["away"]) + name_score(away, f["home"])) / 2
        is_swapped = swapped > straight + 0.2
        score = swapped if is_swapped else straight
        if country_hint and f.get("country") and unicodedata.normalize("NFKD", f["country"]).lower() in country_hint.lower():
            score += 0.02
        score -= 0.05 * min(gap_h, MAX_KICKOFF_GAP_H) / MAX_KICKOFF_GAP_H  # small preference for the nearer kickoff
        out.append({"fixture": f, "score": round(min(score, 1.0), 4), "home_score": round(sh, 3), "away_score": round(sa, 3),
                    "gap_h": round(gap_h, 2), "swapped": is_swapped})
    out.sort(key=lambda c: -c["score"])
    return out


def decide(candidates: list[dict]) -> tuple[str, dict | None]:
    """('auto', candidate) when clear; ('manual', best or None) when someone should look."""
    if not candidates:
        return "manual", None
    best = candidates[0]
    runner = candidates[1]["score"] if len(candidates) > 1 else 0.0
    ok = (
        not best["swapped"]
        and best["score"] >= AUTO_MIN_SCORE
        and best["home_score"] >= AUTO_MIN_EACH
        and best["away_score"] >= AUTO_MIN_EACH
        and best["score"] - runner >= AUTO_MIN_LEAD
    )
    return ("auto" if ok else "manual"), best
