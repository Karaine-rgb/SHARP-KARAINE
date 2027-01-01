"""Why a match is hard to call, from three things only: team news, performances and form.

  - copy the facts into Gemini (or any chat that can search the web) with the question - no API, no key, nothing sent from the server;
  - "Ask AI": the server searches the web for each club's news (Tavily), a free-tier model (Groq) takes notes club by club and writes the
    verdict; each side's last five games are printed by this code from BSD's match data, not written by the model.

No price of any kind goes in: not Pinnacle's, not the handicap, not another market's, and no figure derived from them. The user sees those on
the dashboard already. Betting sentences are also removed from the articles before the model reads them, and from its answer.

Descriptive: it makes no pick and nothing here has been shown to predict results. Retrieval is plain SQL over what the tool already stores."""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import unicodedata
from datetime import datetime, timezone

from app import ai_budget, bsd_extra, bsd_service, bsd_stats, db, llm, local_media, team_research, web_search
from app.ai_budget import AiError
from app.config import settings

logger = logging.getLogger("match_brief")

STYLE = "team-news-form"         # stored with each answer; an answer without it was written when prices were still part of the question


# ------------------------------------------------------------------------------------------ gathering
def _loads(v):
    return json.loads(v) if isinstance(v, str) else v


async def build_pack(matchup_id: int) -> dict:
    """Everything the brief may use: the match, both teams' form and squads, the table and schedule, and the team news. No market data."""
    m = await db.fetchrow("select id, home_team, away_team, league_name, start_time, mjp_round_label from matchups where id = $1", matchup_id)
    if m is None:
        raise LookupError("no such match")
    pack = {"match": {"id": m["id"], "home": m["home_team"], "away": m["away_team"], "league": m["league_name"], "kickoff": m["start_time"], "round": m["mjp_round_label"]},
            "linked": False, "context": None, "news": None}
    try:
        news = await bsd_service.news_panel(matchup_id)
        if news.get("linked"):
            pack["linked"], pack["news"] = True, news
            ctx = await db.fetchrow("select form_home, form_away, situation, research from bsd_context where matchup_id = $1", matchup_id)
            pack["context"] = {k: _loads(ctx[k]) for k in ("form_home", "form_away", "situation", "research")} if ctx else None
    except Exception:           # BSD not set up or a hiccup: the web part still works without it
        logger.exception("BSD part of the pack failed for %s", matchup_id)
    return pack


async def add_performance(pack: dict, progress=lambda step, detail="": None) -> dict:
    """Put the team statistics into the pack: season and recent averages per side, and the expected goals of every game in the form lists. Read from BSD
    (up to about 25 requests the first time, then from memory for hours), never stored in the database; without it the brief goes on as before."""
    if not pack.get("linked"):
        return pack
    progress("Reading both teams' performance statistics")
    try:
        pack["performance"] = await bsd_stats.performance(pack["match"]["id"])
    except Exception as exc:
        logger.info("no performance statistics for %s: %s", pack["match"]["id"], exc)
    games = [e for side in ("home", "away") for part in _entries(pack, side) for e in part if e.get("event_id")]
    gate = asyncio.Semaphore(5)

    async def read(event_id):
        async with gate:
            try:
                return event_id, await bsd_stats.game_xg(event_id)
            except Exception as exc:
                logger.info("no xG for event %s: %s", event_id, exc)
                return event_id, None
    found = dict(await asyncio.gather(*(read(i) for i in dict.fromkeys(e["event_id"] for e in games))))
    for e in games:
        x = found.get(e["event_id"])
        if x:
            e["xg"], e["xg_estimated"] = ([x["home"], x["away"]] if e["home"] else [x["away"], x["home"]]), x["estimated"]
    return pack


def _without_ids(research: dict) -> bool:
    """Form lists stored before the games carried their BSD id: read again, or their expected goals cannot be looked up."""
    return any("event_id" not in e for f in (research.get("form") or {}).values() for part in f.values() for e in part)


async def ensure_fresh(matchup_id: int, progress=lambda step, detail="": None) -> None:
    """Bring the BSD side up to date before it is used: table and schedule and the absence list if older than 3 hours, the last-five detail if
    missing or older than 12. Without BSD, a link or requests left, the run goes on with what is stored."""
    age = lambda t: (datetime.now(timezone.utc) - t).total_seconds() / 3600.0
    ctx = {}
    try:
        row = await db.fetchrow("select situation, research from bsd_context where matchup_id = $1", matchup_id)
        ctx = {k: _loads(row[k]) for k in ("situation", "research")} if row else {}
    except Exception as exc:
        logger.info("stored context unreadable for %s: %s", matchup_id, exc)
    for key, hours, fetch, label in (("situation", 3, bsd_extra.fetch_situation, "Checking the table and schedule"),
                                     ("research", 12, bsd_extra.fetch_research, "Reading each side's last five games")):
        try:
            have = ctx.get(key)
            if not have or age(datetime.fromisoformat(have["fetched_at"])) > hours or (key == "research" and _without_ids(have)):
                progress(label)
                await fetch(matchup_id)
        except Exception as exc:
            logger.info("%s not refreshed for %s: %s", key, matchup_id, exc)
    try:
        lk = await db.fetchrow("select news_checked_at from bsd_event_links where matchup_id = $1", matchup_id)
        if lk and (lk["news_checked_at"] is None or age(lk["news_checked_at"]) > 3):
            progress("Refreshing the team news")
            await bsd_service.refresh_news(matchup_id)
    except Exception as exc:
        logger.info("team news not refreshed for %s: %s", matchup_id, exc)


# ------------------------------------------------------------------------------------------ rendering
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
    """The table, rest days and nearby games of both sides, and who coaches them (all parts optional)."""
    if not sit:
        return []
    L = []
    bits = [b for b in (sit.get("round"), "local derby" if sit.get("derby") else None, "neutral ground" if sit.get("neutral") else None) if b]
    if bits:
        L.append("OCCASION: " + " | ".join(bits))
    co = sit.get("coaches") or {}
    names = [f"{nm}: {c['name']}" + (f" (usually {c['formation']})" if c.get("formation") else "") for nm, c in ((home, co.get("home")), (away, co.get("away"))) if c and c.get("name")]
    if names:
        L.append("COACHES: " + "; ".join(names))
    t = sit.get("table")
    if t:
        for nm, r in ((home, t.get("home")), (away, t.get("away"))):
            if r and r.get("position"):
                L.append(f"TABLE {nm}: position {r['position']}, {r['points']} pts from {r['played']}, goal difference {r['gd']:+d}"
                         + (f", in the {r['zone']} places" if r.get("zone") else ""))
    sch = sit.get("schedule") or {}
    for nm, key in ((home, "home"), (away, "away")):
        sc = sch.get(key) or {}
        if sc.get("last") or sc.get("next"):
            rest = f" ({-sc['last'][-1]['days']:.1f} days of rest before this match)" if sc.get("last") else ""
            L.append(f"SCHEDULE {nm}{rest}: last game: " + (_fixture_text(sc["last"][-1]) if sc.get("last") else "-") + " | next: " + ("; ".join(f"{_fixture_text(f)} in {f['days']:.0f} d" for f in sc.get("next", [])) or "-"))
    return L


def _entries(pack: dict, side: str) -> tuple[list[dict], list[dict]]:
    f = ((((pack.get("context") or {}).get("research") or {}).get("form") or {}).get(side)) or {}
    return f.get("overall") or [], f.get("venue") or []


def _pattern(entries: list[dict]) -> str:
    return "; ".join(x for x in (team_research.form_pattern(entries), team_research.xg_pattern(entries)) if x)


def _performance_lines(pack: dict, compact: bool) -> list[str]:
    """How each side has been playing, in numbers: season xG, this venue, the last ten, and against teams above and below it."""
    L, m = [], pack["match"]
    nth = team_research._ordinal
    for side in ("home", "away"):
        p = (pack.get("performance") or {}).get(side)
        if not p:
            continue
        rows, s = [], p["season"]
        if s:
            place = lambda r, what: f" ({nth(r[0])} {what} of {r[1]})" if r else ""
            rows.append(f"season: created {s['xgf']:.1f} xG{place(s['created'], 'most')} and allowed {s['xga']:.1f}{place(s['allowed'], 'fewest')}"
                        + (f" in {s['played']} games" if s["xg_games"] == s["played"] else f" (xG known for {s['xg_games']} of {s['played']} games)")
                        + f"; scored {s['gf']}, conceded {s['ga']}")
            if s["xg_games"] == s["played"]:
                more = lambda d, a, b: f"{abs(d):.1f} {a if d > 0 else b}"
                rows[-1] += f" = {more(s['gf'] - s['xgf'], 'more', 'fewer')} scored and {more(s['ga'] - s['xga'], 'more', 'fewer')} conceded than the xG"

        def block(label, b):
            bits = [f"goals {b['gf']:.2f} for, {b['ga']:.2f} against"]
            for key, text in (("xg", "xG created {:.2f}"), ("shots", "{:.1f} shots"), ("on_target", "{:.1f} on target"), ("big_chances", "{:.1f} big chances"), ("possession", "{:.0f}% possession")):
                if b[key] is not None:
                    bits.append(text.format(b[key]))
            return f"{label}, last {b['matches']}, a game: " + ", ".join(bits)
        if p["venue"] and p["venue"]["matches"]:
            rows.append(block("at home" if side == "home" else "away", p["venue"]))
        if not compact and p["overall"] and p["overall"]["matches"]:
            rows.append(block("all", p["overall"]))
        split = [f"{label} ({b['matches']} game{'s' if b['matches'] > 1 else ''}) {b['ppg']:.2f} points a game, goals {b['gf']:.2f} for, {b['ga']:.2f} against" + (f", xG created {b['xg']:.2f}" if b["xg"] is not None else "")
                 for label, b in (("against teams above it in the table", p["vs_stronger"]), ("against teams below it", p["vs_weaker"])) if b and b["matches"] and b["ppg"] is not None]
        if len(split) == 2:                       # with only one kind of opponent the split repeats the averages
            rows.append("; ".join(split))
        elif split:
            rows.append(f"all its recent opponents are {'above' if p['vs_stronger']['matches'] else 'below'} it in the table")
        if p["rating"]:
            a, b = p["rating"]["attack"], p["rating"]["defence"]
            rows.append(f"BSD strength ratings: attack {nth(a[0])} best, defence {nth(b[0])} best of {a[1]}")
        if rows:
            L.append(f"PERFORMANCE {m[side]} (league games{', xG estimated by BSD' if p['estimated'] else ''}):")
            L.extend("  " + r for r in rows)
    return L


def _against(gf: float, xg: float) -> int:
    """Goals set against expected goals over a season: 1 clearly more, -1 clearly fewer, 0 about as many."""
    gap = max(3.0, 0.12 * xg)
    return 1 if gf - xg >= gap else -1 if xg - gf >= gap else 0


def _venue_level(p: dict | None) -> int | None:
    """xG created a game at the venue of this match against all recent league games: 1 more, -1 less, 0 about the same. None without the figures."""
    v, o = (p or {}).get("venue"), (p or {}).get("overall")
    if not v or not o or v["matches"] < 3 or v["xg"] is None or not o["xg"]:
        return None
    ratio = v["xg"] / o["xg"]
    return 0 if 0.85 < ratio < 1.15 else 1 if ratio > 1 else -1


def _full_xg(p: dict | None) -> dict | None:
    """The season figures when xG covers every game played (otherwise goals and xG are not about the same games)."""
    s = (p or {}).get("season")
    return s if s and s["xg_games"] == s["played"] else None


def _relevant_split(pack: dict, side: str) -> tuple[str, dict] | None:
    """The team's record against the kind of side it meets now: teams above it, or below it, in the table. Needs one league and three games."""
    perf = pack.get("performance") or {}
    me, opp = ((perf.get(x) or {}).get("season") for x in (side, "away" if side == "home" else "home"))
    if not me or not opp or me["league_id"] != opp["league_id"] or not me.get("position") or not opp.get("position") or me["position"] == opp["position"]:
        return None
    above = opp["position"] < me["position"]
    s = perf[side]["vs_stronger" if above else "vs_weaker"]
    return ("above" if above else "below", s) if s and s["matches"] >= 3 and s["ppg"] is not None else None


def _reading_lines(pack: dict) -> list[str]:
    """The performance statistics put into words by this code. The verdict model gets these and not the table of numbers: given the numbers, a live run
    compared a per-game figure with a five-game total and called a side efficient that scores fewer goals than its chances are worth."""
    L, m, nth = [], pack["match"], team_research._ordinal
    for side in ("home", "away"):
        p = (pack.get("performance") or {}).get(side)
        if not p:
            continue
        bits, s = [], _full_xg(p)
        if s:
            bits.append(f"this season it has scored {s['gf']} goals from chances worth {s['xgf']:.1f} xG, " + {1: "MORE than its chances were worth", 0: "about what its chances were worth", -1: "FEWER than its chances were worth"}[_against(s["gf"], s["xgf"])])
            bits.append(f"it has conceded {s['ga']} from chances worth {s['xga']:.1f} xG, " + {1: "MORE than the chances it allowed were worth", 0: "about what the chances it allowed were worth", -1: "FEWER than the chances it allowed were worth"}[_against(s["ga"], s["xga"])])
            if s["created"] and s["allowed"]:
                bits.append(f"among the {s['created'][1]} teams of its league it ranks {nth(s['created'][0])} for chances created (1st = most) and {nth(s['allowed'][0])} for chances allowed (1st = fewest)")
        v, o, where = p["venue"], p["overall"], "at home" if side == "home" else "away"
        level = _venue_level(p)
        if level is not None:
            bits.append(f"{where} it creates {v['xg']:.2f} xG a game, " + ("about the same as", "more than", "less than")[level] + f" its average of {o['xg']:.2f} in all its last {o['matches']} league games")
        r = _relevant_split(pack, side)
        if r:
            bits.append(f"today's opponent is {r[0]} it in the table, and against such teams it took {r[1]['ppg']:.2f} points a game in its last {r[1]['matches']}")
        if bits:
            L.append(f"PERFORMANCE of {m[side]}{' (xG estimated by BSD)' if p['estimated'] else ''}: " + "; ".join(bits) + ".")
    return L


def performance_points(pack: dict) -> list[str]:
    """What the statistics say against the obvious result, each with the outcome it keeps alive. Worked out by this code so that the direction is right;
    when one side is ahead on every record, only the points that speak against that side are listed."""
    m, perf, out = pack["match"], pack.get("performance") or {}, []
    for side, other in (("home", "away"), ("away", "home")):
        p, me, opp = perf.get(side) or {}, m[side], m[other]
        s, mine, theirs = _full_xg(p), f"draw / {side} win", f"draw / {other} win"
        if s:
            a, d = _against(s["gf"], s["xgf"]), _against(s["ga"], s["xga"])
            if a > 0:
                out.append((other, f"{me} has scored {s['gf']} goals from chances worth only {s['xgf']:.1f} xG: finishing that good may not last, so goals may come harder", theirs))
            elif a < 0:
                out.append((side, f"{me} has scored only {s['gf']} goals from chances worth {s['xgf']:.1f} xG: it creates more than its results show", mine))
            if d < 0:
                out.append((other, f"{me} has conceded only {s['ga']} goals although the chances it allowed were worth {s['xga']:.1f} xG: its defence gives {opp} more than the goals-against column suggests", theirs))
            elif d > 0 and s["allowed"] and s["allowed"][0] * 2 <= s["allowed"][1]:          # only for a side that does not allow many chances
                out.append((side, f"{me} has conceded {s['ga']} goals from chances worth only {s['xga']:.1f} xG: it allows fewer chances than its goals-against column suggests", mine))
        r = _relevant_split(pack, side)
        if r and r[0] == "above" and r[1]["ppg"] >= 1.2:
            out.append((side, f"{me} holds its own against teams above it in the table: {r[1]['ppg']:.2f} points a game in the last {r[1]['matches']}", mine))
        elif r and r[0] == "below" and r[1]["ppg"] < 1.5:
            out.append((other, f"{me} drops points against teams below it in the table: {r[1]['ppg']:.2f} points a game in the last {r[1]['matches']}", theirs))
        v, o = p.get("venue"), p.get("overall")
        if v and o and v["matches"] >= 3 and v["xg"] is not None and o["xg"] and v["xg"] / o["xg"] <= 0.8:
            out.append((other, f"{me} creates less {'at home' if side == 'home' else 'away'} ({v['xg']:.2f} xG a game) than in its last {o['matches']} league games overall ({o['xg']:.2f})", theirs))
        games = list({(e["date"], e["opponent"]): e for part in _entries(pack, side) for e in part if e.get("xg")}.values())
        gap = lambda e: e["xg"][0] - e["xg"][1]
        unlucky = [e for e in games if e["result"] != "W" and gap(e) >= 0.5]
        lucky = [e for e in games if e["result"] != "L" and gap(e) <= -0.5]
        show = lambda es: ", ".join(f"{e['score']} v {e['opponent']}" for e in sorted(es, key=lambda e: e["date"], reverse=True)[:3])
        if len(unlucky) >= 2 and len(unlucky) > len(lucky):
            out.append((side, f"{me} had clearly the better chances in games it did not win lately ({show(unlucky)})", mine))
        elif len(lucky) >= 2 and len(lucky) > len(unlucky):
            out.append((other, f"{me} took points lately from games in which the opponent had clearly the better chances ({show(lucky)})", theirs))
    ahead = next((x for x in ("home", "away") if f" {m[x]} is ahead " in form_balance(pack)), None)
    return [f"{text} -> keeps the {alive} alive" for helps, text, alive in out if helps != ahead][:5]


def performance_section(pack: dict) -> str:
    """The statistics in words, shown under the verdict. Written by this code, so it is right even where the model misreads them."""
    lines = [re.sub(r"^PERFORMANCE of (.+?): ", r"**\1**: ", x).replace("MORE", "more").replace("FEWER", "fewer") for x in _reading_lines(pack)]
    if not lines:
        return ""
    pts = [x.replace(" -> keeps", ". Keeps") + "." for x in performance_points(pack)]
    return "\n".join(["### Results against chances", "From BSD's match statistics; not written by the AI. Expected goals (xG) is what the chances were worth. It describes how the teams have played and is not shown to predict this match.",
                      *("- " + x for x in lines)] + (["#### What the statistics leave open", *("- " + x for x in pts)] if pts else []))


def _form_lines(pack: dict, compact: bool) -> list[str]:
    """Each side's last five overall and last five at the relevant venue: the run counted up, then every game."""
    m, ctx, L = pack["match"], pack.get("context") or {}, []
    for side, name in (("home", m["home"]), ("away", m["away"])):
        ov, ve = _entries(pack, side)
        if ov:
            L.append(f"FORM {name}, last {len(ov)} in all competitions, oldest first: {team_research.form_summary(ov)}. {_pattern(ov)}")
            if not compact:
                L.extend("  " + team_research.game_line(e).replace("**", "") for e in ov)
        if ve:
            L.append(f"{'HOME' if side == 'home' else 'AWAY'} FORM {name}, last {len(ve)} {side} games: {team_research.form_summary(ve)}. {_pattern(ve)}")
            if not compact:
                seen = {(e["date"], e["opponent"]) for e in ov}
                L.extend("  " + team_research.game_line(e).replace("**", "") for e in ve if (e["date"], e["opponent"]) not in seen)
        if not ov and not ve:
            line = _form_line(name, ctx.get(f"form_{side}"))
            L.append(f"FORM {line} (no game-by-game detail stored)" if line else f"FORM {name}: not available in this tool")
    return L


def form_section(pack: dict) -> str:
    """Both sides' last five games as shown under the verdict. Written by this code from BSD's match data; the model never touches it."""
    m, out = pack["match"], []
    for side, name in (("home", m["home"]), ("away", m["away"])):
        ov, ve = _entries(pack, side)
        if not ov and not ve:
            continue
        for label, part in (("last {n} games, all competitions", ov), (f"last {{n}} {side} games", ve)):
            if part:
                out.append(f"#### {name}: {label.format(n=len(part))}")
                out.append(f"{team_research.form_summary(part)}. {_pattern(part)}.")
                out.extend("- " + team_research.game_line(e) for e in reversed(part))              # newest first for reading
    if not out:
        return ""
    return "\n".join(["### Form, game by game", "From BSD's match data, newest first; this part is not written by the AI. Stronger / weaker compares the opponent's rating with this team's; ratings and positions are today's, not those on the day."] + out)


def _tokens(name: str) -> frozenset:
    return frozenset(t for t in re.split(r"[^\w]+", _plain(name)) if len(t) > 1)


def club_players(pack: dict, side: str) -> list[str]:
    """Every player this tool knows to be at the club: the squad with season stats, the listed absentees and the lineup."""
    n = pack.get("news") or {}
    squad = ((((pack.get("context") or {}).get("research") or {}).get("squads")) or {}).get(side) or []
    xi = ((n.get("lineups") or {}).get(side) or {}).get("starters") or []
    return list(dict.fromkeys(p["name"] for p in [*squad, *((n.get("absences") or {}).get(side) or []), *xi] if p.get("name")))


def _doc_text(d: dict) -> str:
    """An article's words for name matching. Extracted tables can run words together ("OutAndreas ChristensenMuscle"), so a split copy is added."""
    raw = f"{d['title']} {d.get('page') or ''} {d['content']}"
    return _plain(raw + " " + re.sub(r"(?<=[^\W\d_])(?=[A-ZÀ-Ý][a-zà-ÿ])", " ", raw))


def coach_of(pack: dict, side: str) -> str | None:
    return ((((((pack.get("context") or {}).get("situation") or {}).get("coaches")) or {}).get(side)) or {}).get("name")


def looks_old(d: dict, squad: list[str], coach: str | None = None) -> bool:
    """A full article about a club that names fewer than two of its current players and not its current coach is an old one with a new date (some sites
    re-date their archive), or not about this team. A press-conference page names few players but does name the coach, so it stays.
    Judged only where the squad is known and the text is in the Latin alphabet."""
    body = d.get("page") or ""
    letters = [c for c in body if c.isalpha()]
    if len(squad) < 15 or len(body) < 600 or sum(1 for c in letters if c < "\u0250") < 0.8 * len(letters):
        return False
    text = _doc_text({"title": d["title"], "page": body, "content": ""})
    if any(re.search(rf"\b{re.escape(w)}\b", text) for w in _tokens(coach or "") if len(w) >= 5):      # any part: BSD may give the full legal name
        return False
    surnames = {_plain(p).split()[-1] for p in squad if _plain(p).split() and len(_plain(p).split()[-1]) >= 4}
    return sum(1 for x in surnames if re.search(rf"\b{re.escape(x)}\b", text)) < 2


def corroboration(name: str, docs: list[dict], others: list[str] = ()) -> str:
    """Which articles name this player (a mention, not proof of what they say). A surname shared with another known player needs the full name."""
    words = _plain(name).split()
    if not words:
        return ""
    last = words[-1]
    shared = len(last) < 4 or any(last in _tokens(o) for o in others if _plain(o) != _plain(name))
    want = " ".join(words) if shared else last
    hits = [d["n"] for d in docs if re.search(rf"\b{re.escape(want)}\b", _doc_text(d))]
    return "named in " + "".join(f"[{n}]" for n in hits[:4]) if hits else "not named in any article found"


def _subject(line: str) -> frozenset:
    """The player a bullet is about: what stands before its first dash, colon or bracket."""
    text = re.sub(r"^\s*(?:[-*•]|\d+[.)])\s*", "", line).replace("*", "")
    return _tokens(re.split(r"\s[-–—‑]\s|[:(\[,]", text, maxsplit=1)[0])


def drop_wrong_club(text: str, pack: dict, side: str) -> tuple[str, list[str]]:
    """Remove bullets about a player whom the squad data puts at the OTHER club (articles about a match name both teams, and the model mixes them up)."""
    own = [_tokens(p) for p in club_players(pack, side)]
    other = [_tokens(p) for p in club_players(pack, "away" if side == "home" else "home")]
    keep, dropped = [], []
    for line in text.split("\n"):
        who = _subject(line) if re.match(r"\s*(?:[-*•]|\d+[.)])\s", line) else frozenset()
        if who and any(who <= o for o in other) and not any(who <= o for o in own):
            dropped.append(line.strip())
        else:
            keep.append(line)
    return "\n".join(keep), dropped


def check_bullets(block: str, pack: dict, side: str, docs: list[dict]) -> tuple[str, list[str]]:
    """The team-news bullets of one club against what is known. A player who is not in the club's current squad data, or an absence that is neither on BSD's
    list nor cited to an article, is taken out; a listed player's bullet without a citation gets the articles that name him."""
    names = club_players(pack, side)
    listed = [a["name"] for a in (((pack.get("news") or {}).get("absences") or {}).get(side) or []) if a.get("name")]
    known = club_players(pack, "home") + club_players(pack, "away")
    keep, dropped = [], []
    for line in block.split("\n"):
        who = _subject(line) if re.match(r"\s*[-*•]\s", line) and re.search(r"\s[-–—‑]\s|[:(\[]", line) else frozenset()
        if not who or len(who) > 4 or who & {"no", "none", "other", "others", "all", "not", "rest"}:
            keep.append(line)
            continue
        on_list = next((n for n in listed if who <= _tokens(n) or _tokens(n) <= who), None)
        cited = re.search(r"\[\d{1,2}\]", line)
        if len(names) >= 15 and not any(who <= _tokens(n) or _tokens(n) <= who for n in names):
            dropped.append(f"{line.strip()} (not in the club's current squad data)")
        elif not on_list and not cited:
            dropped.append(f"{line.strip()} (not on BSD's list and no article given)")
        else:
            if on_list and not cited:
                seen = re.findall(r"\[\d+\]", corroboration(on_list, docs, known))
                line = line.rstrip() + (" Named in " + "".join(seen) if seen else "")
            elif not on_list and re.search(r"\b(?:out|doubt|doubtful|injured|suspended|ruled out)\b", _plain(line)):
                line = line.rstrip() + " Not on BSD's list: check the source."
            keep.append(line)
    return "\n".join(keep), dropped


def fix_team_sections(answer: str, pack: dict, docs: list[dict] | None = None) -> tuple[str, list[str]]:
    """Clean each '**Team news: X**' part of the answer: `drop_wrong_club`, then (with `docs`) `check_bullets`."""
    m, out, dropped = pack["match"], [], []
    for block in re.split(r"(?m)^(?=\s*(?:#+\s*)?\*\*)", answer):
        head = _plain(block.split("\n", 1)[0])
        if "team news" in head:
            side = "home" if _plain(m["home"]) in head else "away" if _plain(m["away"]) in head else None
            if side:
                block, gone = drop_wrong_club(block, pack, side)
                dropped += gone
                if docs is not None:
                    block, gone = check_bullets(block, pack, side, docs)
                    dropped += gone
        out.append(block)
    return "".join(out), dropped


WORD_NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}


def false_margin_claims(answer: str, pack: dict) -> list[str]:
    """'Both defeats came by a single goal' and the like, checked against the game lists (a live run repeated such a claim although one defeat was 1-3)."""
    bad = []
    for line in answer.split("\n"):
        for clause in re.split(r"(?<=[.;])\s+", line):
            start = 0
            for hit in re.finditer(r"\b(?:single|one)[\s\-‑]goal", clause, re.I):
                before = clause[max(start, hit.start() - 70): hit.start()].lower()
                start = hit.end()
                kinds = re.findall(r"\b(?:wins?|won|victor\w+|defeats?|loss(?:es)?|lost|losses)\b", before)
                if not kinds or not re.search(r"\b(?:both|all|each|every)\b", before):
                    continue
                res = "W" if kinds[-1].startswith(("w", "v")) else "L"
                named = [x for x in ("home", "away") if names_team(clause, pack["match"][x])] or [x for x in ("home", "away") if names_team(line, pack["match"][x])]
                lists = [[e for e in part if e["result"] == res] for x in (named or ["home", "away"]) for part in _entries(pack, x)]
                by_one = lambda e: abs(int(e["score"].split("-")[0]) - int(e["score"].split("-")[1])) == 1
                if any(lists) and not any(p and all(map(by_one, p)) for p in lists):
                    word = "wins" if res == "W" else "defeats"
                    bad.append(f"not all of those {word} were by one goal ({', '.join(dict.fromkeys(e['score'] + ' v ' + e['opponent'] for p in lists for e in p))})")
            # "three of their last five home wins were by a single goal": the number against the lists
            c = re.search(r"\b(one|two|three|four|five|[1-5]) of (?:[^,;.]{0,30}?)\b(?:last|past) (?:five|5)\b[^,;.]{0,40}?\b(?:single|one)[\s\-‑]goal", clause, re.I)
            if c:
                said = WORD_NUMBERS.get(c[1].lower()) or int(c[1])
                named = [x for x in ("home", "away") if names_team(clause, pack["match"][x])] or [x for x in ("home", "away") if names_team(line, pack["match"][x])] or ["home", "away"]
                lists = [part for x in named for part in _entries(pack, x) if part]
                diffs = [[int(e["score"].split("-")[0]) - int(e["score"].split("-")[1]) for e in part] for part in lists]
                right = {n for d in diffs for n in (d.count(1), d.count(-1), d.count(1) + d.count(-1))}
                if diffs and said not in right:
                    bad.append(f"'{c[0]}' does not match the game lists")
            # "2 defeats by a single goal" ("two of their three defeats by ..." counts something else)
            for c in re.finditer(r"\b(one|two|three|four|five|[1-5]) (?:narrow )?(wins?|victor\w+|defeats?|loss(?:es)?) by (?:just |only )?(?:a )?(?:single|one)[\s\-‑]goal", clause, re.I):
                if re.search(r"\bof\b[^,;.]{0,12}$", clause[: c.start()], re.I):
                    continue
                sign = 1 if c[2].lower().startswith(("w", "v")) else -1
                named = [x for x in ("home", "away") if names_team(clause, pack["match"][x])] or [x for x in ("home", "away") if names_team(line, pack["match"][x])] or ["home", "away"]
                lists = [part for x in named for part in _entries(pack, x) if part]
                right = {sum(1 for e in part if int(e["score"].split("-")[0]) - int(e["score"].split("-")[1]) == sign) for part in lists}
                if lists and (WORD_NUMBERS.get(c[1].lower()) or int(c[1])) not in right:
                    bad.append(f"'{c[0]}' does not match the game lists")
    return list(dict.fromkeys(bad))


def unsupported_shares(answer: str, known: str) -> list[str]:
    """Percentages and 'x goals, y assists' totals that none of the sources contain (the model likes to add players together, and gets it wrong)."""
    squash = lambda t: re.sub(r"[\s\u202f\u00a0]+", " ", t)
    a, k = squash(answer), squash(known)
    pct = lambda t: set(re.findall(r"(\d+(?:\.\d+)?) ?%", t))
    ga = lambda t: set(re.findall(r"(\d+) goals?(?:,| \+| and|,? plus) (\d+) assists?", t))
    return sorted(f"{x}%" for x in pct(a) - pct(k)) + sorted(f"{g} goals + {s} assists" for g, s in ga(a) - ga(k))


def drop_labels(text: str) -> str:
    """The names of the FACTS lines, when the model cites them like a source."""
    text = re.sub(r" ?[\[(](?:see )?(?:WHAT WEIGHS ON EACH TEAM|WHAT MAKES IT A TOUGH CALL|RECORDS COMPARED|POINTS FROM THE STATISTICS|ON BALANCE|PERFORMANCE)[\])]", "", text)
    return re.sub(r"(?<=[\w)\]%*])[ \u00a0\u2009\u202f]+(?=[.,;](?:\s|$))", "", text)


def tidy_emphasis(text: str) -> str:
    """The capitals copied from the facts go back to small letters, and a line with an unpaired ** loses its last one (it would show as asterisks)."""
    lines = re.sub(r"\b(MORE|FEWER|ABOUT)\b", lambda x: x[1].lower(), text).split("\n")
    return "\n".join("".join(x.rsplit("**", 1)) if x.count("**") % 2 else x for x in lines)


SUPERLATIVE = re.compile(r"\b(?:highest|lowest|best|worst|most|fewest|strongest|weakest)\b(?: \w+){0,2} (?:of any|of all|in the (?:league|division|competition)|among (?:all|the league))\b[^.;,]{0,20}", re.I)


def wrong_comparisons(answer: str, pack: dict, known: str) -> list[str]:
    """Claims about the statistics that live runs got wrong: who leads on xG, more or fewer goals than the chances were worth, over- or under-performing,
    the venue against the average, and 'the highest of any team' found in no source."""
    m, bad = pack["match"], []
    s = {x: ((pack.get("performance") or {}).get(x) or {}).get("season") for x in ("home", "away")}
    if all(s.values()) and s["home"]["league_id"] == s["away"]["league_id"]:
        diff = {x: (s[x]["xgf"] - s[x]["xga"]) / s[x]["xg_games"] for x in s}
        for clause in re.split(r"(?<=[.;])\s+|,? (?:but|while|whereas|yet|although)\b", answer):
            named = [x for x in ("home", "away") if names_team(clause, m[x])]
            if len(named) == 1 and re.search(r"\b(?:leads?|leading|ahead|superior)\b", clause, re.I) and re.search(r"\bxG\b(?! (?:created|allowed|for|against))|expected[ -]goals?", clause, re.I):
                other = "away" if named[0] == "home" else "home"
                if diff[named[0]] < diff[other]:
                    bad.append(f"{m[other]}, not {m[named[0]]}, is ahead on xG this season")
    # "they concede fewer than the xG they allow", against the season's goals and xG
    for line in answer.split("\n"):
        for clause in re.split(r"(?<=[.;])\s+|,? (?:but|while|whereas|yet|although)\b", line.replace("*", "")):
            named = [x for x in ("home", "away") if names_team(clause, m[x])] or [x for x in ("home", "away") if names_team(line, m[x])]
            p = _full_xg((pack.get("performance") or {}).get(named[0])) if len(named) == 1 else None
            for c in re.finditer(r"\b(conced|scor)\w*\b(?:(?! and )[^.;,]){0,25}?\b(more|fewer|less)\b(?: goals)? than\b[^.;,]{0,40}?\b(?:xG|chances|expected)\b", clause, re.I) if p else ():
                scored = c[1].lower() == "scor"
                true = _against(p["gf"], p["xgf"]) if scored else _against(p["ga"], p["xga"])
                if true != (1 if c[2].lower() == "more" else -1):
                    bad.append(f"{m[named[0]]} {'scores' if scored else 'concedes'} {('about as many goals as', 'more than', 'fewer than')[true]} the chances were worth this season")
            # "they have over-performed (17 goals from 23.1 xG)"; over-performing in defence means conceding fewer
            for c in re.finditer(r"\b(over|under)[-\u2010\u2011 ]?(?:perform|deliver)\w*", clause, re.I) if p else ():
                defence = re.search(r"\bconced|\bdefen[cs]", clause, re.I)
                if not defence and not re.search(r"\bgoals?\b|\bscor|\battack|\bfinish|\bxG\b", clause, re.I):
                    continue
                true = _against(p["ga"], p["xga"]) if defence else _against(p["gf"], p["xgf"])
                if true != (1 if c[1].lower() == "over" else -1) * (-1 if defence else 1):
                    bad.append(f"{m[named[0]]} {'concedes' if defence else 'scores'} {('about as many goals as', 'more goals than', 'fewer goals than')[true]} the chances were worth this season, so '{c[0]}' is wrong")
            # "1.11 xG per away game, about their average"
            side = (pack.get("performance") or {}).get(named[0]) if len(named) == 1 else None
            level = _venue_level(side)
            if level is not None:
                c = re.search(rf"\b{side['venue']['xg']:.2f}\b(?P<gap>[^.;]{{0,45}}?)\b(?:(?P<low>below|less than|lower than|under)|(?P<high>above|more than|higher than)|(?P<same>about|mirrors?|matches|similar to|in line with|same as))\b[^.;,\d]{{0,30}}\baverage", clause, re.I)
                said = None if not c else -1 if c["low"] else 1 if c["high"] else 0
                if said is not None and said != level:
                    bad.append(f"{m[named[0]]} creates {('about the same xG', 'more xG', 'less xG')[level]} {'at home' if named[0] == 'home' else 'away'} {('as', 'than', 'than')[level]} its average")
    # "xG created (+0.57) versus allowed (-0.01)": two teams' differences read as one team's two figures
    if re.search(r"(?<!minus )(?<!minus[-‑])\ballowed\b[ (]{1,3}[-−‑–]0?\.?\d", answer, re.I):
        bad.append("the xG differences are one number for each team (created minus allowed), not one team's created and allowed")
    bad += [f"'{x.group(0).strip()}' is in none of the sources" for x in SUPERLATIVE.finditer(answer) if x.group(0).strip().lower() not in known.lower()]
    return list(dict.fromkeys(bad))


def unsupported_decimals(answer: str, known: str) -> list[str]:
    """Decimals (xG, averages) that none of the sources contain, also not after rounding: made up, or worked out by the model."""
    num = r"(?<![\d.,])(\d{1,3}\.\d{1,3})(?![\d]|\.\d)"
    have = {float(x) for x in re.findall(num, known)}
    bad = []
    for x in re.findall(num, re.sub(r"rating\s*(?:of\s*)?\d\.\d{1,2}", "", answer, flags=re.I)):          # ratings have their own check
        half = 0.5 * 10 ** -len(x.split(".")[1])
        if not any(abs(float(x) - h) <= half + 1e-9 for h in have):
            bad.append(x)
    return sorted(set(bad))


def backwards_reasons(answer: str, pack: dict) -> list[str]:
    """Reasons built on one side's absentee that claim it keeps that same side's win alive: the logic is the wrong way round."""
    n = (pack.get("news") or {}).get("absences") or {}
    names = {side: [a["name"] for a in n.get(side) or [] if a.get("name")] for side in ("home", "away")}
    bad = []
    for line in answer.split("\n"):
        if not re.match(r"\s*\d+[.)]\s", line):
            continue
        words = _tokens(line)
        out = {side: [x for x in names[side] if _tokens(x) <= words] for side in names}
        ends = _plain(line)[-90:]
        for side, other in (("home", "away"), ("away", "home")):
            if out[side] and not out[other] and f"{side} win" in ends.replace("-", " ").replace("‑", " ") and f"{other} win" not in ends.replace("-", " ").replace("‑", " "):
                bad.append(f"the absence of {out[side][0]} weakens {pack['match'][side]}, so it cannot be what keeps the {side} win alive")
    return bad


def _record_rows(pack: dict) -> list[tuple]:
    """The measures on which both sides' records can be compared: (name, home value, away value, format); higher is better."""
    m, rows = pack["match"], []
    t = (((pack.get("context") or {}).get("situation") or {}).get("table")) or {}
    ppg = [(t.get(x) or {}).get("points") / t[x]["played"] if (t.get(x) or {}).get("played") and (t.get(x) or {}).get("points") is not None else None for x in ("home", "away")]
    if None not in ppg:
        rows.append(("league points a game", *ppg, "{:.2f}"))
    (ho, hv), (ao, av) = _entries(pack, "home"), _entries(pack, "away")
    if len(ho) == len(ao) == 5:
        rows.append(("points from the last five", team_research.points(ho), team_research.points(ao), "{}"))
    if len(hv) == len(av) == 5:
        rows.append((f"points from {m['home']}'s last five at home against {m['away']}'s last five away", team_research.points(hv), team_research.points(av), "{}"))
    seasons = [((pack.get("performance") or {}).get(x) or {}).get("season") for x in ("home", "away")]
    if all(seasons) and seasons[0]["league_id"] == seasons[1]["league_id"]:
        rows.append(("xG created minus allowed a game this season", *((s["xgf"] - s["xga"]) / s["xg_games"] for s in seasons), "{:+.2f}"))
    return rows


def form_balance(pack: dict) -> str:
    """Who is ahead on results alone, measure by measure, so that the verdict cannot invent doubt the record does not show."""
    m, rows = pack["match"], _record_rows(pack)
    if not rows:
        return ""
    lead = {m["home"]: sum(1 for r in rows if r[1] > r[2]), m["away"]: sum(1 for r in rows if r[2] > r[1])}
    text = "; ".join(f"{r[0]} {r[3].format(r[1])} v {r[3].format(r[2])} ({m['home'] + ' ahead' if r[1] > r[2] else m['away'] + ' ahead' if r[2] > r[1] else 'level'})" for r in rows)
    best = max(lead, key=lead.get)
    others = sum(v for k, v in lead.items() if k != best)
    if lead[best] == len(rows):
        verdict = f"{best} is ahead on every measure"
    elif not lead[best]:
        verdict = "level on every measure"
    elif not others:
        verdict = f"{best} is ahead or level on every measure"
    else:
        verdict = "the measures point in different directions"
    out = f"RECORDS COMPARED ({m['home']} v {m['away']}; each side's own games, not meetings between them): {text}. {verdict[0].upper() + verdict[1:]}."
    n = pack.get("news") or {}
    squads = ((pack.get("context") or {}).get("research") or {}).get("squads") or {}
    if n.get("linked") and squads.get("home") and squads.get("away"):
        regs = {x: [r["name"] for r in team_research.absentee_rows(n["absences"][x], squads[x]) if (r.get("minutes_share") or 0) >= 0.25] for x in ("home", "away")}
        out += " Listed as out or doubtful among players with a quarter or more of their team's minutes: " + "; ".join(f"{m[x]} {len(regs[x])}{' (' + ', '.join(regs[x][:6]) + ')' if regs[x] else ''}" for x in ("home", "away")) + "."
    return out


OUT_WORDS = r"\b(?:out|absent|suspended|injured|ruled out|unavailable|misses|miss|sidelined|banned)\b"
BACK_WORDS = r"\b(?:back|fit|available|cleared|recovered|returned|returns)\b"
NOT_SURE = r"\b(?:doubt\w*|unverified|uncertain|unclear|may|might|could|hopes?|hoped|expected to miss|if|not (?:confirmed|mentioned|fit|available|out|injured|suspended|back)|no (?:mention|confirmation|injury|info\w*)|contradict\w*|disagree\w*|unlikely)\b"


def article_changes(pack: dict, notes: dict) -> dict:
    """What the articles settle that BSD's list does not have, read from the notes by this code: a squad player confirmed out, or a listed one confirmed back.
    Only a bullet about one known squad player, with a citation, without any doubt in it, and that no other bullet contradicts. An absence needs the word
    'confirmed' or two articles."""
    found = {}
    squads = ((pack.get("context") or {}).get("research") or {}).get("squads") or {}
    for side in ("home", "away"):
        says: dict[str, dict] = {}
        listed = [a["name"] for a in ((pack.get("news") or {}).get("absences") or {}).get(side) or [] if a.get("name")]
        for line in (notes.get(side) or "").split("\n"):
            line = line.replace("*", "")
            head = re.match(r"\s*[-•]\s+(?P<name>[^–—:(\[,]{3,40}?)\s*(?:\s[-–—]\s|[:(])\s*(?P<rest>.+)", line)
            if not head:
                continue
            who = _tokens(head["name"])
            same = [p for p in squads.get(side) or [] if who and (who <= _tokens(p["name"]) or _tokens(p["name"]) <= who)]
            if len(same) != 1:
                continue
            status, cites = head["rest"][:60], list(dict.fromkeys(re.findall(r"\[\d{1,2}\]", line)))
            out, back = re.search(OUT_WORDS, status, re.I), re.search(BACK_WORDS, status, re.I)
            row = says.setdefault(same[0]["name"], {"out": [], "back": [], "doubt": False, "sure": False})
            if re.search(NOT_SURE, line, re.I) or (out and back):
                row["doubt"] = True
            elif cites and (out or back):
                row["out" if out else "back"] += [c for c in cites if c not in row["out" if out else "back"]]
                row["sure"] = row["sure"] or bool(re.search(r"\bconfirm", line, re.I))
        found[side] = []
        for name, r in says.items():
            on_list = any(_tokens(name) <= _tokens(x) or _tokens(x) <= _tokens(name) for x in listed)
            if r["doubt"] or (r["out"] and r["back"]):
                continue
            if r["out"] and (r["sure"] or len(r["out"]) >= 2):
                found[side].append({"name": name, "kind": "out", "cite": "".join(r["out"][:3]), "listed": on_list})
            elif r["back"] and on_list:
                found[side].append({"name": name, "kind": "back", "cite": "".join(r["back"][:3]), "listed": True})
    return found


def _missing(pack: dict, side: str) -> dict | None:
    """What a side's absentees are worth, in season minutes of one ever-present player (1.0), split into out and uncertain: doubtful, or an injury BSD
    expects to be over by matchday. Changes that the articles confirm are applied. Players without minutes this season do not count: the team has been
    playing without them."""
    n = pack.get("news") or {}
    squad = (((pack.get("context") or {}).get("research") or {}).get("squads") or {}).get(side)
    if not n.get("linked") or not squad:
        return None
    changes = (pack.get("article_changes") or {}).get(side) or []
    told = lambda name, kind: any(c["kind"] == kind and (_tokens(c["name"]) <= _tokens(name) or _tokens(name) <= _tokens(c["name"])) for c in changes)
    day, out = pack["match"]["kickoff"].strftime("%Y-%m-%d"), {"out": [], "unsure": []}
    extra = [{"player_id": p["id"], "name": p["name"], "availability": "out"} for c in changes if c["kind"] == "out" and not c["listed"] for p in squad if p["name"] == c["name"]]
    for r in team_research.absentee_rows(n["absences"][side] + extra, squad):
        if r.get("minutes_share") and not told(r["name"], "back"):
            unsure = (r["status"] == "doubtful" or (r["status"] != "suspended" and r.get("return") and str(r["return"])[:10] <= day)) and not told(r["name"], "out")
            out["unsure" if unsure else "out"].append((r["name"], r["minutes_share"]))
    return {k: {"sum": sum(s for _, s in v), "names": [nm for nm, s in v if s >= 0.1][:4]} for k, v in out.items()}


def _change_text(pack: dict) -> str:
    c = [(x, y) for x in ("home", "away") for y in (pack.get("article_changes") or {}).get(x) or []]
    squads = ((pack.get("context") or {}).get("research") or {}).get("squads") or {}

    def name(x, y):
        row = next((r for r in team_research.absentee_rows([{"player_id": None, "name": y["name"]}], squads.get(x) or []) if r.get("minutes_share") is not None), None)
        return f"{y['name']} of {pack['match'][x]} {y['cite']}" + (f" ({row['minutes_share'] * 100:.0f}% of the minutes)" if row else "")
    added, back = [name(x, y) for x, y in c if y["kind"] == "out" and not y["listed"]], [name(x, y) for x, y in c if y["kind"] == "back"]
    return ("; counted from the articles, not on BSD's list: " + ", ".join(added) if added else "") + ("; not counted, back according to the articles: " + ", ".join(back) if back else "")


def burdens(pack: dict) -> list[dict]:
    """What weighs on each side before this match, factor by factor: {what, more: home | away | None (about level, or it depends), text}.
    Small differences count as level; a factor without data for both sides is left out."""
    m, out = pack["match"], []
    worse = lambda h, a, gap: None if abs(h - a) < gap - 1e-9 else "home" if h > a else "away"        # the higher value is the heavier burden
    miss = {x: _missing(pack, x) for x in ("home", "away")}
    if all(miss.values()):
        sure = {x: miss[x]["out"]["sum"] for x in miss}
        full = {x: sure[x] + miss[x]["unsure"]["sum"] for x in miss}
        a, b = worse(sure["home"], sure["away"], 0.25), worse(full["home"], full["away"], 0.25)
        who = lambda x, k: f" ({', '.join(miss[x][k]['names'])})" if miss[x][k]["names"] else ""
        text = "regulars' worth of season minutes lost, where 1.0 is one player who has played every minute: " + " v ".join(f"{m[x]} {sure[x]:.1f}{who(x, 'out')}" for x in ("home", "away"))
        if any(miss[x]["unsure"]["sum"] >= 0.05 for x in miss):
            text += "; if the doubtful players miss out too: " + " v ".join(f"{m[x]} {full[x]:.1f}{who(x, 'unsure')}" for x in ("home", "away"))
        out.append({"what": "players missing", "more": a if a == b else None, "depends": a != b, "text": text + _change_text(pack)})
    sch = (((pack.get("context") or {}).get("situation") or {}).get("schedule")) or {}
    rest = {x: -sch[x]["last"][-1]["days"] if (sch.get(x) or {}).get("last") else None for x in ("home", "away")}
    if None not in rest.values():
        side = worse(-rest["home"], -rest["away"], 1.0) if min(rest.values()) < 4.5 else None          # a day less matters after a short break only
        out.append({"what": "rest", "more": side, "text": f"days since the last game: {m['home']} {rest['home']:.1f} v {m['away']} {rest['away']:.1f}"})
    (ho, hv), (ao, av) = _entries(pack, "home"), _entries(pack, "away")
    pts = team_research.points
    if len(ho) == len(ao) == 5:
        out.append({"what": "last five games", "more": worse(-pts(ho), -pts(ao), 3), "text": f"points: {m['home']} {pts(ho)} v {m['away']} {pts(ao)}"})
    if len(hv) == len(av) == 5:
        out.append({"what": "home and away run", "more": worse(-pts(hv), -pts(av), 3), "text": f"points from the last five: {m['home']} at home {pts(hv)} v {m['away']} away {pts(av)}"})
    s = [((pack.get("performance") or {}).get(x) or {}).get("season") for x in ("home", "away")]
    if all(s) and s[0]["league_id"] == s[1]["league_id"]:
        d = [(x["xgf"] - x["xga"]) / x["xg_games"] for x in s]
        out.append({"what": "chances this season", "more": worse(-d[0], -d[1], 0.3), "text": f"xG created minus allowed a game: {m['home']} {d[0]:+.2f} v {m['away']} {d[1]:+.2f}"})
    return out


def burden_balance(rows: list[dict]) -> tuple[str | None, str]:
    """Which side has more against it, and how clearly. 'clearly': at least two factors against it, none against the other, and the absences do not hang
    on doubtful players. 'slightly': more factors against it, without the absences pointing the other way. Otherwise no difference worth a name."""
    n = {x: sum(1 for r in rows if r["more"] == x) for x in ("home", "away")}
    if n["home"] == n["away"]:
        return None, "even"
    side, other = ("home", "away") if n["home"] > n["away"] else ("away", "home")
    missing = next((r for r in rows if r["what"] == "players missing"), {})
    if missing.get("more") == other:
        return None, "even"
    return side, "clearly" if n[side] >= 2 and not n[other] and not missing.get("depends") else "slightly"


def _balance_text(pack: dict, rows: list[dict]) -> str:
    side, how = burden_balance(rows)
    return f"{how} more against {pack['match'][side]}" if side else "no clear difference"


def _burden_count(pack: dict, rows: list[dict]) -> str:
    n = {x: sum(1 for r in rows if r["more"] == x) for x in ("home", "away")}
    open_ = len(rows) - sum(n.values())
    return f"more against {pack['match']['home']} on {n['home']}, more against {pack['match']['away']} on {n['away']}" + (f", level or open on {open_}" if open_ else "")


def _burden_label(pack: dict, r: dict) -> str:
    return f"more against {pack['match'][r['more']]}" if r["more"] else "depends on the doubtful players" if r.get("depends") else "about level"


def _burden_kind(rows: list[dict], side: str) -> str | None:
    """Whether what is against a side is its team news, its form or both (None: neither)."""
    news = any(r["more"] == side for r in rows if r["what"] == "players missing")
    form = any(r["more"] == side for r in rows if r["what"] in FORM_FACTORS)
    return "both" if news and form else "team news" if news else "form" if form else None


def burden_facts(pack: dict) -> str:
    rows = burdens(pack)
    if not rows:
        return ""
    return ("WHAT WEIGHS ON EACH TEAM (worked out by the tool from BSD's data and the absences and returns that the articles confirm): "
            + "; ".join(f"{r['what']}: {_burden_label(pack, r)} ({r['text']})" for r in rows) + f". Count: {_burden_count(pack, rows)}. ON BALANCE: {_balance_text(pack, rows)}."
            + "".join(f" What is against {pack['match'][x]} is " + {"form": "form, not team news.", "team news": "team news, not form.", "both": "both its team news and its form."}[k] for x in ("home", "away") if (k := _burden_kind(rows, x))))


def burden_section(pack: dict) -> str:
    """The same comparison shown under the verdict, so that the AI's judgement can be checked at a glance."""
    rows = burdens(pack)
    if not rows:
        return ""
    return "\n".join(["### What weighs on each team", "Worked out by the tool, not by the AI, from BSD's data and the absences and returns that the articles confirm. More against a team does not mean that it will lose.",
                      *(f"- **{r['what'][0].upper() + r['what'][1:]}: {_burden_label(pack, r)}.** {r['text'] if r['text'].startswith('xG') else r['text'][0].upper() + r['text'][1:]}." for r in rows),
                      f"- **On balance: {_balance_text(pack, rows)}** ({_burden_count(pack, rows)}). The factors are not equally important, so this is a guide and not a score."])


FORM_FACTORS = ("last five games", "home and away run", "chances this season")
AFFECTED = re.compile(r"^[ \t#*]*More negatively affected\b[ \t*]*:?[ \t*]*(?P<who>[^\n]*?)(?:\*\*|\s[-–—]\s|$)(?P<why>.*(?:\n(?![ \t]*(?:\*\*|#|\d+[.)]))[^\n]*)*)", re.I | re.M)
EQUAL = re.compile(r"\b(?:equal(?:ly)?|neither|both|level|even)\b", re.I)


def affected_side(answer: str, pack: dict) -> str | None:
    """Which team the answer names as more negatively affected: home, away, equal, or None when it does not say."""
    x = AFFECTED.search(answer)
    if not x:
        return None
    named = [s for s in ("home", "away") if names_team(x["who"], pack["match"][s])]
    return named[0] if len(named) == 1 else "equal" if EQUAL.search(x["who"]) else None


def _newer_news(why: str, pack: dict) -> bool:
    """Whether the text cites an article for something BSD's list does not have: a listed player back, a doubtful one ruled out, or another player missing."""
    listed = {x: {r["name"] for r in (pack.get("news") or {}).get("absences", {}).get(x) or []} for x in ("home", "away")}
    unsure = {nm for x in listed if (k := _missing(pack, x)) for nm in k["unsure"]["names"]}
    counted = {c["name"] for x in listed for c in (pack.get("article_changes") or {}).get(x) or []}
    for part in re.split(r"(?<=[.;])\s+(?!\[)", why.replace("*", "")):
        if not re.search(r"\[\d{1,2}\]", part):
            continue
        has = lambda names: any(_tokens(nm.split()[-1]) <= _tokens(part) for nm in names if nm)
        if has(counted):                                # already part of the comparison
            continue
        if has(listed["home"] | listed["away"]):
            if re.search(r"\b(?:back|fit|available|returns?|returned|cleared|recovered)\b", part, re.I):
                return True
            if has(unsure) and re.search(r"\b(?:out|confirm\w*|miss(?:es|ing)?|injur\w+)\b", part, re.I) and not re.search(r"\bdoubt\w*|\bunverified\b|\bunclear\b", part, re.I):
                return True
        elif re.search(r"\b(?:out|injur\w+|suspen\w+|ill(?:ness)?|miss(?:es|ing)?|sacked|unavailable)\b", part, re.I):
            return True
    return False


def affected_problems(answer: str, pack: dict) -> list[str]:
    """The line must be there and name a team. It follows the tool's balance, unless it cites news that BSD's list does not have."""
    said = affected_side(answer, pack)
    if said is None:
        return ["the line '**More negatively affected: TEAM NAME**' (or 'about equal') is missing"]
    why, rows = AFFECTED.search(answer)["why"], burdens(pack)
    recent = next((r["more"] for r in rows if r["what"] == "last five games"), None)
    for clause in re.split(r"(?<=[.;])\s+|,? (?:but|while|whereas|yet|although|though)\b", why.replace("*", "")):
        named = [x for x in ("home", "away") if names_team(clause, pack["match"][x])]
        if recent and len(named) == 1 and named[0] != recent and re.search(r"\b(?:poor\w*|weak\w*|worse|bad)\b[ ,\w]{0,12}\bform\b", clause, re.I):
            return [f"the recent form is worse at {pack['match'][recent]}, not {pack['match'][named[0]]} (points from the last five)"]
    if _newer_news(why, pack):
        return []
    side, how = burden_balance(rows)
    if side and said != side and not (said == "equal" and how == "slightly"):
        return [f"WHAT WEIGHS ON EACH TEAM is on balance {how} more against {pack['match'][side]}: name that team, or cite the article with news that changes it"]
    if said in ("home", "away"):
        main = re.search(r"\b(?:mainly|mostly|primarily|chiefly|largely)\b[^.;,]{0,25}?\b(team[ \-‑]news|form|absen\w+|injur\w+)\b", why.replace("*", ""), re.I)
        kind = _burden_kind(rows, said)
        denied = re.search(r"\b(?:rather than|not)\b[^.;,]{0,12}?\b(?:form|team[ \-‑]news)\b", why.replace("*", ""), re.I)
        if kind == "both":
            return [f"both team news and form are against {pack['match'][said]} (WHAT WEIGHS ON EACH TEAM), so do not rule one of them out"] if main and denied else []
        if main and kind and (main[1].lower() == "form") != (kind == "form"):
            reason = "the players missing are not heavier there" if kind == "form" else "its form is not worse"
            return [f"what is against {pack['match'][said]} is mainly {kind}, not {main[1].lower()}: {reason} (WHAT WEIGHS ON EACH TEAM)"]
    return []


def one_team_left_out(answer: str, pack: dict) -> list[str]:
    """'How they are playing' must cover both teams; a live run described only one."""
    x = re.search(r"^[ \t#*]*How they are playing\b(.*?)(?=^[ \t#*]*Still unknown|\Z)", answer, re.I | re.M | re.S)
    return [f"'How they are playing' says nothing about {pack['match'][s]}" for s in ("home", "away") if not names_team(x[1], pack["match"][s])] if x else []


def ensure_affected(answer: str, pack: dict) -> str:
    """A close call is marked as one; and when the model left the line out, the tool's own line takes its place."""
    rows, said = burdens(pack), affected_side(answer, pack)
    if said is not None:
        x = AFFECTED.search(answer)
        if said == "equal" or burden_balance(rows) == (said, "clearly") or re.search(r"slight|narrow", x["who"], re.I):
            return answer
        at = x.end("who")
        return answer[:at] + " (slightly)" + answer[at:]
    answer = AFFECTED.sub("", answer)
    if not rows:
        line = "**More negatively affected: not known** - there is not enough data on both teams to compare them."
    else:
        side, how = burden_balance(rows)
        line = f"**More negatively affected: {pack['match'][side] + (' (slightly)' if how == 'slightly' else '') if side else 'about equal'}** - worked out by the tool, as the AI did not say: {_burden_count(pack, rows)}."
    at = re.search(r"^[ \t#*]*(?:Why it is hard|What still leaves)", answer, re.I | re.M)
    return (answer[: at.start()].rstrip() + "\n\n" + line + "\n\n" + answer[at.start():]) if at else answer.rstrip() + "\n\n" + line


STRENGTH = {3: "strong", 2: "medium", 1: "weak"}
NO_FACTOR = "no clear factor"


def tough_factors(pack: dict) -> list[dict]:
    """What in the data speaks against an easy call, strongest first: {label, points 1-3, text}. The sizes are this tool's own judgement and have not been
    checked against past rounds. Nothing here knows why a bookmaker chose the match."""
    m, out = pack["match"], []
    add = lambda label, points, text: out.append({"label": label, "points": points, "text": text})
    rows = _record_rows(pack)
    ahead = {"home": [r[0] for r in rows if r[1] > r[2]], "away": [r[0] for r in rows if r[2] > r[1]]}
    h, a = len(ahead["home"]), len(ahead["away"])
    better = "home" if h > a else "away" if a > h else None                     # the side with the better record on most measures
    if len(rows) >= 3 and (better is None or min(h, a)):
        short = lambda x: ", ".join(re.sub(r"^points from .*last five at home.*", "home and away run", n).replace(" this season", "") for n in ahead[x]) or "nothing"
        add("evenly matched teams", 3 if h == a else 2, f"the records are split: {m['home']} is ahead on {short('home')}; {m['away']} on {short('away')}")
    miss = {x: _missing(pack, x) for x in ("home", "away")}
    if all(miss.values()):
        lost = {x: miss[x]["out"]["sum"] for x in miss}
        row = next((r for r in burdens(pack) if r["what"] == "players missing"), {})
        if better and row.get("more") == better:
            add("absences in the stronger team", 3 if lost[better] >= 1.5 else 2, f"{m[better]} has the better record on most measures but misses more: {', '.join(miss[better]['out']['names'] + miss[better]['unsure']['names'])}")
        unsure = [(nm, x) for x in miss for nm in miss[x]["unsure"]["names"]]
        big = max((miss[x]["unsure"]["sum"] for x in miss), default=0)
        if unsure and big >= 0.5:
            add("doubt over key players", 3 if row.get("depends") and big >= 0.75 else 2, "not settled yet: " + ", ".join(f"{nm} ({m[x]})" for nm, x in unsure[:4]))
    pts = [x.split(" -> ")[0] for x in performance_points(pack) if re.search(r"xG|chances", x)]
    if pts:
        add("results that mislead", 2 if len(pts) >= 2 else 1, "; ".join(pts[:2]))
    hv, av = _entries(pack, "home")[1], _entries(pack, "away")[1]
    if better and len(hv) == len(av) == 5:
        ph, pa = team_research.points(hv), team_research.points(av)
        if better == "away" and (ph >= 8 or pa <= 6):
            add("home advantage against the better team", 3 if ph >= 8 and pa <= 6 else 2, f"{m['away']} has the better record on most measures but took {pa} points from its last five away; {m['home']} took {ph} from its last five at home")
        elif better == "home" and pa >= 9:
            add("strong visitors", 2, f"{m['home']} has the better record on most measures, but {m['away']} took {pa} points from its last five away")
    s = {x: ((pack.get("performance") or {}).get(x) or {}).get("season") for x in ("home", "away")}
    if all(s.values()) and all(x.get("drawn") is not None and x["played"] >= 8 for x in s.values()):
        share = sum(x["drawn"] for x in s.values()) / sum(x["played"] for x in s.values())
        if share >= 0.32:                                                       # about one league match in four is drawn; a season's sample is small
            add("teams that draw often", 3 if share >= 0.44 else 2 if share >= 0.37 else 1, " and ".join(f"{m[x]} drew {s[x]['drawn']} of {s[x]['played']} league games" for x in s))
    games = list({(x, e["date"], e["opponent"]): e for x in ("home", "away") for part in _entries(pack, x) for e in part}.values())
    close = sum(1 for e in games if abs(int(e["score"].split("-")[0]) - int(e["score"].split("-")[1])) <= 1)
    if len(games) >= 10 and close / len(games) >= 0.8:
        add("tight games", 1, f"{close} of the {len(games)} recent games listed for the two teams were drawn or decided by one goal")
    sch = (((pack.get("context") or {}).get("situation") or {}).get("schedule")) or {}
    soon = [(x, f) for x in ("home", "away") for f in ((sch.get(x) or {}).get("next") or [])[:1] if f["days"] <= 4.5 and f["competition"] != "league"]
    if soon:
        add("rotation risk", 1, "; ".join(f"{m[x]} plays {f['opponent']} [{f['competition']}] {f['days']:.0f} days later".replace("[", "(").replace("]", ")") for x, f in soon))
    return sorted(out, key=lambda r: -r["points"])


def _top_factors(rows: list[dict]) -> list[str]:
    """The labels that may head the answer: the strongest, and any equally strong one. A weak factor alone explains nothing."""
    top = max((r["points"] for r in rows), default=0)
    return [r["label"] for r in rows if r["points"] == top] if top >= 2 else [NO_FACTOR]


def tough_facts(pack: dict) -> str:
    rows = tough_factors(pack)[:5]
    if not rows and not _record_rows(pack):
        return ""
    return ("WHAT MAKES IT A TOUGH CALL (worked out by the tool, strongest first): " + ("; ".join(f"{i}. {r['label'].upper()} ({STRENGTH[r['points']]}): {r['text']}" for i, r in enumerate(rows, 1)) or "nothing found")
            + (". Nothing strong: the FACTOR is NO CLEAR FACTOR." if _top_factors(rows) == [NO_FACTOR] else "."))


def tough_section(pack: dict) -> str:
    """The same factors shown under the answer, with what is and is not known about the bookmaker's choice."""
    rows = tough_factors(pack)[:5]
    if not rows and not _record_rows(pack):
        return ""
    return "\n".join(["### What makes it a tough bet", "Factors found by the tool, not by the AI, strongest first. The bookie does not say why it picks a match, so the link to the jackpot is a reading of the data and not a fact.",
                      *(f"- **{r['label'][0].upper() + r['label'][1:]} ({STRENGTH[r['points']]}).** {r['text'][0].upper() + r['text'][1:]}." for r in rows),
                      *(["- **No clear factor.** Nothing strong in this data explains why the match would be a tough bet."] if _top_factors(rows) == [NO_FACTOR] else [])])


TOUGH = re.compile(r"^[ \t#*]*Why the bookie\b[^\n:]*:?[ \t*]*(?P<who>[^\n]*?)(?:\*\*|\s[-–—]\s|$)(?P<why>.*(?:\n(?![ \t]*(?:\*\*|#|\d+[.)]))[^\n]*)*)", re.I | re.M)


def tough_problems(answer: str, pack: dict) -> list[str]:
    """The part must be there and name the strongest factor the tool found; another one needs a cited article."""
    if not tough_facts(pack):
        return []                                                               # nothing to compare, so nothing to ask for
    allowed = _top_factors(tough_factors(pack))
    x = TOUGH.search(answer)
    if not x or len(x["why"].strip()) < 40:
        return [f"the part '**Why the bookie may see a tough bet: {allowed[0].upper()}**' is missing"]
    if not any(f in x["who"].lower() for f in allowed) and not re.search(r"\[\d{1,2}\]", x["why"]):
        return [f"the factor in 'Why the bookie may see a tough bet' must be {' or '.join(f.upper() for f in allowed)}, the strongest in WHAT MAKES IT A TOUGH CALL"]
    return []


def ensure_tough(answer: str, pack: dict) -> str:
    """The tool's own line when the model left the part out."""
    x = TOUGH.search(answer)
    if x and len(x["why"].strip()) >= 40:
        return answer
    rows = tough_factors(pack)
    if not rows and not _record_rows(pack):
        return answer
    answer, top = TOUGH.sub("", answer), _top_factors(rows)[0]
    text = "nothing strong in the data explains it" if top == NO_FACTOR else next(r["text"] for r in rows if r["label"] == top)
    line = f"**Why the bookie may see a tough bet: {top}** - worked out by the tool, as the AI did not say: {text}."
    at = re.search(r"^[ \t#*]*(?:Why it is hard|What still leaves)", answer, re.I | re.M)
    return (answer[: at.start()].rstrip() + "\n\n" + line + "\n\n" + answer[at.start():]) if at else answer.rstrip() + "\n\n" + line


def absentee_section(pack: dict, docs: list[dict] | None = None) -> str:
    """The full absence list shown under the verdict, written by this code: BSD's status, how key the player is, and which articles name him."""
    n = pack.get("news")
    if not n or not n.get("linked"):
        return ""
    squads = ((pack.get("context") or {}).get("research") or {}).get("squads") or {}
    known = club_players(pack, "home") + club_players(pack, "away")
    out = []
    for side in ("home", "away"):
        rows = team_research.absentee_rows(n["absences"][side], squads.get(side) or []) or [
            {"name": a["name"], "status": a["availability"], "reason": a["injury_type"], "return": a["expected_return"], "position": a.get("position")} for a in n["absences"][side]]
        out.append(f"#### {pack['match'][side]}")
        out.extend(f"- {team_research.describe_absentee(r)}" + (f" · {corroboration(r['name'], docs, known)}" if docs else "") for r in rows)
        if not rows:
            out.append("Nobody listed.")
    when = f", checked {n['checked_at'][:16].replace('T', ' ')} UTC" if n.get("checked_at") else ""
    return "\n".join([f"### Who is out or doubtful, full list", f"BSD's squad data{when}; not written by the AI. It can be incomplete or late: a player no article names has not been confirmed by the press. Most important first."] + out)


def render_facts(pack: dict, compact: bool = False, docs: list[dict] | None = None) -> str:
    """The match as text: form, table and schedule, absentees, lineups. `compact` keeps the form to its counted-up lines and fewer absentees (used for a
    whole round, and when the text is too long). With `docs`, each absentee says which articles name him."""
    m, L = pack["match"], []
    home, away = m["home"], m["away"]
    L.append(f"MATCH: {home} (home) vs {away} (away) | {m['league'] or 'league unknown'} | kickoff {m['kickoff'].strftime('%Y-%m-%d %H:%M')} UTC ({_hours(m['kickoff'])})")
    n = pack.get("news")
    if n and n.get("linked"):
        squads = ((pack.get("context") or {}).get("research") or {}).get("squads") or {}
        lu = n.get("lineups")
        known = club_players(pack, "home") + club_players(pack, "away")
        seen = lambda nm: f" | {corroboration(nm, docs, known)}" if docs is not None else ""
        for side, name in (("home", home), ("away", away)):
            out = n["absences"][side]
            xi = {_plain(p.get("name") or "") for p in (((lu or {}).get(side) or {}).get("starters") or [])}
            clash = lambda nm: " | CONFLICT: also in the listed starting XI" if _plain(nm) in xi else ""
            rows = team_research.absentee_rows(out, squads.get(side) or []) if out else []
            if rows and any("apps" in r for r in rows):
                L.append(f"OUT/DOUBTFUL for {name}, most important first (season stats from BSD; share = of the team's minutes / goals + assists):")
                L.extend("  " + team_research.describe_absentee(r) + clash(r["name"]) + seen(r["name"]) for r in rows[: (4 if compact else 7)])
            elif out:
                L.append(f"OUT/DOUBTFUL for {name} (BSD squad data, club's current list):")
                L.extend(f"  {a['name']} ({a['availability']}{', ' + a['injury_type'].replace('_', ' ') if a['injury_type'] else ''}{', back about ' + a['expected_return'] if a['expected_return'] else ''})" + clash(a["name"]) + seen(a["name"])
                         for a in out[: (3 if compact else 7)])
            elif n.get("checked_at"):
                L.append(f"OUT/DOUBTFUL for {name}: nobody listed by BSD (its list can be incomplete)")
        if lu and lu.get("status") not in (None, "unavailable"):
            for side, name in (("home", home), ("away", away)):
                x = lu.get(side) or {}
                xi = [p.get("name") for p in x.get("starters") or [] if p.get("name")]
                if x.get("formation") or xi:
                    L.append(f"{'PREDICTED XI (by BSD, not official)' if lu['status'] == 'predicted' else 'XI (' + lu['status'] + ')'} {name}: {x.get('formation') or ''}" + (" " + ", ".join(xi) if xi and not compact and docs is None else ""))
    else:
        L.append("TEAM NEWS LIST: none stored (the match is not linked to BSD); rely on the articles")
    if form_balance(pack):
        L.append(form_balance(pack))
    if burden_facts(pack):
        L.append(burden_facts(pack))
    if tough_facts(pack):
        L.append(tough_facts(pack))
    L.extend(_reading_lines(pack) if docs is not None else _performance_lines(pack, compact))
    pts = performance_points(pack)
    if pts:
        L.append("POINTS FROM THE STATISTICS (worked out by the tool; the direction of each is right):")
        L.extend("  " + x for x in pts)
    L.extend(_form_lines(pack, compact))
    L.extend(_situation_lines((pack.get("context") or {}).get("situation"), home, away))
    return "\n".join(L)


NO_MARKET = ("Do NOT use or mention odds, prices, probabilities, bookmakers, handicaps, betting markets, tips or predictions from betting sites: I already have those and they add nothing here. The one exception is the question below about why the bookmaker may see a tough bet, and even there without odds or prices.")

TASK = f"""Task: tell me how hard this match is to call and why, purely from team news, performances and form.
{NO_MARKET}
For EACH team (home side first):
1. TEAM NEWS, as accurate and recent as you can make it, from the club's own site, its press conference and its national and local media (outlet and date for every item): who is out, doubtful, suspended or back, with the reason and expected return, and the probable XI. Say for each item whether the club or manager confirmed it or it is only reported, and where sources disagree. Check every player in my list below against current reports: tell me which entries are confirmed, wrong or out of date.
2. HOW KEY each absentee is (the data gives his minutes, goals + assists and rating), who replaces him and what changes.
3. FORM: the last 5 games in all competitions, and the last 5 at home for the home side or away for the visitors. The data lists every game and how it was decided; check it, then explain it: how they won (comfortably, narrowly, late, from behind, helped by a penalty or red card), and against what opposition.
   PERFORMANCE: where the data has expected goals (xG, own side first) and PERFORMANCE lines, say what they mean in words: do the results flatter this team or sell it short, is its attack or its defence the problem, and is it a different team at home or away or against stronger sides. One game's xG is noisy, so rest on the run and the season.
4. MOTIVATION AND ROTATION: what is at stake, games close to this one, players being rested, pressure on or change of the manager.
Finish with a VERDICT: how hard the match is to call and the 3 to 5 biggest reasons, ranked, each resting on a named player, a result or a pattern in the form, and each saying which result it keeps alive (home win / draw / away win). If the evidence points clearly to one side, say that instead of forcing doubt.
Right after the verdict, say WHICH TEAM IS MORE NEGATIVELY AFFECTED going into this match, or that it is about equal: weigh the players missing and how key they are, rest, form, the home or away run and the performances, say whether it is mainly team news or mainly form, and give the strongest point the other way.
Then say WHY THE BOOKMAKER MAY SEE A TOUGH BET (this match is in its jackpot, presumably because many people get it wrong). Name the one factor it is probably relying on, what most people will see in this match at first sight, and what they are likely to miss. This is the only place where the bookmaker may be mentioned, still without odds or prices. Nobody outside knows its real reasons, so mark it as your reading; if nothing explains it, say so.
Rules: name the outlet and date for anything from the web, and mark your own inference as inference. Do not invent facts, quotes or statistics; if you cannot find something, say so. No pick and no certainty."""


def media_guide(pack: dict) -> str:
    return local_media.prompt_guide(pack["match"]["league"], pack["match"]["home"], pack["match"]["away"])


def gemini_prompt(facts: str, guide: str = "") -> str:
    return ("I want to understand how hard a football match is to call. Below is what I have on both teams: who is out or doubtful and how key they are, the last five games of each side "
            "(overall, and at home or away) with how each was decided, performance statistics where available, the table and the schedule. Use it, and use web search for the latest team news and anything missing.\n"
            + (guide + "\n" if guide else "") + "\n" + facts + "\n\n" + TASK)


def round_prompt(blocks: list[str], label: str | None, guide: str = "") -> str:
    body = "\n\n".join(f"--- MATCH {i} ---\n{b}" for i, b in enumerate(blocks, 1))
    return (f"I am studying a round of football matches ({label or 'current round'}), {len(blocks)} in all. For each match, below is what I have on both teams: who is out or doubtful and how key they are, "
            "a summary of each side's last five games (overall, and at home or away), the table and the schedule. Use it, and use web search for the latest team news and anything missing.\n"
            "For each club, get the news from its own country's national and local media in the local language (name the outlet and date), not only English-language sources.\n\n" + body +
            f"\n\nTask: for EACH match give a short entry (about 150 words) with a difficulty rating (low / medium / high) purely from team news, performances and form. {NO_MARKET} "
            "Cover for each team: who is out, doubtful or back (confirmed by the club or only reported) and how key they are; how the last five games were won or lost, overall and at home (home side) or away (visitors), "
            "and against what opposition; motivation and rotation. Say which team is more negatively affected (absences, rest, form), or that it is about equal, and why. Name the one factor the bookmaker is probably relying on to make it a tough jackpot match (your reading, without odds; say so if nothing explains it). Then the main reasons the match is hard to call, each naming the result it keeps alive. Then list the matches from hardest to easiest to call. "
            "Name an outlet and date for anything from the web and mark inference as inference. Do not invent facts; say when you cannot find something. Give no picks and no certainty.")


# ------------------------------------------------------------------------------------------ Ask AI
# A research run, the same effort for each club:
#   1. bring BSD's absence list, last-five detail, table and schedule up to date
#   2. search: the match preview, and per club its news (local language, national outlets) and how it has been playing      7 search credits
#   3. per club, read its most useful pages in full (the passages about its team news)                                 about 2 credits
#   4. per club, a model call takes notes, checks BSD's absence list against the articles and says what to look up next
#   5. up to 2 follow-up searches a club                                                                              up to 4 credits
#   6. a last model call writes the verdict; the last-five section is then added by this code
# Three model calls and up to 13 search credits; Groq's per-minute token limit makes the calls wait for each other, so a run takes 2-3 minutes.
MAX_PER_SIDE = 8          # articles kept for each club, so that one club's results can never crowd out the other's
MAX_SHARED = 4            # match previews
MAX_READ = 4              # pages read in full for each club
FOLLOWUPS = 2             # per club
READER_CHARS = 11000
SYNTH_CHARS = 12200
FACTS_CAP = 8000          # the tool's own data in the final prompt; longer text is re-rendered compactly
NOTES_CAP = 3000
WRITER_TOKENS = 1550      # room for the answer; live answers used 900-1,200
UNREADABLE = ("youtube.com", "youtu.be", "/video/", "/videos/", "/watch", "facebook.com", "instagram.com", "tiktok.com")

# Sentences about prices and betting: cut from the articles before the model reads them, and from its answer.
# (Words that also mean something else are left out: Spanish "apuesta por" = goes with a player, "pronóstico" = medical prognosis, Italian "quota" = points total.)
MARKET = re.compile(r"\bpinnacle\b|\bbook(?:maker|ie)s?\b|\bodds\b|\bhandicaps?\b|\b(?:implied|fair|win(?:ning)?) (?:probabilit|price)|\d ?% (?:chance|probability)|\bsteam move|\bpolymarket\b|\boverround\b"
                    r"|\bbetting\b|\bbet(?:s|tors?)?\b|\bwager|\bjackpot\b|\btipsters?\b|\bpriced at\b|\b(?:over|under) \d\.5\b|\bcuotas\b|\bapuestas\b|\bscommess\w*|\bwettquoten?\b|\bparis sportifs?\b|\bcasas? de apostas\b", re.I)
WOMEN = re.compile(r"\bwomen(?:'s)?\b|\bfem(?:enin[oa]|eni|minile|inin[oa]?)\b|copa de la reina|\bliga f\b|\bwsl\b|\bfrauen\b|\bfeminin\w*", re.I)


def strip_market(text: str) -> tuple[str, int]:
    """The text without its sentences about prices or betting, and how many were removed. Lines left with nothing but a bullet, number or label go too."""
    out, removed = [], 0
    for line in text.split("\n"):
        if not MARKET.search(line):
            out.append(line)
            continue
        parts = re.split(r"(?<=[.!?;])\s+", line)
        keep = [x for x in parts if not MARKET.search(x)]
        removed += len(parts) - len(keep)
        rest = " ".join(keep)
        if re.sub(r"^[\s\-*•\d.)]+|\*\*[^*]*\*\*|[\s:*\-–—]+", "", rest):
            out.append(rest)
    return "\n".join(out), removed


PRICE = re.compile(r"\bpinnacle\b|(?<!transfer )\bmarkets?\b|\bodds\b|\bhandicaps?\b|\b(?:implied|fair|win(?:ning)?) (?:probabilit|price)|\bprobabilit|\d ?% (?:chance|probability)|\bsteam move|\bpolymarket\b|\boverround\b|\bpriced\b|\b(?:over|under) \d\.5\b", re.I)


def strip_answer(text: str) -> tuple[str, int]:
    """strip_market for the finished answer: the part about the bookie may name the bookie and the jackpot, but no price either."""
    x = TOUGH.search(text)
    if not x:
        return strip_market(text)
    (a, na), (b, nb) = strip_market(text[: x.start()]), strip_market(text[x.end():])
    part = re.sub(r"\bthe (?:betting )?market(?= (?:is )?(?:uncertain|unsure|unclear|hard|difficult|open|split)\b)", "the outcome", x.group(0).rstrip(), flags=re.I)
    parts = re.split(r"(?<=[.!?;])\s+", part)
    keep = [p for p in parts if not PRICE.search(p)]
    return a + " ".join(keep) + x.group(0)[len(x.group(0).rstrip()):] + b, na + nb + len(parts) - len(keep)


def preferred_domains() -> list[str]:
    return [d.strip().lower() for d in settings.ai_preferred_domains.split(",") if d.strip()]


def search_plan(pack: dict) -> list[dict]:
    """Seven searches: one preview of the match and, for EACH club, its team news in its own country's language (Tavily's country + language boost), the same
    limited to that country's national outlets, and how it has been playing. `side` says whose news a search is for."""
    m = pack["match"]
    h, a, lg = m["home"], m["away"], (m["league"] or "").split(" - ")[-1]
    media = local_media.media_for(m["league"])
    plan = [{"side": None, "q": f"{h} vs {a} team news predicted lineup injuries {lg}".strip(), "topic": "news", "time_range": "week"}]
    for side, team in (("home", h), ("away", a)):
        q = local_media.local_queries(team, media)
        if media and q["local"]:
            plan.append({"side": side, "q": q["local"], "topic": "general", "time_range": "week", "country": media["tavily"], "language": media["lang"]})
            plan.append({"side": side, "q": q["local"], "topic": "news", "time_range": "week", "domains": media["outlets"]})
        else:                                                   # an English-language country's national outlets, or the generic preferred sites
            plan.append({"side": side, "q": q["english"], "topic": "news", "time_range": "week", "domains": media["outlets"] if media else preferred_domains()})
            plan.append({"side": side, "q": q["english"], "topic": "news", "time_range": "week"})
        plan.append({"side": side, "q": f"{team} match report performance {lg}".strip(), "topic": "news", "time_range": "month"})
    return plan


def _domain(url: str) -> str:
    return url.split("/")[2].lower().removeprefix("www.") if "//" in url else url.lower()


def official_site(url: str, team: str) -> bool:
    """The club's own site, when its address is simply the club's name (arsenal.com, fcbarcelona.com); fan sites with longer names do not count."""
    label = re.sub(r"^(?:fc|cf|afc|the)|(?:fc|cf|afc)$", "", _domain(url).removeprefix("www.").split(".")[0].replace("-", ""))
    words = [w for w in re.split(r"[^a-z0-9]+", _plain(team)) if len(w) > 2]
    return bool(label) and label in {"".join(words), *(w for w in words if len(w) >= 5 and w not in SHARED_WORDS)}


def rank_for_reading(docs: list[dict], team: str, preferred: list[str], k: int = MAX_READ) -> list[dict]:
    """Which pages about one club are worth reading in full: the club in the title, preferred outlets, dated and recent, not video; at most 2 a site."""
    scored = []
    for d in docs:
        u = d["url"].lower()
        if any(x in u for x in UNREADABLE):
            continue
        score = (3 if official_site(u, team) else 0) + (2 if names_team(d["title"], team) else 0) + (2 if any(_domain(u).endswith(p) for p in preferred) else 0) + (1 if d.get("published") else 0)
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


READER_SYSTEM = ("You read football news about ONE club, named TEAM, before its next match, and take accurate notes. Use only the documents. Write short bullets in English, each citing its document like [3]. "
                 "Many documents are in the club's own language: read them in it, keep player names as written.\n"
                 "In this order:\n"
                 "1. AVAILABILITY of TEAM's players for THIS match: out, doubtful, suspended, back. For each: name, status, reason, expected return, the document's date, and how it is known - "
                 "(confirmed) if the club or manager said it, (reported) if only the media did, (disagree) if documents differ, giving both versions.\n"
                 "2. PROVIDER LIST CHECK: for every player in PROVIDER LIST say whether the documents confirm, contradict or do not mention his absence.\n"
                 "3. PROBABLE XI if a document gives one: all names and the formation, and whether it is confirmed.\n"
                 "4. What the manager said about the squad, the opponent or rotation.\n"
                 "5. HOW TEAM HAS BEEN PLAYING in its recent games according to match reports: how games were won or lost, chances created or allowed, weak points, luck, refereeing decisions.\n"
                 "Rules: articles about this match name players of BOTH clubs; write only about TEAM's own players and never about anyone in NOT TEAM's PLAYERS. RECENT RESULTS are exact: if a document seems to give another score, use the exact one, and do not list the results again. "
                 "Some sites put a new date on an old article: ignore a document that names another coach as TEAM's present one or players who are not in CURRENT SQUAD. An article about an EARLIER game says nothing about availability for this one unless it says the player will still be out - say so if you use it. "
                 "Trust newer documents over older ones, and an OFFICIAL CLUB SITE or ESTABLISHED OUTLET over the rest; an absence given only by an unmarked site that is not in PROVIDER LIST is (unverified). Skip the opponent's news, other matches, transfers and anything about odds or betting. Do not list players who are simply available. Never guess. At most 18 bullets.\n"
                 "Then propose up to 2 follow-up web searches that would settle the most important doubt about TEAM's availability: plain queries of 3-10 words, no explanation, no quotation marks.\n"
                 "Reply in exactly this form, FOLLOWUPS first:\nFOLLOWUPS:\n- search query\nNOTES:\n- ...\n- ...")

SYNTH_SYSTEM = ("You explain why ONE football match is hard to call, using ONLY three things: team news, performances and form. You receive FACTS (each side's absentees with their season importance, last five games overall "
                "and last five at home or away with how each was decided and its xG, PERFORMANCE statistics, table, rest days), NOTES taken from articles about each club, and SOURCES with dates. The reader already knows every price: "
                "NEVER mention odds, prices, probabilities, handicaps or markets, and name the bookie, betting or jackpots ONLY in the part about the bookie.\n"
                "Answer in AT MOST 560 words, in exactly this structure:\n"
                "**Verdict** - two sentences: how hard the match is to call (very hard / hard / fairly clear) and the main reason. Start from RECORDS COMPARED: if one team is ahead (or ahead or level) on every measure, name it as the stronger side and call the match 'fairly clear' unless its own absentees are clearly heavier; injuries of the weaker side make it clearer, not harder. Do not force doubt.\n"
                "**More negatively affected: TEAM NAME** (or **More negatively affected: about equal**) - two or three sentences: which team has more against it going into this match, and why. Follow ON BALANCE in WHAT WEIGHS ON EACH TEAM; name the other team only if the NOTES have news that list lacks (a listed player back, a doubtful one ruled out, another absence), and cite it [n]. Say which players or results weigh most, whether it is mainly team news, mainly form or both (the FACTS line says which), and the strongest point the other way. This is about what hurts a team, not about who wins.\n"
                "**Why the bookie may see a tough bet: FACTOR** - three or four sentences. The bookie put this match in its jackpot, presumably because many people get it wrong. FACTOR is the first one in WHAT MAKES IT A TOUGH CALL, or an equally strong one; another only for cited news. Say what most people will see in this match at first sight, what they are likely to miss, and how the FACTOR turns that into a tough bet here, with a name or result from the FACTS. Write 'probably': nobody outside knows the bookie's reasons. With NO CLEAR FACTOR, say that nothing here explains it.\n"
                "**Why it is hard to call** (when the verdict is 'fairly clear', title this part **What still leaves it open** instead) - 2 to 4 numbered reasons, most important first, no padding with minor absentees; at least one from the form, the performance statistics or the home/away record. Each rests on a named player, a result or a counted pattern from the form, says why it matters in THIS match, and ends with the result it keeps alive (home win / draw / away win). "
                "POINTS FROM THE STATISTICS are ready-made reasons: take the one or two that matter most, put them in your own words and keep the outcome each one gives; build no other reason on xG, ratings or averages. If neither RECORDS COMPARED nor the articles have a regular out for a team, its absentees are not a reason and never 'key'. Who is ahead on a measure is written in RECORDS COMPARED: copy it. Get the direction right: a player missing weakens HIS OWN team, so it keeps the draw or the OPPONENT's win alive, never his own team's win. A reason must say why the stronger side may NOT win; a fact that favours it belongs in the verdict.\n"
                "**Team news: HOME TEAM NAME** - at most 6 bullets in the order the FACTS list the players (the first ones matter most; never skip one with a quarter or more of the team's minutes, and say if the articles expect him back): name, out / doubtful / back, reason, how key he is (FACTS numbers), and how it is known: (confirmed), (reported), (sources disagree) or (BSD list only). Use no other label. End with its [n]; a bullet without one must be (BSD list only). Leave out anything the NOTES call (unverified), and write no filler bullets.\n"
                "**Team news: AWAY TEAM NAME** - the same.\n"
                "**How they are playing** - one bullet for EACH of the two teams, two or three sentences: how it has been winning or losing (narrowly, late, from behind, against weak or strong sides), what its games at home (home side) or away (visitors) add, and what its PERFORMANCE line says about goals against chances: keep its MORE / about / FEWER exactly. Mostly words; at most two numbers a bullet. "
                "The full game list is printed under your answer, so do not list the games.\n"
                "**Still unknown** - one to three things: the player or lineup to check before kickoff.\n"
                "Rules: cite every web claim as [n]; FACTS need no citation. A rating rank is not a scoring rank. How many wins or defeats were by one goal, who scored first and clean sheets may only be copied from the counted FORM lines. Counts and records may only be copied from the FACTS, never counted or added up yourself, and never say 'all', 'every' or 'always' about goals or games unless the FACTS count it that way. 'stronger/weaker opponent' compares ratings with that team only. Season statistics (minutes, goals, assists, ratings, shares) may ONLY be copied from the FACTS lines under OUT/DOUBTFUL. "
                "A player FACTS marks 'not named in any article found' is (BSD list only) unless the NOTES say otherwise; where FACTS and NOTES conflict about a player, say so. "
                "Keep every fact under its own team: the players of each club are those FACTS list under it. A player's position is the one the FACTS give. PERFORMANCE and xG numbers may only be copied with the same meaning, never calculated or compared with each other. In a game line xG is own side first. Never invent names, quotes, statistics, positions or lineups; if something is not covered write 'not found'. Flag news older than a week. "
                "Do not call a match a derby or a rivalry unless the FACTS say 'local derby' or a source says so. Label anything you infer (inference) and keep it rare. No pick, no tip. Be brief and finish every section.")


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


def provider_list(pack: dict, side: str) -> str:
    n = pack.get("news")
    out = n["absences"][side] if n and n.get("linked") else []
    return "; ".join(f"{a['name']} ({a['availability']}{', ' + a['injury_type'] if a['injury_type'] else ''})" for a in out[:12]) or "none"


def reader_message(pack: dict, side: str, docs: list[dict], max_chars: int, preferred: list[str] = ()) -> str:
    m = pack["match"]
    team, other = m[side], "away" if side == "home" else "home"
    coach = coach_of(pack, side)
    head = (f"TEAM: {team}\nMATCH: {m['home']} (home) vs {m['away']} (away), {m['league'] or ''}, kickoff {m['kickoff'].strftime('%Y-%m-%d %H:%M')} UTC. Today is {datetime.now(timezone.utc).strftime('%Y-%m-%d')}.\n"
            f"PROVIDER LIST of {team}'s absentees: {provider_list(pack, side)}\n"
            + (f"TEAM's CURRENT SQUAD: {', '.join(club_players(pack, side)[:32])}\n" if club_players(pack, side) else "")
            + (f"TEAM's COACH: {coach}\n" if coach else "")
            + (f"NOT TEAM's PLAYERS (they play for the opponent): {', '.join(club_players(pack, other)[:30])}\n" if club_players(pack, other) else "")
            + (f"RECENT RESULTS of {team} (exact): " + "; ".join(f"{e['date']} {e['result']} {e['score']} v {e['opponent']}" for e in _entries(pack, side)[0]) + "\n" if _entries(pack, side)[0] else "")
            + "\nDOCUMENTS:\n")
    budget = max_chars - len(head) - 200
    parts, used = [], 0
    for d in docs:                                   # full pages first (they come first in `docs`), then snippets
        body = strip_market(d.get("page") or d["content"])[0]
        cap = 2400 if d.get("page") else 450
        mark = " OFFICIAL CLUB SITE" if official_site(d["url"], team) else " ESTABLISHED OUTLET" if any(_domain(d["url"]).endswith(p) for p in preferred) else ""
        chunk = f"[{d['n']}] {d['title']} ({d['published'] or 'date unknown'}) {_domain(d['url'])}{mark}\n{body[:cap]}\n"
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
    sources = "\n".join(f"[{d['n']}] {d['title'][:70]} ({d['published'] or 'date unknown'}) {_domain(d['url'])}" for d in docs)[:1700]
    extra = "\n\n".join(f"[{d['n']}] {d['title'][:100]} ({d['published'] or 'date unknown'})\n{strip_market(d['content'])[0][:450]}" for d in followup_docs)[:1200]
    tail = f"\n\nSOURCES:\n{sources}\n\nQuestion: From team news, performances and form alone, how hard is this match to call, and why?"
    no_stats = "" if "most important first" in facts else ("\nNOTE: the FACTS contain NO season statistics for any absentee (minutes, goals, assists, ratings). "
                                                         "Do not state any such numbers; for each absentee write only what the NOTES say and add 'no season stats available'.")
    room = max_chars - len(tail) - len(no_stats) - (len(extra) + 40 if extra else 0)
    notes_cap = min(NOTES_CAP, max(500, room - FACTS_CAP - 60))
    facts_cap = max(1000, room - min(len(notes or "(none)"), notes_cap) - 60)
    body = f"FACTS:\n{facts[:facts_cap]}{no_stats}\n\nNOTES FROM ARTICLES:\n{(notes or '(none)')[:notes_cap]}" + (f"\n\nFOLLOW-UP SEARCH RESULTS:\n{extra}" if extra else "")
    return body[:max_chars - len(tail)] + tail


def unsupported_scores(answer: str, known: str) -> list[str]:
    """Scorelines in the answer that appear nowhere (in either order) in what the model was given."""
    pairs = lambda t: set(re.findall(r"(?<![\d\-–‑.])(\d{1,2})\s?[-–‑]\s?(\d{1,2})(?![\d\-–‑]| ?(?:weeks?|days?|months?|games?|minutes?|players?))", t))
    have = pairs(known)
    return sorted(f"{a}-{b}" for a, b in pairs(answer) if (a, b) not in have and (b, a) not in have)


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
    text = re.sub(r"【([^】]*)】", fix, text)
    return re.sub(r"\[(\d{1,2}(?:\s*[,;‑–-]\s*\d{1,2})+)\]", lambda m: "".join(f"[{n}]" for n in re.findall(r"\d+", m[1])), text)          # [5‑12‑9] -> [5][12][9]


def _plain(text: str) -> str:
    """Lower case without accents, so 'Köln' and 'Koln' are the same name."""
    return "".join(c for c in unicodedata.normalize("NFKD", text or "") if not unicodedata.combining(c)).lower()


# Words that several clubs share: on their own they do not identify one.
SHARED_WORDS = {"city", "united", "town", "club", "real", "manchester", "sheffield", "bristol", "wednesday", "rovers", "county", "football"}
SHORT_NAMES = {"manchester united": ("man utd", "man united"), "manchester city": ("man city",), "sheffield united": ("sheff utd", "sheff united"), "sheffield wednesday": ("sheff wed",)}


def names_team(text: str, team: str) -> bool:
    t, name = _plain(text), _plain(team)
    if name in t or any(x in t for x in SHORT_NAMES.get(name, ())):
        return True
    return any(re.search(rf"\b{re.escape(w)}", t) for w in re.split(r"[^\w]+", name) if len(w) >= 4 and w not in SHARED_WORDS)


def relevant(result: dict, teams: list[str]) -> bool:
    """A search result is kept only if its title or snippet names one of these clubs and it is not about the women's team (cuts unrelated hits)."""
    if MARKET.search(result["title"]):                    # a betting preview, not reporting
        return False
    if WOMEN.search(result["title"]) and not any(WOMEN.search(t) for t in teams):
        return False
    return any(names_team(f"{result['title']} {result['content']}", t) for t in teams)


async def _chat(system: str, user: str, *, max_tokens: int, temperature: float, reasoning: str) -> dict:
    """One model call; if the model spends its whole allowance reasoning and returns nothing, try once more with light reasoning."""
    try:
        return await llm.client.chat(system, user, max_tokens=max_tokens, temperature=temperature, reasoning=reasoning)
    except AiError as exc:
        if "no text" in str(exc):
            logger.info("empty reply at reasoning=%s; asking once more with low", reasoning)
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
        await web_search.ledger.check(13)            # refuse before spending anything if either allowance is short
        await llm.ledger.check(3)
        progress("Gathering each team's form and team news")
        await ensure_fresh(matchup_id, progress)
        pack = await add_performance(await build_pack(matchup_id), progress)
        m = pack["match"]
        media = local_media.media_for(m["league"])
        pref = preferred_domains() + (media["outlets"] if media else [])
        plan = search_plan(pack)

        docs: dict[str, dict] = {}
        number = itertools.count(1)
        skipped = []                                 # pages that turned out to be old or about another team
        errors, warnings, credits = [], [], 0
        if not form_section(pack):
            warnings.append("no game-by-game form could be loaded" + ("" if pack["linked"] else " because this match is not linked to BSD (link it in the match panel)") + ", so the form part rests on the articles only")

        def add(found: list[dict], side: str | None) -> list[dict]:
            """Keep new, relevant results, each club within its own quota (previews count for both)."""
            new, limit = [], MAX_PER_SIDE if side else MAX_SHARED
            for r in found:
                if r["url"] in docs or sum(1 for d in docs.values() if d["side"] == side) >= limit or not relevant(r, [m[side]] if side else [m["home"], m["away"]]):
                    continue
                docs[r["url"]] = {**r, "n": next(number), "page": None, "side": side}
                new.append(docs[r["url"]])
            return new

        def about(side: str) -> list[dict]:
            return [d for d in docs.values() if d["side"] == side or (d["side"] is None and relevant(d, [m[side]]))]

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
            add(found, q["side"])
        if not docs:
            raise AiError("no web results could be fetched" + (f" ({errors[0]})" if errors else "") + "; nothing was sent to the AI")

        for side in ("home", "away"):
            chosen = [d for d in rank_for_reading(about(side), m[side], pref) if d["page"] is None]
            if not chosen:
                continue
            progress(f"Reading the most useful articles about {m[side]}")
            try:
                pages = await web_search.client.extract([d["url"] for d in chosen], f"{m[side]} injuries suspensions doubtful returning predicted lineup press conference")
                credits += -(-len(chosen) // 5)
                for pg in pages:
                    if pg["url"] in docs:
                        docs[pg["url"]]["page"] = pg["content"]
            except AiError as exc:
                errors.append(str(exc))
            other = "away" if side == "home" else "home"
            for d in chosen:
                if d["side"] == side and looks_old(d, club_players(pack, side), coach_of(pack, side)):
                    if relevant(d, [m[other]]) and not looks_old(d, club_players(pack, other), coach_of(pack, other)):
                        d["side"] = other                      # a page about the opponent that this club's search brought up
                        continue
                    del docs[d["url"]]
                    skipped.append({"title": d["title"], "url": d["url"]})
                    logger.info("not used, names almost none of %s's current players: %s", m[side], d["url"])
        read = sum(1 for d in docs.values() if d["page"])

        step_name = [""]

        def waiting(sec):
            progress(step_name[0], f"waiting {sec:.0f} s for the model's per-minute limit")
        llm.client.on_wait = waiting
        notes_by, followups, usage = {}, [], {}
        follow_docs: list[dict] = []
        try:
            for side in ("home", "away"):
                own = sorted(about(side), key=lambda d: (d["page"] is None, d["side"] is None, d["n"]))      # full pages first, then this club's own results
                if not own:
                    notes_by[side] = "- no article about this club was found"
                    warnings.append(f"no recent article about {m[side]} was found")
                    continue
                step_name[0] = f"Taking notes on {m[side]}"
                progress(step_name[0])
                rd = await _chat(READER_SYSTEM, reader_message(pack, side, own, READER_CHARS, pref), max_tokens=1500, temperature=0.1, reasoning="low")
                usage[f"reader_{side}"] = rd.get("usage")
                notes, queries = parse_reader(strip_market(clean_answer(rd["text"]))[0])
                notes, _ = drop_wrong_club(notes, pack, side)
                notes_by[side] = notes or "- nothing usable was found in the articles"
                if rd.get("truncated"):
                    warnings.append(f"the model's notes on {m[side]} were cut off at its length limit; some details may be missing")
                for fq in queries:
                    progress(f"Following up on {m[side]}")
                    try:
                        found = await web_search.client.search(fq, topic="news", time_range="week", max_results=3)
                    except AiError as exc:
                        errors.append(str(exc))
                        break
                    credits += 1
                    followups.append(fq)
                    new = [r for r in found if r["url"] not in docs and relevant(r, [m[side]])][:2]
                    for r in new:                                 # follow-ups answer a named doubt, so they are kept beyond the club's quota
                        docs[r["url"]] = {**r, "n": next(number), "page": None, "side": side}
                        follow_docs.append(docs[r["url"]])
            all_docs = list(docs.values())
            pack["article_changes"] = article_changes(pack, notes_by)
            facts = render_facts(pack, docs=all_docs)
            if len(facts) > FACTS_CAP:                   # keep the notes and sources from being crowded out: the compact form of the facts
                facts = render_facts(pack, compact=True, docs=all_docs)
            cap = NOTES_CAP // 2 - 40
            notes = "\n\n".join(f"{m[side].upper()} ({side} side):\n{notes_by[side][:cap]}" for side in ("home", "away"))
            full_notes = "\n\n".join(f"#### {m[side]}\n{notes_by[side]}" for side in ("home", "away"))
            step_name[0] = "Writing the verdict"
            progress(step_name[0])
            room = min(SYNTH_CHARS, (llm.client.tpm - WRITER_TOKENS - 60) * 3 - len(SYNTH_SYSTEM))          # a lower GROQ_TPM shortens the message instead of stopping the run
            used = _cited(notes) | {d["n"] for d in follow_docs}
            ask = synth_message(facts, notes, [d for d in all_docs if d["n"] in used] or all_docs, follow_docs, room)
            known = "\n".join([facts] + [f"{d['title']} {d['page'] or ''} {d['content']}" for d in all_docs] + [team_research.game_line(e) for x in ("home", "away") for part in _entries(pack, x) for e in part])

            def problems(text):
                return (affected_problems(text, pack) + tough_problems(text, pack) + one_team_left_out(text, pack) + [f"season statistic not in the FACTS: {x}" for x in unsupported_stats(text, facts)] + [f"score found in none of the sources: {x}" for x in unsupported_scores(text, known)]
                        + [f"share or total found in none of the sources, never add players together: {x}" for x in unsupported_shares(text, known)]
                        + [f"number found in none of the sources, copy numbers and never calculate them: {x}" for x in unsupported_decimals(text, known)]
                        + wrong_comparisons(text, pack, known) + false_margin_claims(text, pack) + backwards_reasons(text, pack) + [f"this player is at the other club: {x}" for x in fix_team_sections(text, pack)[1]])
            out = await _chat(SYNTH_SYSTEM, ask, max_tokens=WRITER_TOKENS, temperature=0.2, reasoning=settings.groq_reasoning)
            if out.get("truncated") and settings.groq_reasoning != "low":      # cut off (reasoning used the budget): once more with light reasoning
                progress(step_name[0], "the first attempt was cut off; trying again")
                out = await _chat(SYNTH_SYSTEM, ask, max_tokens=WRITER_TOKENS, temperature=0.2, reasoning="low")
            wrong = problems(clean_answer(out["text"]))
            if wrong and not out.get("truncated"):          # one rewrite with the errors this code found; kept only if it has fewer
                step_name[0] = "Correcting the verdict"
                progress(step_name[0], f"{len(wrong)} error(s) found by the tool's checks")
                try:
                    tail = "\n\nYour first attempt had these errors; write the whole answer again without them:\n- " + "\n- ".join(x[:160] for x in wrong[:5])
                    second = await _chat(SYNTH_SYSTEM, ask[: room - len(tail)] + tail if len(ask) + len(tail) > room else ask + tail, max_tokens=WRITER_TOKENS, temperature=0.2, reasoning="low")
                    if not second.get("truncated") and len(problems(clean_answer(second["text"]))) < len(wrong):
                        out = second
                except AiError as exc:
                    errors.append(str(exc))
        finally:
            llm.client.on_wait = None
        usage.update(writer=out.get("usage"), style=STYLE)
        verdict, cut = strip_answer(clean_answer(out["text"]))
        verdict = re.sub(r" ?\[(?:FA|F|FACTS?)\](?: ?\(derived from[^)]*\))?", "", verdict)
        verdict = tidy_emphasis(drop_labels(verdict))
        verdict, moved = fix_team_sections(verdict, pack, all_docs)
        verdict = re.sub(r"\(named\)", "(reported)", re.sub(r"\(conflict\)", "(sources disagree)", re.sub(r"\((?:facts|bsd|bsd list)\)", "(BSD list only)", verdict, flags=re.I), flags=re.I), flags=re.I)
        if cut or moved:
            logger.info("removed from the answer for %s: %s betting sentence(s), wrong-club lines %s", matchup_id, cut, moved)
        warnings.extend("check the AI's view of the more affected team: " + x for x in affected_problems(verdict, pack) if affected_side(verdict, pack))
        if TOUGH.search(verdict):
            warnings.extend("check the part about the bookie: " + x for x in tough_problems(verdict, pack))
        verdict = ensure_tough(ensure_affected(verdict, pack), pack)
        fake = unsupported_stats(verdict, facts)
        unsure = [x for x in moved if x.endswith(("squad data)", "no article given)"))]
        if unsure:
            warnings.append("left out of the team news as unverified: " + "; ".join(re.sub(r"^[-*•\s]+", "", x).replace("**", "") for x in unsure[:4]))
        if fake:
            warnings.append("the answer quotes season statistics that this tool did not supply (" + ", ".join(fake[:6]) + "); treat those figures as unreliable")
        odd = unsupported_scores(verdict, known)
        if odd:
            warnings.append("the answer quotes scores found in none of its sources (" + ", ".join(odd[:6]) + "); check them against the game list")
        shares = unsupported_shares(verdict, known)
        if shares:
            warnings.append("the answer quotes shares or totals found in none of its sources (" + ", ".join(shares[:6]) + ")")
        made_up = unsupported_decimals(verdict, known)
        if made_up:
            warnings.append("the answer quotes numbers found in none of its sources (" + ", ".join(made_up[:6]) + ")")
        warnings.extend("wrong claim in the answer: " + x for x in false_margin_claims(verdict, pack) + wrong_comparisons(verdict, pack, known))
        warnings.extend("a reason in the answer is the wrong way round: " + x for x in backwards_reasons(verdict, pack))
        answer = "\n\n".join(x for x in (verdict.strip(), burden_section(pack), tough_section(pack), absentee_section(pack, all_docs), performance_section(pack), form_section(pack)) if x)
        cited = _cited(verdict)
        sources = [{"n": d["n"], "title": d["title"], "url": d["url"], "published": d["published"], "cited": d["n"] in cited, "read_in_full": d["page"] is not None}
                   for d in all_docs]
        created = await store_brief(matchup_id, out["model"], answer, sources, [q["q"] for q in plan] + followups, usage, full_notes)
        return {"answer": answer, "notes": full_notes, "sources": sources, "model": out["model"], "searches_used": credits, "pages_read": read, "followups": followups, "skipped": skipped,
                "search_errors": errors, "warnings": warnings + (["the answer was cut off at the model's length limit"] if out.get("truncated") else []), "usage": usage, "created_at": created or datetime.now(timezone.utc).isoformat(), "stored": created is not None}


# ---- background job: the run takes 2-3 minutes (the model's per-minute token limit makes the calls wait), so the page starts it and polls.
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
    usage = _loads(r["usage"]) or {}
    return {"answer": r["answer"], "sources": sources or [], "model": r["model"], "created_at": r["created_at"].isoformat(), "notes": r["notes"], "outdated": usage.get("style") != STYLE}


async def status() -> dict:
    return {"tavily": {"configured": web_search.client.configured, **await web_search.ledger.snapshot()},
            "groq": {"configured": llm.client.configured, "model": settings.groq_model, **await llm.ledger.snapshot(), "tokens": await llm.token_ledger.snapshot()},
            "ai_ready": web_search.client.configured and llm.client.configured}
