"""A team's recent form, read properly, and how key its absentees have been - all from BSD's free data, as pure functions.

  - form: the last five games in all competitions and the last five at the relevant venue (home games for the home side,
    away games for the visitors), each with the opponent's strength, the goals (minute, penalty / own goal), red cards,
    penalties scored or missed and VAR decisions, so "how it was won or lost" and "did the referee shape it" are visible;
  - opposition strength: BSD's current team rating compared with the team's own. Ratings are today's (history is a paid
    add-on), so this is a proxy for how strong the opponent was at the time, not an exact record;
  - key absentees: for each player who is out or doubtful, his share of the team's minutes this season, goals + assists,
    average rating and where that ranks in the squad.

Descriptive only. A referee's influence can only be shown through what BSD records (cards, penalties, VAR reviews); whether
a decision was right is not in the data.
"""
from __future__ import annotations

from datetime import datetime

TIER_GAP = 60.0          # rating points: an opponent this much above / below the team is "stronger" / "weaker"
FINISHED = ("finished", "ft")


# --------------------------------------------------------------------------------------------- incidents
def compact_incidents(raw: dict) -> dict:
    """The parts of BSD's incident list worth keeping (small enough to cache for every finished match). Goals carry the side that
    BENEFITED (read from the score change, so an own goal counts for the other team); VAR decisions and cards carry the side of
    the player involved."""
    goals, cards, var, missed = [], [], [], []
    hs = as_ = 0
    # BSD lists incidents newest first, so put them in playing order before following the score
    ordered = sorted((raw or {}).get("incidents") or [], key=lambda i: (i.get("minute") or 0, i.get("added_time") or 0, (i.get("home_score") or 0) + (i.get("away_score") or 0)))
    for i in ordered:
        t = i.get("type")
        minute, added = i.get("minute") or 0, i.get("added_time") or 0
        if t == "goal":
            nh, na = i.get("home_score"), i.get("away_score")
            if nh is not None and na is not None and (nh, na) != (hs, as_):
                benefit_home = nh > hs                       # the side whose score went up (so an own goal counts for the other team)
                hs, as_ = nh, na
            else:
                benefit_home = bool(i.get("is_home")) != (i.get("goal_type") == "ownGoal")
            goals.append({"m": minute, "a": added, "home": benefit_home, "p": i.get("player") or "?", "k": {"penalty": "pen", "ownGoal": "og"}.get(i.get("goal_type"), "")})
        elif t == "card":
            cards.append({"m": minute, "a": added, "home": bool(i.get("is_home")), "c": i.get("card_type") or "yellow", "p": i.get("player") or "?", "r": i.get("reason") or ""})
        elif t == "varDecision":
            var.append({"m": minute, "a": added, "home": bool(i.get("is_home")), "d": i.get("decision") or "", "ok": i.get("confirmed"), "p": i.get("player") or ""})
        elif t == "penalty_missed":
            missed.append({"m": minute, "a": added, "home": bool(i.get("is_home")), "p": i.get("player") or "?", "why": i.get("reason") or ""})
    return {"goals": goals, "cards": cards, "var": var, "missed": missed, "score": [hs, as_]}


def team_view(comp: dict, team_is_home: bool) -> dict:
    """One team's side of a compacted match."""
    mine = lambda x: x["home"] == team_is_home
    gf = [g for g in comp["goals"] if mine(g)]
    ga = [g for g in comp["goals"] if not mine(g)]
    reds = lambda side: [c for c in comp["cards"] if c["c"] in ("red", "yellowRed") and mine(c) == side]
    first = None
    if comp["goals"]:
        first = "for" if mine(comp["goals"][0]) else "against"
    return {"for": gf, "against": ga, "first_goal": first, "reds_own": reds(True), "reds_opp": reds(False),
            "yellows_own": sum(1 for c in comp["cards"] if c["c"] == "yellow" and mine(c)), "yellows_opp": sum(1 for c in comp["cards"] if c["c"] == "yellow" and not mine(c)),
            "pens_for": [g for g in gf if g["k"] == "pen"], "pens_against": [g for g in ga if g["k"] == "pen"],
            "missed_own": [m for m in comp["missed"] if mine(m)], "missed_opp": [m for m in comp["missed"] if not mine(m)],
            "var": [{"m": v["m"], "a": v.get("a", 0), "d": v["d"], "ours": mine(v), "ok": v["ok"]} for v in comp["var"]]}


# --------------------------------------------------------------------------------------------- opposition strength
def tier(own_rating: float | None, opp_rating: float | None) -> str | None:
    if own_rating is None or opp_rating is None:
        return None
    d = opp_rating - own_rating
    return "stronger" if d >= TIER_GAP else "weaker" if d <= -TIER_GAP else "similar"


def _min(x: dict) -> str:
    return f"{x['m']}+{x['a']}'" if x.get("a") else f"{x['m']}'"


def _ordinal(n: int) -> str:
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


# --------------------------------------------------------------------------------------------- form
def _dt(v) -> datetime | None:
    if not v:
        return None
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d


def finished_before(fixtures: list[dict], team_id, kickoff: datetime) -> list[dict]:
    """The team's finished games before this match, oldest first."""
    out = []
    for f in fixtures:
        d = _dt(f.get("event_date"))
        if d is None or d >= kickoff or str(f.get("status") or "").lower() not in FINISHED:
            continue
        if team_id not in (f.get("home_team_id"), f.get("away_team_id")) or f.get("home_score") is None or f.get("away_score") is None:
            continue
        out.append(f)
    return sorted(out, key=lambda f: f["event_date"])


def form_entry(f: dict, team_id, comp: dict | None, ratings: dict, own_rating: float | None, main_league, names: dict) -> dict:
    home = f.get("home_team_id") == team_id
    opp_id = f.get("away_team_id") if home else f.get("home_team_id")
    hs, as_ = f["home_score"], f["away_score"]
    mine, theirs = (hs, as_) if home else (as_, hs)
    r = ratings.get(opp_id) or {}
    lid = f.get("league_id")
    entry = {"event_id": f.get("id"), "date": str(f["event_date"])[:10], "opponent": (f.get("away_team") if home else f.get("home_team")), "home": home,
             "result": "W" if mine > theirs else "D" if mine == theirs else "L", "score": f"{mine}-{theirs}",
             "competition": "league" if lid == main_league else (names.get(lid) or "another competition"), "round": f.get("round_name") or None,
             "opp_rank": r.get("rank_in_league") if lid == main_league else None, "opp_of": r.get("league_teams") if lid == main_league else None,
             "opp_rating": r.get("global_rating"), "tier": tier(own_rating, r.get("global_rating"))}
    entry["detail"] = team_view(comp, home) if comp else None
    return entry


def describe(e: dict) -> str:
    """One line: result, opponent and its strength, and how the game went."""
    bits = [f"{e['date']} {e['opponent']} ({'H' if e['home'] else 'A'}) {e['result']} {e['score']}"]
    comp = "" if e["competition"] == "league" else f"{e['competition']}{', ' + e['round'] if e.get('round') else ''}"
    strength = ""
    if e.get("opp_rank"):
        strength = f"opponent {_ordinal(e['opp_rank'])} of {e['opp_of']}" + (f", {e['tier']}" if e.get("tier") else "")
    elif e.get("tier"):
        strength = f"opponent {e['tier']}"
    tag = "; ".join(x for x in (comp, strength) if x)
    if tag:
        bits.append(f"[{tag}]")
    d = e.get("detail")
    if d is None:
        return " ".join(bits)

    def goals(gs):
        return ", ".join(f"{_min(g)}{'(pen)' if g['k'] == 'pen' else '(og)' if g['k'] == 'og' else ''}" for g in gs) or "none"
    parts = [f"scored {goals(d['for'])}", f"conceded {goals(d['against'])}"]
    if d["first_goal"]:
        parts.append(f"scored first" if d["first_goal"] == "for" else "conceded first")
    if d["reds_own"]:
        parts.append("own red card " + ", ".join(_min(c) for c in d["reds_own"]))
    if d["reds_opp"]:
        parts.append("opponent red card " + ", ".join(_min(c) for c in d["reds_opp"]))
    if d["pens_for"] or d["pens_against"] or d["missed_own"] or d["missed_opp"]:
        pen = []
        if d["pens_for"]:
            pen.append(f"{len(d['pens_for'])} penalty scored for")
        if d["pens_against"]:
            pen.append(f"{len(d['pens_against'])} penalty scored against")
        if d["missed_own"]:
            pen.append(f"{len(d['missed_own'])} own penalty missed")
        if d["missed_opp"]:
            pen.append(f"{len(d['missed_opp'])} opponent penalty missed")
        parts.append(", ".join(pen))
    var = [v for v in d["var"] if v["d"] not in ("review",)]
    if var:
        parts.append("VAR: " + ", ".join(f"{_VAR.get(v['d'], v['d'])} {_min(v)} ({'our' if v['ours'] else 'their'} player involved{'' if v['ok'] is None else ', stood' if v['ok'] else ', overturned'})" for v in var))
    return " ".join(bits) + ": " + "; ".join(parts)


_VAR = {"penaltyAwarded": "penalty given", "penaltyNotAwarded": "penalty refused", "goalNotAwarded": "goal disallowed", "goalAwarded": "goal given",
        "cardUpgrade": "card upgraded", "redCardGiven": "red shown", "mistakenIdentity": "wrong player carded"}


def _goals(e: dict) -> tuple[int, int]:
    a, b = e["score"].split("-")
    return int(a), int(b)


def _trusted(e: dict) -> dict | None:
    """The game's incident detail, only when its goals add up to the final score (BSD's incident list can be incomplete)."""
    d = e.get("detail")
    return d if d and (len(d["for"]), len(d["against"])) == _goals(e) else None


def how_decided(e: dict) -> list[str]:
    """How the game was won, drawn or lost, worked out from the goal times. Empty when the detail is missing or does not match the score."""
    d = _trusted(e)
    if d is None:
        return []
    mine, theirs = _goals(e)
    out = []
    behind = d["first_goal"] == "against"
    if mine > theirs:
        out.append("came from behind" if behind else "scored first")
        out.append(f"{'one-goal win' if mine - theirs == 1 else f'won by {mine - theirs}'}, winning goal {_min(d['for'][theirs])}")
    elif mine < theirs:
        out.append("conceded first" if behind else "lost after scoring first")
        out.append(f"{'one-goal defeat' if theirs - mine == 1 else f'lost by {theirs - mine}'}, decisive goal {_min(d['against'][mine])}")
    elif mine:
        last_for, last_against = d["for"][-1], d["against"][-1]
        ours_last = (last_for["m"], last_for.get("a") or 0) > (last_against["m"], last_against.get("a") or 0)
        out.append(f"equalised {_min(last_for)}" if ours_last else f"pegged back {_min(last_against)}")
    for k, one, many in (("pens_for", "a penalty scored", "penalties scored"), ("pens_against", "a goal conceded from a penalty", "goals conceded from penalties"),
                         ("missed_own", "missed a penalty", "penalties missed"), ("missed_opp", "opponent missed a penalty", "opponent penalties missed")):
        if d[k]:
            out.append(one if len(d[k]) == 1 else f"{len(d[k])} {many}")
    if d["reds_own"]:
        out.append("own red card " + ", ".join(_min(c) for c in d["reds_own"]))
    if d["reds_opp"]:
        out.append("opponent red card " + ", ".join(_min(c) for c in d["reds_opp"]))
    var = [v for v in d["var"] if v["d"] in ("goalNotAwarded", "penaltyNotAwarded", "penaltyAwarded", "cardUpgrade")]
    if var:
        out.append("VAR: " + ", ".join(f"{_VAR[v['d']]} {_min(v)}" for v in var))
    return out


def form_pattern(entries: list[dict]) -> str:
    """The run counted up (so that a model never has to count): record, goals, how the wins came, first goals, clean sheets, cards and penalties."""
    if not entries:
        return ""
    sc = [_goals(e) for e in entries]
    n = len(entries)
    res = [e["result"] for e in entries]
    bits = [f"{res.count('W')} won, {res.count('D')} drawn, {res.count('L')} lost", f"goals {sum(a for a, _ in sc)}-{sum(b for _, b in sc)}",
            f"clean sheets {sum(1 for _, b in sc if b == 0)}", f"failed to score in {sum(1 for a, _ in sc if a == 0)}"]
    if "W" in res:
        bits.append(f"{sum(1 for a, b in sc if a - b == 1)} of {res.count('W')} win{'s' if res.count('W') > 1 else ''} by one goal")
    if "L" in res:
        bits.append(f"{sum(1 for a, b in sc if b - a == 1)} of {res.count('L')} defeat{'s' if res.count('L') > 1 else ''} by one goal")
    full = [(e, _trusted(e)) for e in entries]
    full = [(e, d) for e, d in full if d is not None]
    if full:
        k = len(full)
        of = f" of {k}" + ("" if k == n else " games with details")
        bits.append(f"scored first in {sum(1 for _, d in full if d['first_goal'] == 'for')}{of}")
        late = sum(1 for e, d in full if e["result"] == "W" and d["for"][_goals(e)[1]]["m"] >= 80)
        if late:
            bits.append(f"{late} won with a goal in the 80th minute or later")
        back = sum(1 for e, d in full if d["first_goal"] == "against" and e["result"] != "L")
        if back:
            bits.append(f"took something after conceding first in {back}")
        shaped = sum(1 for _, d in full if d["reds_own"] or d["reds_opp"] or d["pens_for"] or d["pens_against"] or d["missed_own"] or d["missed_opp"])
        if shaped:
            bits.append(f"a red card or penalty in {shaped}")
    return "; ".join(bits)


XG_GAP = 0.3           # expected goals: a smaller difference in one game says nothing


def xg_text(e: dict) -> str:
    return f"xG {e['xg'][0]:.2f}-{e['xg'][1]:.2f}{' (estimated)' if e.get('xg_estimated') else ''}"


def xg_pattern(entries: list[dict]) -> str:
    """Chances against results, counted up: the xG of the run and the games whose result does not fit the chances. Empty without xG."""
    known = [(e, e["xg"][0] - e["xg"][1]) for e in entries if e.get("xg")]
    if not known:
        return ""
    k = len(known)
    out = [f"xG a game {sum(e['xg'][0] for e, _ in known) / k:.2f} created, {sum(e['xg'][1] for e, _ in known) / k:.2f} allowed" + ("" if k == len(entries) else f" (known for {k} of {len(entries)} games)"),
           f"clearly better chances than the opponent in {sum(1 for _, d in known if d >= XG_GAP)}, clearly worse in {sum(1 for _, d in known if d <= -XG_GAP)}"]
    named = lambda e: {"W": "won", "D": "drew", "L": "lost"}[e["result"]] + f" {e['score']} v {e['opponent']}"
    lucky = [named(e) for e, d in known if d <= -XG_GAP and e["result"] != "L"]
    unlucky = [named(e) for e, d in known if d >= XG_GAP and e["result"] != "W"]
    if lucky:
        out.append("result better than its chances: " + ", ".join(lucky))
    if unlucky:
        out.append("result worse than its chances: " + ", ".join(unlucky))
    return "; ".join(out)


def points(entries: list[dict]) -> int:
    return sum({"W": 3, "D": 1, "L": 0}[e["result"]] for e in entries)


def game_line(e: dict) -> str:
    """One game for the reader of the answer: result, opponent, where and when, how strong the opponent is now, and how it was decided."""
    word = {"W": "Won", "D": "Drew", "L": "Lost"}[e["result"]]
    where = "home" if e["home"] else "away"
    comp = "" if e["competition"] == "league" else f", {e['competition']}{' ' + e['round'] if e.get('round') else ''}"
    strength = ", ".join(x for x in (f"{_ordinal(e['opp_rank'])} of {e['opp_of']}" if e.get("opp_rank") else "", {"stronger": "stronger team by rating", "weaker": "weaker team by rating", "similar": "similar rating"}.get(e.get("tier"), "")) if x)
    how = how_decided(e) + ([xg_text(e)] if e.get("xg") else [])
    return f"**{word} {e['score']}** v {e['opponent']} ({where}, {e['date']}{comp}){' · opponent ' + strength if strength else ''}" + (" · " + "; ".join(how) if how else "")


def form_summary(entries: list[dict]) -> str:
    """The run in one line: W/D/L string and how it split by opponent strength."""
    if not entries:
        return ""
    run = "".join(e["result"] for e in entries)
    by = {}
    for e in entries:
        if e.get("tier"):
            by.setdefault(e["tier"], []).append(e["result"])
    split = "; ".join(f"vs {k}: {''.join(v)}" for k, v in (("stronger", by.get("stronger")), ("similar", by.get("similar")), ("weaker", by.get("weaker"))) if v)
    return run + (f" ({split})" if split else "")


# --------------------------------------------------------------------------------------------- squad and absentees
def squad_compact(resp: dict) -> list[dict]:
    """BSD's season player stats for a squad, reduced to what judges importance."""
    out = []
    for p in (resp or {}).get("players") or []:
        pl = p.get("player") or {}
        if pl.get("id") is None:
            continue
        out.append({"id": pl["id"], "name": pl.get("name") or pl.get("short_name") or "?", "apps": p.get("matches") or 0, "min": p.get("minutes") or 0,
                    "goals": p.get("goals") or 0, "assists": p.get("goal_assist") or 0, "rating": p.get("avg_rating"), "xg": p.get("expected_goals"),
                    "pen_won": p.get("penalty_won") or 0, "pen_conceded": p.get("penalty_conceded") or 0, "red": p.get("red_card") or 0})
    return out


def absentee_rows(absences: list[dict], squad: list[dict]) -> list[dict]:
    """For each absent player (BSD player id or, failing that, name): season minutes as a share of what the team has played, goals +
    assists as a share of the team's, average rating and its rank among regulars. Most important first."""
    if not squad:
        return []
    team_apps = max((p["apps"] for p in squad), default=0)
    team_ga = sum(p["goals"] + p["assists"] for p in squad)
    regulars = sorted((p for p in squad if p["rating"] and p["apps"] >= max(3, team_apps * 0.3)), key=lambda p: p["rating"], reverse=True)
    rank = {p["id"]: i + 1 for i, p in enumerate(regulars)}
    by_id = {p["id"]: p for p in squad}
    by_name = {p["name"].lower(): p for p in squad}
    rows = []
    for a in absences:
        p = by_id.get(a.get("player_id")) or by_name.get(str(a.get("name", "")).lower())
        row = {"name": a.get("name"), "status": a.get("availability"), "reason": a.get("injury_type") or "", "return": a.get("expected_return"), "position": a.get("position")}
        if p:
            row.update(apps=p["apps"], minutes=p["min"], team_apps=team_apps, minutes_share=(p["min"] / (team_apps * 90.0)) if team_apps else None,
                       goals=p["goals"], assists=p["assists"], ga_share=((p["goals"] + p["assists"]) / team_ga) if team_ga else None,
                       rating=p["rating"], rating_rank=rank.get(p["id"]), regulars=len(regulars))
        rows.append(row)
    rows.sort(key=lambda r: (r.get("minutes_share") or 0.0) + (r.get("ga_share") or 0.0), reverse=True)
    return rows


POSITIONS = {"G": "goalkeeper", "GK": "goalkeeper", "D": "defender", "DF": "defender", "M": "midfielder", "MF": "midfielder", "F": "forward", "FW": "forward"}


def describe_absentee(r: dict) -> str:
    pos = str(r.get("position") or "")
    pos = POSITIONS.get(pos.upper(), pos.lower())
    base = f"{r['name']}{', ' + pos if pos else ''} ({r['status']}{', ' + r['reason'].replace('_', ' ') if r.get('reason') else ''}{', back about ' + str(r['return']) if r.get('return') else ''})"
    if "apps" not in r:
        return base + ": no season stats found"
    bits = [f"played in {r['apps']} of {r['team_apps']} games, {r['minutes']:,} min ({r['minutes_share'] * 100:.0f}% of the team's minutes)" if r.get("minutes_share") is not None else f"played in {r['apps']} games"]
    if r["goals"] or r["assists"]:
        bits.append(f"{r['goals']} goal{'' if r['goals'] == 1 else 's'} + {r['assists']} assist{'' if r['assists'] == 1 else 's'}" + (f" ({r['ga_share'] * 100:.0f}% of the team's)" if r.get("ga_share") else ""))
    if r.get("rating"):
        bits.append(f"average match rating {r['rating']:.2f}" + (f" ({_ordinal(r['rating_rank'])} highest of the {r['regulars']} regulars)" if (r.get("rating_rank") or 99) <= 5 else ""))
    return base + ": " + "; ".join(bits)
