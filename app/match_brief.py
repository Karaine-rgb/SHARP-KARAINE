"""A match's facts gathered into one text, and what to do with it:

  - copy it into Gemini (or any chat that can search the web) with the question "what makes this game hard to bet
    on?" - no API, no key, nothing sent from the server;
  - "Ask AI": the server runs a few web searches (Tavily) and asks a free-tier model (Groq) the same question,
    allowed to use only the facts and the dated, numbered search results, and shows the answer with its sources.

Descriptive: it explains the situation and the uncertainty. It makes no pick and nothing here has been shown to
predict results. Retrieval is plain SQL over what the tool already stores; there is no index or vector store."""
from __future__ import annotations

import asyncio
import json
import math
import logging
import re
from datetime import datetime, timezone

from app import ai_budget, bsd_extra, bsd_service, db, llm, local_media, team_research, web_search
from app.ai_budget import AiError
from app.config import settings
from app.signals import ah_line_shift, favorite_strength, steam_moves

logger = logging.getLogger("match_brief")

SIDES = ("home", "draw", "away")
VIEW_NAMES = {"pinnacle": "Pinnacle", "consensus": "BSD bookmaker consensus", "model": "BSD goals model", "polymarket": "Polymarket"}


# ------------------------------------------------------------------------------------------ gathering
def _valid(series: list[dict]) -> list[dict]:
    return [s for s in series if s.get("fair_home_prob") is not None and s.get("status") != "suspended"]


async def build_pack(matchup_id: int) -> dict:
    from app.api import _main_line_series          # imported here: app.api imports many modules

    m = await db.fetchrow("select id, home_team, away_team, league_name, start_time, mjp_round_label from matchups where id = $1", matchup_id)
    if m is None:
        raise LookupError("no such match")
    series = (await _main_line_series([matchup_id])).get(matchup_id, {"moneyline": [], "spread": []})
    ml, sp = series["moneyline"], series["spread"]
    valid = _valid(ml)
    pin = None
    if valid:
        first, last = valid[0], valid[-1]
        now = [last["fair_home_prob"], last["fair_draw_prob"], last["fair_away_prob"]]
        opened = [first["fair_home_prob"], first["fair_draw_prob"], first["fair_away_prob"]]
        pin = {"now": now, "open": opened, "move_pp": [(a - b) * 100.0 for a, b in zip(now, opened)], "snapshots": len(valid),
               "first_at": first["captured_at"].isoformat(), "last_at": last["captured_at"].isoformat()}
        latest = await db.fetchrow(bsd_service._PIN + " order by captured_at desc limit 1", matchup_id)
        pj = bsd_service._pin_json(latest)
        pin["margin_pct"] = pj["margin_pct"] if pj else None
    pack = {"match": {"id": m["id"], "home": m["home_team"], "away": m["away_team"], "league": m["league_name"],
                      "kickoff": m["start_time"], "round": m["mjp_round_label"]},
            "pinnacle": pin, "ah": ah_line_shift(sp) if sp else None, "engine": favorite_strength(sp, ml) if sp else None,
            "steam": steam_moves(ml, m["start_time"]) if ml else [], "views": None, "news": None}
    try:
        views = await bsd_extra.views_panel(matchup_id)
        if views.get("linked"):
            pack["views"] = views
            pack["news"] = await bsd_service.news_panel(matchup_id)
    except Exception:           # BSD not set up or a hiccup: the pack is still useful without it
        logger.exception("BSD part of the pack failed for %s", matchup_id)
    return pack


# ------------------------------------------------------------------------------------------ rendering
def _pct(x) -> str:
    return f"{x * 100:.1f}%"


def _pp(x) -> str:
    return f"{x:+.1f}"


def _hours(kickoff: datetime) -> str:
    h = (kickoff - datetime.now(timezone.utc)).total_seconds() / 3600.0
    return f"in {h:.1f} h" if h >= 0 else f"{-h:.1f} h ago"


def _form_line(name: str, f: dict | None) -> str | None:
    if not f:
        return None
    return (f"{name}: {f.get('form') or '-'} (last {f['matches']}: {f['won']}W {f['drawn']}D {f['lost']}L, goals {f['goals_for']}-{f['goals_against']}, "
            f"{f['points_per_match']} points a match)")


def _fixture_text(f: dict) -> str:
    where = "H" if f["home"] else "A"
    comp = "" if f["competition"] == "league" else f" [{f['competition']}{', ' + f['round'] if f.get('round') else ''}]"
    res = f" {f['result']}" if f.get("result") else ""
    return f"{f['date']} {f['opponent']} ({where}){res}{comp}"


def _situation_lines(sit: dict | None, home: str, away: str) -> list[str]:
    """Stakes, schedule and conditions from BSD's situation data (all parts optional)."""
    if not sit:
        return []
    L = []
    bits = [sit.get("round"), "local derby" if sit.get("derby") else None, "neutral ground" if sit.get("neutral") else None,
            f"away side travels {sit['travel_km']:.0f} km" if sit.get("travel_km") else None]
    w = sit.get("weather")
    if w and w.get("description"):
        bits.append(f"forecast: {w['description']}" + (f", {w['temperature_c']:.0f} C" if w.get("temperature_c") is not None else "") + (f", wind {w['wind']}" if w.get("wind") is not None else ""))
    if sit.get("pitch"):
        bits.append(f"pitch: {sit['pitch']}")
    bits = [b for b in bits if b]
    if bits:
        L.append("SITUATION: " + " | ".join(bits))
    co = sit.get("coaches") or {}
    if co:
        L.append("COACHES: " + "; ".join(f"{nm}: {c['name']}" + (f" ({c['style']}" + (f", usually {c['formation']}" if c.get("formation") else "") + ")" if c.get("style") else "")
                                         for nm, c in ((home, co.get("home")), (away, co.get("away"))) if c))
    t = sit.get("table")
    if t:
        for nm, r in ((home, t.get("home")), (away, t.get("away"))):
            if r and r.get("position"):
                L.append(f"TABLE {nm}: position {r['position']}, {r['points']} pts from {r['played']}, goal difference {r['gd']:+d}, last five {r.get('form') or '-'}"
                         + (f", in the {r['zone']} places" if r.get("zone") else ""))
    sch = sit.get("schedule") or {}
    for nm, key in ((home, "home"), (away, "away")):
        sc = sch.get(key) or {}
        if sc.get("last") or sc.get("next"):
            rest = f" (rest before this match: {-sc['last'][-1]['days']:.1f} days)" if sc.get("last") else ""
            L.append(f"SCHEDULE {nm}{rest}: last: " + ("; ".join(_fixture_text(f) for f in sc.get("last", [])) or "-") + " | next: " + ("; ".join(f"{_fixture_text(f)} in {f['days']:.0f} d" for f in sc.get("next", [])) or "-"))
    r = sit.get("referee")
    if r:
        L.append(f"REFEREE: {r['name']}" + (f" ({r['matches']} matches" + (f", {r['yellow']:.1f} yellow and {r['red']:.2f} red cards a match" if r.get("yellow") is not None and r.get("red") is not None else "")
                                           + (f", {r['goals']:.1f} goals a match" if r.get("goals") else "") + ")" if r.get("matches") else ""))
    return L


def _research_form_lines(res: dict | None, home: str, away: str, compact: bool) -> list[str]:
    """Last five games overall and last five at the relevant venue for each team, with opposition strength and how each game went."""
    if not res or not res.get("form"):
        return []
    L = []
    for side, name in (("home", home), ("away", away)):
        f = (res["form"] or {}).get(side) or {}
        ov, ve = f.get("overall") or [], f.get("venue") or []
        if ov:
            L.append(f"FORM {name}, last {len(ov)} games in all competitions, oldest first (opposition strength = BSD team rating today, a proxy): {team_research.form_summary(ov)}")
            if not compact:
                L.extend("  " + team_research.describe(e) for e in ov)
        if ve:
            L.append(f"FORM {name}, last {len(ve)} {'home' if side == 'home' else 'away'} games: {team_research.form_summary(ve)}")
            if not compact:
                seen = {(e["date"], e["opponent"]) for e in ov}
                L.extend("  " + (f"{e['date']} {e['opponent']} {e['result']} {e['score']} (described above)" if (e["date"], e["opponent"]) in seen else team_research.describe(e)) for e in ve)
    return L


def uncertainty_signals(pack: dict) -> list[str]:
    """What, in the data, keeps this match uncertain - computed, not written by a model. The thresholds are descriptive labels, not validated predictors
    (this tool's own backtests found no predictive value in the price-movement signals)."""
    m = pack["match"]
    home, away = m["home"], m["away"]
    L = []
    p = pack["pinnacle"]
    if p:
        probs = p["now"]
        names = [home, "the draw", away]
        order = sorted(range(3), key=lambda i: -probs[i])
        top, second = probs[order[0]], probs[order[1]]
        h = -sum(x * math.log(x) for x in probs if x > 0) / math.log(3)
        shape = "no clear favourite" if top < 0.45 else "a clear favourite" if top >= 0.55 else "a moderate favourite"
        L.append(f"- Price shape: {names[order[0]]} is the most likely outcome at {top * 100:.1f}% ({shape}), only {(top - second) * 100:.1f} points ahead of {names[order[1]]}; "
                 f"the draw is {probs[1] * 100:.1f}% (the draw price averages about 28% in this tool's 175-match history); outcome uncertainty {h:.2f} (1.00 = all three outcomes equally likely).")
        big = max(range(3), key=lambda i: abs(p["move_pp"][i])) if p["snapshots"] > 1 else None
        if big is not None and abs(p["move_pp"][big]) >= 1.0:
            L.append(f"- Movement: {names[big]} has moved {p['move_pp'][big]:+.1f} points since the first price this tool saw.")
    ah = pack["ah"]
    if ah and ah.get("opening") is not None:
        op, cur = ah["opening"], ah["current"]
        note = (" - a level opening line (39% of the 115 matches in this tool's history opened that way)" if op == 0
                else " - a tight line, the market sees the sides as close" if abs(op) <= 0.25 else "")
        L.append(f"- Handicap: opened at {op:+g}, now {cur:+g}{note}.")
    v = pack["views"]
    if v:
        others = [x for x in v["sources"] if x["name"] != "pinnacle" and x["delta_pp"][0] is not None]
        if v["agreement"].get("same_favourite") is False:
            picks = v["agreement"].get("picks") or {}
            who = lambda val: home if val == "home" else away if val == "away" else "the draw"
            L.append("- Market views disagree on the favourite" + (": " + ", ".join(f"{VIEW_NAMES.get(k, k)} {who(val)}" for k, val in picks.items()) if picks else "") + ".")
        elif others:
            spread = max(abs(d) for x in others for d in x["delta_pp"])
            if spread >= 3.0:
                L.append(f"- The other market views sit up to {spread:.1f} points from Pinnacle on some outcome (3 or more is flagged).")
        for a in v.get("alerts") or []:
            L.append(f"- Schedule alert: {a['text']}.")
        sit = (v.get("context") or {}).get("situation") or {}
        rest = {}
        for side, name in (("home", home), ("away", away)):
            last = ((sit.get("schedule") or {}).get(side) or {}).get("last") or []
            if last:
                rest[name] = (-last[-1]["days"], last[-1]["competition"])
        if len(rest) == 2:
            (n1, (d1, c1)), (n2, (d2, c2)) = rest.items()
            notes = [f"{n} played {c} {d:.0f} days before" for n, (d, c) in rest.items() if c != "league" and d <= 5]
            if abs(d1 - d2) >= 1.5 or notes:
                L.append(f"- Rest: {n1} {d1:.1f} days since the last game, {n2} {d2:.1f}" + (f" ({'; '.join(notes)})" if notes else "") + ".")
    n = pack["news"]
    if n and n.get("linked"):
        squads = (((v or {}).get("context") or {}).get("research") or {}).get("squads") or {}
        for side, name in (("home", home), ("away", away)):
            rows = team_research.absentee_rows(n["absences"][side], squads.get(side) or []) if n["absences"][side] else []
            key = [r for r in rows if (r.get("minutes_share") or 0) >= 0.5]
            if key:
                L.append(f"- Key absences for {name} (regulars with at least half the team's minutes): " + ", ".join(f"{r['name']} ({r['status']}, {r['minutes_share'] * 100:.0f}% of minutes)" for r in key[:4]) + ".")
            elif n["absences"][side]:
                L.append(f"- {name}: {len(n['absences'][side])} listed out or doubtful, none a regular with half the team's minutes (or no season stats were found).")
        lu = n.get("lineups")
        if lu and lu.get("status") == "predicted":
            L.append("- Lineups are only predicted so far, not confirmed.")
    return ["UNCERTAINTY SIGNALS (computed by this tool from the data above; labels are descriptive, not validated predictors):"] + L if L else []


def render_facts(pack: dict, compact: bool = False) -> str:
    """The match as text. `compact` keeps the form to one summary line per list and fewer absentees (used for a whole round, and when the text is too long)."""
    m, L = pack["match"], []
    home, away = m["home"], m["away"]
    L.append(f"MATCH: {home} (home) vs {away} (away) | {m['league'] or 'league unknown'} | kickoff {m['kickoff'].strftime('%Y-%m-%d %H:%M')} UTC ({_hours(m['kickoff'])})")
    p = pack["pinnacle"]
    if p:
        L.append(f"PINNACLE 1X2, fair probabilities with the bookmaker margin removed: now {home} {_pct(p['now'][0])} / draw {_pct(p['now'][1])} / {away} {_pct(p['now'][2])}"
                 + (f"; margin {p['margin_pct']:.1f}%" if p.get("margin_pct") is not None else ""))
        if p["snapshots"] > 1:
            L.append(f"  Since the first price this tool saw ({p['snapshots']} readings): {home} {_pp(p['move_pp'][0])} pts, draw {_pp(p['move_pp'][1])}, {away} {_pp(p['move_pp'][2])} "
                     f"(opened {home} {_pct(p['open'][0])} / draw {_pct(p['open'][1])} / {away} {_pct(p['open'][2])})")
    else:
        L.append("PINNACLE 1X2: no price stored yet")
    ah = pack["ah"]
    if ah and ah.get("opening") is not None:
        L.append(f"ASIAN HANDICAP (home side): opened at {ah['opening']:+g}, now {ah['current']:+g}")
    eng = pack["engine"]
    if eng and eng.get("favorite"):
        who = home if eng["favorite"] == "home" else away
        L.append(f"TOOL'S FAVOURITE READING: {who} (opening AH favourite{', lead change since' if eng.get('lead_change') else ''}); confirming move {eng.get('confirming_move_pp') or 0:.1f} pts, confidence {eng.get('confidence')}")
    for s in pack["steam"]:
        who = {"home": home, "draw": "the draw", "away": away}[s["side"]]
        sw = s["swings"][0]
        when = f", {s['timing']} ({s['hours_before_kickoff']} h before kickoff)" if s.get("timing") else ""
        L.append(f"STEAM MOVE: {who} {_pp(sw['change_pp'])} pts in a fast move{when}")
    v = pack["views"]
    if v:
        others = [s for s in v["sources"] if s["name"] != "pinnacle"]
        for s in others:
            e = s.get("extra") or {}
            extra = []
            if e.get("xg_home") is not None and e.get("xg_away") is not None:
                extra.append(f"expected goals {e['xg_home']:.2f}-{e['xg_away']:.2f}")
            if e.get("over25") is not None:
                extra.append(f"over 2.5 goals {_pct(e['over25'])}")
            if e.get("btts") is not None:
                extra.append(f"both teams score {_pct(e['btts'])}")
            if e.get("liquidity") is not None:
                extra.append(f"liquidity ${e['liquidity']:,.0f}")
            d = s["delta_pp"]
            diff = f"; vs Pinnacle {_pp(d[0])}/{_pp(d[1])}/{_pp(d[2])} pts" if d[0] is not None else ""
            L.append(f"{VIEW_NAMES.get(s['name'], s['name']).upper()} (fair 1X2): {home} {_pct(s['probs'][0])} / draw {_pct(s['probs'][1])} / {away} {_pct(s['probs'][2])}{diff}"
                     + (f"; {', '.join(extra)}" if extra else ""))
        if v["agreement"].get("same_favourite") is False:
            L.append("NOTE: the sources above do not name the same favourite.")
        for a in v.get("alerts") or []:
            L.append(f"SCHEDULE ALERT: {a['text']}" + (f" ({a['old']} -> {a['new']})" if a["kind"] == "kickoff" else ""))
        ctx = v.get("context")
        if ctx:
            research = ctx.get("research")
            lines = _research_form_lines(research, home, away, compact)
            if lines:
                L.extend(lines)
            else:                                                       # no per-game research stored: the short form summary
                for line in (_form_line(home, ctx.get("form_home")), _form_line(away, ctx.get("form_away"))):
                    if line:
                        L.append("FORM " + line)
            L.extend(_situation_lines(ctx.get("situation"), home, away))
            h = ctx.get("h2h")
            if h:
                L.append(f"HEAD TO HEAD: {h['meetings']} meetings; {home} won {h['home_wins']}, drawn {h['draws']}, {away} won {h['away_wins']}"
                         + (f"; {h['avg_goals']:.1f} goals a match" if h.get("avg_goals") else "")
                         + ("; recent: " + "; ".join(f"{r['date']} {r['home']} {r['score']}" for r in h["recent"][:3]) if h["recent"] else ""))
    n = pack["news"]
    if n and n.get("linked"):
        squads = (((pack["views"] or {}).get("context") or {}).get("research") or {}).get("squads") or {}
        for side, name in (("home", home), ("away", away)):
            out = n["absences"][side]
            rows = team_research.absentee_rows(out, squads.get(side) or []) if out else []
            if rows and any("apps" in r for r in rows):
                L.append(f"OUT/DOUBTFUL for {name}, most important first (season stats from BSD; share = of the team's minutes / goals + assists):")
                L.extend("  " + team_research.describe_absentee(r) for r in rows[: (3 if compact else 6)])
            elif out:
                L.append(f"OUT/DOUBTFUL for {name} (BSD squad data, club's current list): " + "; ".join(
                    f"{a['name']} ({a['availability']}{', ' + a['injury_type'] if a['injury_type'] else ''}{', back about ' + a['expected_return'] if a['expected_return'] else ''})"
                    for a in out))
            elif n.get("checked_at"):
                L.append(f"OUT/DOUBTFUL for {name}: nobody listed")
        lu = n.get("lineups")
        if lu and lu.get("status") != "unavailable":
            L.append(f"LINEUPS: {lu['status']}" + (" (BSD's prediction, not official)" if lu["status"] == "predicted" else "")
                     + "".join(f"; {nm} {lu[sd]['formation']}" for sd, nm in (("home", home), ("away", away)) if lu.get(sd) and lu[sd].get("formation")))
    L.extend(uncertainty_signals(pack))
    return "\n".join(L)


TASK = """Task: build a research file on this match, team by team, then say what makes it hard (or easier) to bet on. The numbers in the data above are reliable: build on them, do not redo them, and check them against what you find.
For EACH team (home side first):
1. TEAM NEWS from the club's own national and local media (outlet and date for every item): confirmed and doubtful absentees with reason and expected return, suspensions, returning players, the probable XI, and what the manager said at the press conference.
2. FORM: the last 5 results in all competitions and the last 5 at home (home side) or away (visitors). For each game say how it was won or lost, how strong the opponent was (the data labels opponents stronger / similar / weaker by BSD rating; correct it if you know better) and whether refereeing decisions shaped it - red cards, penalties given or refused, VAR reviews, disallowed goals. The data lists those events; check the match reports for controversy. Say whether the results flatter the team or hurt it.
3. KEY ABSENTEES: for each important player who is out, how key he has been this season (the data gives minutes, goals + assists and ratings, with his share of the team's), who replaces him and how big the drop-off is.
4. MOTIVATION: league position and what is at stake (title, Europe, relegation, cup), derby or rivalry, a recent manager change or pressure on the manager.
5. ROTATION RISK: fixture congestion around this game (the schedule is in the data), cup or European games, the manager's habits, whether key players are being rested or managed.
Then for the match: head-to-head context, conditions (weather, pitch, referee tendencies), where the market views disagree, and what is still uncertain.
Finish with a short VERDICT: the 3 to 5 biggest reasons this match is hard to bet on, ranked, each with the outcome it keeps live (home / draw / away), and what the prices suggest makes it a good jackpot-draw match (I do not know how the bookmaker chooses jackpot matches, so label that part as inference from the price shape, the market disagreement and the news uncertainty).
(In my own small test of 58 matches Pinnacle's price followed team strength plus home advantage, and recent form added nothing detectable, so treat any claim that the price "reflects form" with caution unless you find evidence.)
Rules: keep three things apart - "from the data above", "from the web (outlet + date)" and "my inference". Do not invent facts or statistics; if you cannot find something, say so. Give no pick and no certainty: this is for understanding the situation."""


def media_guide(pack: dict) -> str:
    return local_media.prompt_guide(pack["match"]["league"], pack["match"]["home"], pack["match"]["away"])


def gemini_prompt(facts: str, guide: str = "") -> str:
    return ("I am judging how hard a football match is to bet on. Below is data from my own tracking tool (Pinnacle prices, other market views, "
            "team news, the last five games of each side in detail, how key the absentees are, form, schedule). Use it, and use web search for anything newer or missing.\n"
            + (guide + "\n" if guide else "") + "\n" + facts + "\n\n" + TASK)


def round_prompt(blocks: list[str], label: str | None, guide: str = "") -> str:
    body = "\n\n".join(f"--- MATCH {i} ---\n{b}" for i, b in enumerate(blocks, 1))
    return (f"I am judging a round of football matches ({label or 'current round'}), {len(blocks)} in all. Below is data from my own tracking tool for each match "
            "(Pinnacle prices, other market views, team news, a summary of each side's last five games, how key the absentees are, schedule). Use it, and use web search for anything newer or missing.\n"
            "For each club, get the news from its own country's national and local media in the local language (name the outlet and date), not only English-language sources.\n\n" + body +
            "\n\nTask: for EACH match give a short entry (about 150 words) with a difficulty rating (low / medium / high) and the main reasons, covering for each team: team news from local media, "
            "form (how the last results were won or lost, against what opposition, any red cards / penalties / VAR decisions that shaped them), key absentees and how key they have been this season, "
            "motivation and stakes, and rotation risk; plus what the price may be missing and what is uncertain. Then list the matches from hardest to easiest to read. "
            "Cite an outlet and date for anything from the web. Keep three things apart: from the data above, from the web, and your inference. Do not invent facts; say when you cannot find something. Give no picks and no certainty.")


# ------------------------------------------------------------------------------------------ Ask AI
# A short research run instead of one pass over snippets:
#   1. search (4 open queries + 1 limited to preferred football sites)        5 search credits
#   2. read the most useful pages in full (the passages that answer the question)   about 2 credits
#   3. a first model call takes notes from the pages and says what to look up next
#   4. up to 3 follow-up searches on what the notes found (named players, a manager's comments, ...)   up to 3 credits
#   5. a second model call writes the brief from the tool's data, the notes and the follow-up results
# Two model calls and up to ~10 search credits; Groq's per-minute token limit makes the second call wait, so a run takes 1-2 minutes.
MAX_DOCS = 14
MAX_READ = 6
FOLLOWUPS = 3
READER_CHARS = 13000
SYNTH_CHARS = 14000
FACTS_CAP = 8500          # the tool's own data in the final prompt; longer text is re-rendered compactly
NOTES_CAP = 3200
UNREADABLE = ("youtube.com", "youtu.be", "/video/", "/videos/", "/watch", "facebook.com", "instagram.com", "tiktok.com")


def preferred_domains() -> list[str]:
    return [d.strip().lower() for d in settings.ai_preferred_domains.split(",") if d.strip()]


def search_plan(pack: dict) -> list[dict]:
    """Six searches: an English preview, each club's news in its own country's language and media (Tavily's country + language boost, and a
    search limited to that country's national outlets), and one on stakes / form / rotation."""
    m = pack["match"]
    h, a, lg = m["home"], m["away"], (m["league"] or "").split(" - ")[-1]
    media = local_media.media_for(m["league"])
    plan = [{"q": f"{h} vs {a} preview predicted lineup injuries {lg}".strip(), "topic": "news", "time_range": "week"}]
    for team in (h, a):
        q = local_media.local_queries(team, media)
        if media and q["local"]:
            plan.append({"q": q["local"], "topic": "general", "time_range": "week", "country": media["tavily"], "language": media["lang"]})
            plan.append({"q": q["local"], "topic": "news", "time_range": "week", "domains": media["outlets"]})
        elif media:                                             # an English-language country: its national outlets
            plan.append({"q": q["english"], "topic": "news", "time_range": "week", "domains": media["outlets"]})
            plan.append({"q": q["english"], "topic": "news", "time_range": "week"})
        else:
            plan.append({"q": q["english"], "topic": "news", "time_range": "week"})
            plan.append({"q": f"{team} {h if team == a else a} team news predicted lineups", "topic": "news", "time_range": "week", "domains": preferred_domains()})
    plan.append({"q": f"{h} vs {a} stakes standings rotation fixture congestion form", "topic": "news", "time_range": "month"})
    return plan


def _domain(url: str) -> str:
    return url.split("/")[2].lower().removeprefix("www.") if "//" in url else url.lower()


def rank_for_reading(docs: list[dict], pack: dict, preferred: list[str], k: int = MAX_READ) -> list[dict]:
    """Which pages are worth reading in full: preferred football sites, both teams named, recent, not video; at most 2 a site."""
    m = pack["match"]
    hw, aw = _team_words(m["home"]), _team_words(m["away"])
    scored = []
    for d in docs:
        u = d["url"].lower()
        if any(x in u for x in UNREADABLE):
            continue
        text = f"{d['title']} {d['content']}".lower()
        score = (2 if any(_domain(u).endswith(p) for p in preferred) else 0) + (2 if any(w in text for w in hw) and any(w in text for w in aw) else 1)
        score += 1 if d.get("published") else 0
        scored.append((score, d.get("published") or "", d))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    out, per_site = [], {}
    for _, _, d in scored:
        site = _domain(d["url"])
        if per_site.get(site, 0) >= 2:
            continue
        per_site[site] = per_site.get(site, 0) + 1
        out.append(d)
        if len(out) >= k:
            break
    return out


READER_SYSTEM = ("You read football news excerpts for someone assessing an upcoming match. Extract only concrete, checkable facts about THIS match and the two teams, "
                 "as short bullets citing the document number like [3]. START EVERY BULLET WITH THE TEAM IT CONCERNS in brackets - [Liverpool], [Tottenham], [Both] or [Match] - "
                 "and decide it from the text (a player who has moved clubs belongs to his current club; say 'ex-Liverpool' if the article stresses it). "
                 "If a document gives a predicted or confirmed XI, copy ALL eleven names in position order with the formation, the date and whether it is predicted or confirmed. Cover: confirmed and doubtful absentees with names, reason and return date; suspensions; "
                 "predicted or confirmed lineups and formation; manager comments; league position, points, stakes (title, Europe, relegation, cup); rotation hints; "
                 "fixture congestion and travel; weather, pitch, referee; anything that contradicts something else. Quote names and numbers exactly. "
                 "Many documents are national or local media in Spanish, Italian, German, French, Dutch, Portuguese, Turkish and other languages: read them in their language and write the notes in English, keeping player names as written, and say which outlet it is when it is a local one. "
                 "Ignore items about other matches. An article about an EARLIER game (a different opponent) says nothing about availability for this one unless it states "
                 "that the player is still out or doubtful - if you use such an article, say it is about an earlier game. Note the document's date when it matters.\n"
                 "The tool already holds the league table, form, rest days, weather, referee, market prices and a squad injury list, so do not search for those. "
                 "Propose up to 3 follow-up web searches that would settle the biggest gap or check the most important player or news you found, using the names you found.\n"
                 "Each follow-up must be a plain search query of 3-10 words with no explanation and no quotation marks.\n"
                 "Keep the notes to at most 25 bullets.\n"
                 "Reply in exactly this form, FOLLOWUPS first:\nFOLLOWUPS:\n- search query\n- search query\nNOTES:\n- ...\n- ...")

SYNTH_SYSTEM = ("You write a short, decisive analysis of why ONE football match is hard to bet on, for someone choosing results in a 17-match jackpot. You receive FACTS from their tracking tool "
                "(including UNCERTAINTY SIGNALS the tool computed, each side's last five games with opposition strength and referee events, and each absentee's season importance), "
                "NOTES taken from articles (some from each club's own national media, in other languages) and SOURCES with dates. Digest all of it and answer in AT MOST 380 words, in exactly this structure:\n"
                "**Verdict** - one sentence: how hard the match is and the single biggest reason.\n"
                "**Why it is hard to bet on** - 3 to 5 numbered reasons, most important first. Each: the point, the evidence (numbers from the FACTS; [n] for anything from the web) and which outcome it keeps live (home / draw / away).\n"
                "**What the price says** - what Pinnacle's fair prices and the other market views imply, and why a jackpot compiler would want a match like this. The tool does NOT know how the bookmaker chooses "
                "jackpot matches: say that this part is inference, and base it on the price shape, the market disagreement and the news uncertainty.\n"
                "**Team news that matters** - only what changes the picture, at most two bullets per side: key absentees with their FACTS numbers, doubtful or only-predicted lineups, motivation, rotation or congestion.\n"
                "**Check before kickoff** - two or three specific things (name the players or lineups to confirm).\n"
                "Rules: use ONLY the FACTS, NOTES and SOURCES. Cite every web claim as [n]; FACTS need no citation. If something is not covered write 'not found'. Flag items older than a week. "
                "Each note starts with the team it concerns: keep every fact under that team and never move a player to the other side. "
                "Never invent names, quotes, statistics or lineups. Season statistics (minutes, goals, assists, ratings, shares) may ONLY be copied from the FACTS lines under OUT/DOUBTFUL; never estimate or recall them. "
                "Do not add a player's position, first name, age or nationality unless the NOTES or FACTS give it. Do not call a match a derby or a rivalry unless the FACTS say 'local derby' or a source says so. "
                "When a number from the web conflicts with the FACTS (league position, points), use the FACTS and say they differ. "
                "Do not add tactical or stakes commentary that no source or fact states; if you infer something, label it (inference) and keep inferences few. "
                "Do not judge whether the price is right or wrong. No pick, no tip, no confidence level. In the tool owner's own small test (58 matches) Pinnacle's price followed "
                "team strength plus home advantage and recent form added nothing detectable, so do not claim the price 'reflects form' without evidence. "
                "Finish every section: be brief rather than long.")


def parse_reader(text: str) -> tuple[str, list[str]]:
    """The reader model's NOTES and FOLLOWUPS, in either order (tolerant: a missing marker means none of that part)."""
    fm = re.search(r"FOLLOW-?UPS?\s*:?", text, flags=re.I)
    nm = re.search(r"\bNOTES\s*:?", text, flags=re.I)
    if fm and nm:
        first, second = (fm, nm) if fm.start() < nm.start() else (nm, fm)
        seg = {first: text[first.end():second.start()], second: text[second.end():]}
        follow_text, notes = seg[fm], seg[nm]
    elif fm:
        follow_text, notes = text[fm.end():], text[:fm.start()]
    elif nm:
        follow_text, notes = "", text[nm.end():]
    else:
        follow_text, notes = "", text
    queries = []
    for line in follow_text.splitlines():
        q = re.sub(r"^[\s\-*\d.)]+", "", line).strip()
        quoted = re.match(r"^[\"“”'‘’](.+?)[\"“”'‘’]", q)            # “query” – why: keep just the query
        q = quoted.group(1) if quoted else re.split(r"\s[–—-]\s", q)[0]
        q = q.strip().strip("\"“”'‘’").strip()
        if len(q) >= 8 and len(q.split()) <= 14 and q.lower() not in {x.lower() for x in queries}:
            queries.append(q[:120])
    return notes.strip(), queries[:FOLLOWUPS]


def reader_message(pack: dict, docs: list[dict], max_chars: int) -> str:
    m = pack["match"]
    head = f"MATCH: {m['home']} (home) vs {m['away']} (away), {m['league'] or ''}, kickoff {m['kickoff'].strftime('%Y-%m-%d %H:%M')} UTC\n\nDOCUMENTS:\n"
    budget = max_chars - len(head) - 200
    parts, used = [], 0
    for d in docs:                                   # full pages first (they come first in `docs`), then snippets
        body = d.get("page") or d["content"]
        cap = 2600 if d.get("page") else 450
        chunk = f"[{d['n']}] {d['title']} ({d['published'] or 'date unknown'}) {_domain(d['url'])}\n{body[:cap]}\n"
        if used + len(chunk) > budget:
            chunk = chunk[: max(0, budget - used)]
        if chunk:
            parts.append(chunk)
            used += len(chunk)
        if used >= budget:
            break
    return head + "\n".join(parts)


def synth_message(facts: str, notes: str, docs: list[dict], followup_docs: list[dict], max_chars: int) -> str:
    """Facts, notes, follow-up results and sources, each within its own share so that a long fact sheet cannot crowd out the notes."""
    sources = "\n".join(f"[{d['n']}] {d['title'][:100]} ({d['published'] or 'date unknown'}) {_domain(d['url'])}" for d in docs)[:1500]
    extra = "\n\n".join(f"[{d['n']}] {d['title'][:100]} ({d['published'] or 'date unknown'})\n{d['content'][:450]}" for d in followup_docs)[:1500]
    tail = f"\n\nSOURCES:\n{sources}\n\nQuestion: Why is this match hard to bet on, and what does the price suggest makes it a jackpot-draw fit?"
    room = max_chars - len(tail) - (len(extra) + 40 if extra else 0)
    notes_cap = min(NOTES_CAP, max(500, room - FACTS_CAP - 60))
    facts_cap = max(1000, room - min(len(notes or "(none)"), notes_cap) - 60)
    no_stats = "" if "most important first" in facts else ("\nNOTE: the FACTS contain NO season statistics for any absentee (minutes, goals, assists, ratings). "
                                                         "Do not state any such numbers; for each absentee write only what the NOTES say and add 'no season stats available'.")
    body = f"FACTS:\n{facts[:facts_cap]}{no_stats}\n\nNOTES FROM ARTICLES:\n{(notes or '(none)')[:notes_cap]}" + (f"\n\nFOLLOW-UP SEARCH RESULTS:\n{extra}" if extra else "")
    return body[:max_chars - len(tail)] + tail


def unsupported_stats(answer: str, facts: str) -> list[str]:
    """Season statistics quoted in the answer that appear nowhere in the facts (the model once invented minutes and ratings for absentees).
    Checks 'NNNN min' and 'rating N.N' patterns; returns what could not be found."""
    norm = lambda t: re.sub(r"[\s,\u202f\u00a0]", "", t)
    f = norm(facts)
    bad = []
    for m in re.finditer(r"(\d[\d\s,\u202f\u00a0]{2,6})\s*min\b", answer):
        n = norm(m.group(1))
        if len(n) >= 3 and n not in f:
            bad.append(f"{m.group(1).strip()} min")
    for m in re.finditer(r"rating\s*(?:of\s*)?(\d\.\d{1,2})", answer, flags=re.I):
        if m.group(1) not in facts:
            bad.append(f"rating {m.group(1)}")
    return sorted(set(bad))


def clean_answer(text: str) -> str:
    """Models sometimes write citations as 【5】, 【NOTE [11]】 or 【FACTS】 / 【UNCERTAINTY SIGNALS】; show them as [5] / (facts) so the page can link them."""
    def fix(m):
        inner = m.group(1)
        nums = re.findall(r"\[(\d{1,2})\]", inner) or re.findall(r"^\s*(\d{1,2})\b", inner)       # 【NOTE [11]】 -> [11]; 【9†L1-L3】 -> [9]
        return "".join(f"[{n}]" for n in nums[:2]) if nums else "(facts)"
    return re.sub(r"【([^】]*)】", fix, text)


def _team_words(name: str) -> list[str]:
    words = [w.lower() for w in re.split(r"[^\w]+", name) if len(w) >= 4 and w.lower() not in {"city", "united", "town", "club"}]
    return words or [name.lower()]


def relevant(result: dict, pack: dict) -> bool:
    """A search result is kept only if its title or snippet names one of the two teams (cuts unrelated hits)."""
    text = f"{result['title']} {result['content']}".lower()
    m = pack["match"]
    return any(w in text for team in (m["home"], m["away"]) for w in _team_words(team))


async def _chat(system: str, user: str, *, max_tokens: int, temperature: float, reasoning: str) -> dict:
    """One model call; if the model spends its whole allowance reasoning and returns nothing, try once more with light reasoning."""
    try:
        return await llm.client.chat(system, user, max_tokens=max_tokens, temperature=temperature, reasoning=reasoning)
    except AiError as exc:
        if "no text" in str(exc) and reasoning != "low":
            logger.info("empty reply at reasoning=%s; retrying with low", reasoning)
            return await llm.client.chat(system, user, max_tokens=max_tokens, temperature=temperature, reasoning="low")
        raise


_lock = asyncio.Lock()
_job: dict = {"state": "idle"}


def _cited(text: str) -> set[int]:
    return {int(n) for n in re.findall(r"\[(\d{1,2})\]", text)}


async def store_brief(matchup_id: int, model: str, answer: str, sources: list, queries: list, usage: dict, notes: str) -> str | None:
    """Save an answer and keep only the latest one per match (older ones are deleted, so storage cannot grow with every click).
    Returns the saved time, or None if it could not be saved (the caller still shows the answer)."""
    try:
        row = await db.fetchrow(
            """insert into ai_briefs (matchup_id, model, answer, sources, queries, usage, notes) values ($1,$2,$3,$4,$5,$6,$7) returning created_at, id""",
            matchup_id, model, answer, json.dumps(sources), json.dumps(queries), json.dumps(usage), notes)
    except Exception:                # the answer cost credits: show it even if it could not be stored
        logger.exception("could not store the AI answer for %s", matchup_id)
        return None
    try:
        await db.execute("delete from ai_briefs where matchup_id = $1 and id <> $2", matchup_id, row["id"])
    except Exception:
        logger.exception("could not remove older AI answers for %s", matchup_id)
    return row["created_at"].isoformat() if row else None


async def run_ask(matchup_id: int, progress=lambda step, detail="": None) -> dict:
    """The research run described above. One at a time. Raises AiError with a message meant for the user."""
    if not web_search.client.configured:
        raise AiError("TAVILY_API_KEY is not set on the server")
    if not llm.client.configured:
        raise AiError("GROQ_API_KEY is not set on the server")
    if _lock.locked():
        raise AiError("an AI question is already running; wait for it to finish")
    async with _lock:
        await web_search.ledger.check(12)            # refuse before spending anything if either allowance is short
        await llm.ledger.check(2)
        progress("Gathering this tool's data about the match")
        try:                                         # weather, table, rest days: refresh if older than 3 hours (a few BSD requests)
            ctx = await db.fetchrow("select situation from bsd_context where matchup_id = $1", matchup_id)
            sit = json.loads(ctx["situation"]) if ctx and isinstance(ctx["situation"], str) else (ctx["situation"] if ctx else None)
            fresh = sit and (datetime.now(timezone.utc) - datetime.fromisoformat(sit["fetched_at"])).total_seconds() < 3 * 3600
            if not fresh:
                await bsd_extra.fetch_situation(matchup_id)
        except Exception as exc:                     # BSD off, not linked or a hiccup: the run goes on without it
            logger.info("situation not refreshed for %s: %s", matchup_id, exc)
        try:                                         # the absence list (and so each absentee's season importance): refresh if older than 3 hours (3 BSD requests)
            lk = await db.fetchrow("select news_checked_at from bsd_event_links where matchup_id = $1", matchup_id)
            if lk and (lk["news_checked_at"] is None or (datetime.now(timezone.utc) - lk["news_checked_at"]).total_seconds() > 3 * 3600):
                progress("Refreshing the team news")
                await bsd_service.refresh_news(matchup_id)
        except Exception as exc:
            logger.info("team news not refreshed for %s: %s", matchup_id, exc)
        pack = await build_pack(matchup_id)
        facts = render_facts(pack)
        if len(facts) > FACTS_CAP:                   # keep the notes and sources from being crowded out: the compact form of the facts
            facts = render_facts(pack, compact=True)
        media = local_media.media_for(pack["match"]["league"])
        pref = preferred_domains() + (media["outlets"] if media else [])
        plan = search_plan(pack)

        docs: dict[str, dict] = {}
        errors, warnings, credits = [], [], 0

        def add(found: list[dict]) -> list[dict]:
            new = []
            for r in found:
                if r["url"] in docs or len(docs) >= MAX_DOCS or not relevant(r, pack):
                    continue
                docs[r["url"]] = {**r, "n": len(docs) + 1, "page": None}
                new.append(docs[r["url"]])
            return new

        progress(f"Searching the web ({len(plan)} searches)")
        for q in plan:
            try:
                found = await web_search.client.search(q["q"], topic=q["topic"], time_range=q["time_range"], max_results=4,
                                                       include_domains=q.get("domains"), country=q.get("country"), language=q.get("language"))
            except AiError as exc:
                errors.append(str(exc))
                if any(w in str(exc) for w in ("rejected the key", "cap of", "limit is reached")):
                    break
                continue
            credits += 1
            add(found)
        if not docs:
            raise AiError("no web results could be fetched" + (f" ({errors[0]})" if errors else "") + "; nothing was sent to the AI")

        chosen = rank_for_reading(list(docs.values()), pack, pref)
        read = 0
        if chosen:
            progress(f"Reading the {len(chosen)} most useful articles in full")
            try:
                pages = await web_search.client.extract([d["url"] for d in chosen], f"{pack['match']['home']} {pack['match']['away']} injuries suspensions predicted lineup press conference stakes")
                credits += -(-len(chosen) // 5)
                for pg in pages:
                    if pg["url"] in docs:
                        docs[pg["url"]]["page"] = pg["content"]
                        read += 1
            except AiError as exc:
                errors.append(str(exc))
        ordered = sorted(docs.values(), key=lambda d: (d["page"] is None, d["n"]))      # full pages first

        def waiting(sec):
            progress(step_name[0], f"waiting {sec:.0f} s for the model's per-minute limit")
        step_name = ["Taking notes from the articles"]
        llm.client.on_wait = waiting
        try:
            progress(step_name[0])
            rd = await _chat(READER_SYSTEM, reader_message(pack, ordered, READER_CHARS), max_tokens=1700, temperature=0.2, reasoning="low")
            notes, followups = parse_reader(clean_answer(rd["text"]))
            if rd.get("truncated"):
                warnings.append("the model's notes were cut off at its length limit; some details from the articles may be missing")
            follow_docs: list[dict] = []
            if followups:
                progress(f"Following up: {len(followups)} more search{'es' if len(followups) > 1 else ''}")
                for fq in followups:
                    try:
                        found = await web_search.client.search(fq, topic="news", time_range="week", max_results=3)
                    except AiError as exc:
                        errors.append(str(exc))
                        break
                    credits += 1
                    follow_docs += add(found)
            step_name[0] = "Writing the brief"
            progress(step_name[0])
            out = await _chat(SYNTH_SYSTEM, synth_message(facts, notes, list(docs.values()), follow_docs, SYNTH_CHARS), max_tokens=1500, temperature=0.2, reasoning=settings.groq_reasoning)
            if out.get("truncated") and settings.groq_reasoning != "low":      # cut off (reasoning used the budget): once more with light reasoning
                progress("Writing the brief", "the first attempt was cut off; trying again")
                out = await _chat(SYNTH_SYSTEM, synth_message(facts, notes, list(docs.values()), follow_docs, SYNTH_CHARS), max_tokens=1500, temperature=0.2, reasoning="low")
        finally:
            llm.client.on_wait = None
        answer = clean_answer(out["text"])
        fake = unsupported_stats(answer, facts)
        if fake:
            warnings.append("the answer quotes season statistics that this tool did not supply (" + ", ".join(fake[:6]) + "); treat those figures as unreliable")
        cited = _cited(answer)
        sources = [{"n": d["n"], "title": d["title"], "url": d["url"], "published": d["published"], "cited": d["n"] in cited, "read_in_full": d["page"] is not None}
                   for d in docs.values()]
        usage = {"reader": rd.get("usage"), "writer": out.get("usage")}
        created = await store_brief(matchup_id, out["model"], answer, sources, [q["q"] for q in plan] + followups, usage, notes)
        return {"answer": answer, "notes": notes, "sources": sources, "model": out["model"], "searches_used": credits, "pages_read": read, "followups": followups,
                "search_errors": errors, "warnings": warnings + (["the answer was cut off at the model's length limit"] if out.get("truncated") else []), "usage": usage, "created_at": created or datetime.now(timezone.utc).isoformat(), "stored": created is not None}


# ---- background job: the run takes 1-2 minutes (the model's per-minute token limit makes the second call wait), so the page starts it and polls.
def start_ask(matchup_id: int) -> dict:
    if _job.get("state") == "running":
        raise AiError("an AI question is already running; wait for it to finish")
    if not web_search.client.configured or not llm.client.configured:
        raise AiError("TAVILY_API_KEY and GROQ_API_KEY must both be set on the server")
    _job.clear()
    _job.update(state="running", matchup_id=matchup_id, step="Starting", detail="", started_at=datetime.now(timezone.utc).isoformat())

    def progress(step, detail=""):
        _job["step"], _job["detail"] = step, detail

    async def runner():
        try:
            _job["result"] = await run_ask(matchup_id, progress)
            _job["state"] = "done"
        except AiError as exc:
            _job.update(state="error", error=str(exc))
        except LookupError as exc:
            _job.update(state="error", error=str(exc))
        except Exception:
            logger.exception("Ask AI failed unexpectedly")
            _job.update(state="error", error="unexpected error; see the server log")
    _job["task"] = asyncio.get_running_loop().create_task(runner())
    return {"state": "running"}


def job_status(matchup_id: int) -> dict:
    if _job.get("matchup_id") != matchup_id or _job.get("state") in (None, "idle"):
        return {"state": "idle"}
    return {k: v for k, v in _job.items() if k != "task"}


async def latest(matchup_id: int) -> dict | None:
    r = await db.fetchrow("select created_at, model, answer, sources, usage, notes from ai_briefs where matchup_id = $1 order by created_at desc limit 1", matchup_id)
    if r is None:
        return None
    sources = json.loads(r["sources"]) if isinstance(r["sources"], str) else r["sources"]
    return {"answer": r["answer"], "sources": sources or [], "model": r["model"], "created_at": r["created_at"].isoformat(), "notes": r["notes"]}


async def status() -> dict:
    return {"tavily": {"configured": web_search.client.configured, **await web_search.ledger.snapshot()},
            "groq": {"configured": llm.client.configured, "model": settings.groq_model, **await llm.ledger.snapshot(), "tokens": await llm.token_ledger.snapshot()},
            "ai_ready": web_search.client.configured and llm.client.configured}
