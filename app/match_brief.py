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
import logging
import re
from datetime import datetime, timezone

from app import ai_budget, bsd_extra, bsd_service, db, llm, web_search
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


def render_facts(pack: dict) -> str:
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
            for line in (_form_line(home, ctx.get("form_home")), _form_line(away, ctx.get("form_away"))):
                if line:
                    L.append("FORM " + line)
            h = ctx.get("h2h")
            if h:
                L.append(f"HEAD TO HEAD: {h['meetings']} meetings; {home} won {h['home_wins']}, drawn {h['draws']}, {away} won {h['away_wins']}"
                         + (f"; {h['avg_goals']:.1f} goals a match" if h.get("avg_goals") else "")
                         + ("; recent: " + "; ".join(f"{r['date']} {r['home']} {r['score']}" for r in h["recent"][:3]) if h["recent"] else ""))
    n = pack["news"]
    if n and n.get("linked"):
        for side, name in (("home", home), ("away", away)):
            out = n["absences"][side]
            if out:
                L.append(f"OUT/DOUBTFUL for {name} (BSD squad data, club's current list): " + "; ".join(
                    f"{a['name']} ({a['availability']}{', ' + a['injury_type'] if a['injury_type'] else ''}{', back about ' + a['expected_return'] if a['expected_return'] else ''})"
                    for a in out))
            elif n.get("checked_at"):
                L.append(f"OUT/DOUBTFUL for {name}: nobody listed")
        lu = n.get("lineups")
        if lu and lu.get("status") != "unavailable":
            L.append(f"LINEUPS: {lu['status']}" + (" (BSD's prediction, not official)" if lu["status"] == "predicted" else "")
                     + "".join(f"; {nm} {lu[sd]['formation']}" for sd, nm in (("home", home), ("away", away)) if lu.get(sd) and lu[sd].get("formation")))
    return "\n".join(L)


TASK = """Task: explain what makes this game hard (or easier) to bet on. Cover, with a source and date for anything taken from the web:
1. What the price is reflecting: team strength, home advantage, and anything else visible (for example a team in poor form overall that is hard to beat at home).
2. Recent form overall and at home / away; goals scored and conceded.
3. Injuries, suspensions and the likely lineup; rotation risk (fixture congestion, cup ties), stakes and motivation, manager changes.
4. Venue, weather, pitch, travel and referee if they matter.
5. Where the data above disagrees with itself or with the news (for example the market views split, or a predicted lineup missing key players).
6. What is still uncertain.
(In my own small test of 58 matches Pinnacle's price followed team strength plus home advantage, and recent form added nothing detectable, so treat any claim that the price "reflects form" with caution unless you find evidence.)
Rules: keep three things apart - "from the data above", "from the web (source + date)" and "my inference". Do not invent facts or statistics; if you cannot find something, say so. Give no pick and no certainty: this is for understanding the situation."""


def gemini_prompt(facts: str) -> str:
    return ("I am judging how hard a football match is to bet on. Below is data from my own tracking tool (Pinnacle prices, other market views, "
            "team news, form). Use it, and use web search for anything newer or missing.\n\n" + facts + "\n\n" + TASK)


def round_prompt(blocks: list[str], label: str | None) -> str:
    body = "\n\n".join(f"--- MATCH {i} ---\n{b}" for i, b in enumerate(blocks, 1))
    return (f"I am judging a round of football matches ({label or 'current round'}), {len(blocks)} in all. Below is data from my own tracking tool for each match "
            "(Pinnacle prices, other market views, team news, form). Use it, and use web search for anything newer or missing.\n\n" + body +
            "\n\nTask: for EACH match give a short entry (about 100 words): a difficulty rating (low / medium / high) and the main reasons, covering what the price is "
            "reflecting (strength, home advantage, venue form), injuries and likely lineup, rotation/stakes/motivation, anything in the data that disagrees with the news, "
            "and what is uncertain. Then list the matches from hardest to easiest to read. Cite a source and date for anything from the web. "
            "Keep three things apart: from the data above, from the web, and your inference. Do not invent facts; say when you cannot find something. Give no picks and no certainty.")


# ------------------------------------------------------------------------------------------ Ask AI
def search_queries(pack: dict) -> list[dict]:
    m = pack["match"]
    h, a, lg = m["home"], m["away"], (m["league"] or "").split(" - ")[-1]
    return [
        {"q": f"{h} vs {a} preview predicted lineup injuries {lg}".strip(), "topic": "news", "time_range": "week"},
        {"q": f"{h} team news injuries suspensions", "topic": "news", "time_range": "week"},
        {"q": f"{a} team news injuries suspensions", "topic": "news", "time_range": "week"},
        {"q": f"{h} vs {a} stakes standings rotation fixture congestion form", "topic": "news", "time_range": "month"},
    ]


SYSTEM = ("You are a careful football analyst helping someone understand a match before betting. You receive FACTS from their tracking tool and numbered WEB RESULTS "
          "with publication dates. Explain what makes this match hard (or easier) to bet on: what the price reflects (strength, home advantage, venue form), recent form, "
          "injuries and likely lineup, stakes / rotation / motivation, venue and weather, where sources disagree, and what is uncertain.\n"
          "Rules: use ONLY the FACTS and WEB RESULTS. Cite every web claim as [n] with the result's number. If a topic is not covered, write 'not found'. "
          "Say so when a web item is older than a week. Never invent statistics, quotes or lineups. Give no pick, no tip and no confidence level. "
          "Note: in the tool owner's own small test (58 matches), Pinnacle's price followed team strength plus home advantage and recent form added nothing detectable, "
          "so do not claim the price 'reflects form' unless a source or the facts show it. "
          "Keep it under 300 words, with short headings and bullets.")


def clean_answer(text: str) -> str:
    """Models sometimes write citations as 【5】 or 【FACTS】; show them as [5] / (facts) so the page can link them."""
    text = re.sub(r"【\s*(\d{1,2})[^】]*】", r"[\1]", text)
    return re.sub(r"【\s*FACTS?\s*】", "(facts)", text, flags=re.I)


def build_messages(facts: str, results: list[dict], max_chars: int) -> tuple[str, str]:
    """User message = facts + numbered results, shortened (snippets first) to fit the token allowance."""
    snippet = 700
    while True:
        web = "\n\n".join(f"[{r['n']}] {r['title']} ({r['published'] or 'date unknown'}) {r['url']}\n{r['content'][:snippet]}" for r in results) or "(no web results were found)"
        user = f"FACTS:\n{facts}\n\nWEB RESULTS:\n{web}\n\nQuestion: What makes this game hard to bet on?"
        if len(user) <= max_chars or snippet <= 150:
            return SYSTEM, user[:max_chars]
        snippet -= 150


def _team_words(name: str) -> list[str]:
    words = [w.lower() for w in re.split(r"[^\w]+", name) if len(w) >= 4 and w.lower() not in {"city", "united", "town", "club"}]
    return words or [name.lower()]


def relevant(result: dict, pack: dict) -> bool:
    """A search result is kept only if its title or snippet names one of the two teams (cuts unrelated hits)."""
    text = f"{result['title']} {result['content']}".lower()
    m = pack["match"]
    return any(w in text for team in (m["home"], m["away"]) for w in _team_words(team))


_lock = asyncio.Lock()


async def ask(matchup_id: int) -> dict:
    """Run the searches and the model for one match (spends Tavily credits and one Groq request). One at a time."""
    if not web_search.client.configured:
        raise AiError("TAVILY_API_KEY is not set on the server")
    if not llm.client.configured:
        raise AiError("GROQ_API_KEY is not set on the server")
    if _lock.locked():
        raise AiError("an AI question is already running; wait for it to finish")
    async with _lock:
        pack = await build_pack(matchup_id)
        facts = render_facts(pack)
        results, seen, errors, used = [], set(), [], 0
        queries = search_queries(pack)
        await web_search.ledger.check(len(queries))      # refuse before spending anything if either allowance is short
        await llm.ledger.check(1)
        for q in queries:
            try:
                found = await web_search.client.search(q["q"], topic=q["topic"], time_range=q["time_range"], max_results=4)
            except AiError as exc:
                errors.append(str(exc))
                if "rejected the key" in str(exc) or "cap" in str(exc) or "limit" in str(exc):
                    break
                continue
            used += 1
            for r in found:
                if r["url"] in seen or len(results) >= 10 or not relevant(r, pack):
                    continue
                seen.add(r["url"])
                results.append({**r, "n": len(results) + 1})
        if not results:
            raise AiError("no web results could be fetched" + (f" ({errors[0]})" if errors else "") + "; nothing was sent to the AI")
        system, user = build_messages(facts, results, settings.ai_max_prompt_chars)
        out = await llm.client.chat(system, user)
        out["text"] = clean_answer(out["text"])
        sources = [{k: r[k] for k in ("n", "title", "url", "published")} for r in results]
        created = None
        try:
            row = await db.fetchrow(
                """insert into ai_briefs (matchup_id, model, answer, sources, queries, usage) values ($1,$2,$3,$4,$5,$6) returning created_at""",
                matchup_id, out["model"], out["text"], json.dumps(sources), json.dumps([q["q"] for q in queries]), json.dumps(out["usage"]))
            created = row["created_at"].isoformat() if row else None
        except Exception:                # the answer cost credits: show it even if it could not be stored
            logger.exception("could not store the AI answer for %s", matchup_id)
        return {"answer": out["text"], "sources": sources, "model": out["model"], "searches_used": used, "search_errors": errors,
                "usage": out["usage"], "created_at": created or datetime.now(timezone.utc).isoformat(), "stored": created is not None}


async def latest(matchup_id: int) -> dict | None:
    r = await db.fetchrow("select created_at, model, answer, sources, usage from ai_briefs where matchup_id = $1 order by created_at desc limit 1", matchup_id)
    if r is None:
        return None
    sources = json.loads(r["sources"]) if isinstance(r["sources"], str) else r["sources"]
    return {"answer": r["answer"], "sources": sources or [], "model": r["model"], "created_at": r["created_at"].isoformat()}


async def status() -> dict:
    return {"tavily": {"configured": web_search.client.configured, **await web_search.ledger.snapshot()},
            "groq": {"configured": llm.client.configured, "model": settings.groq_model, **await llm.ledger.snapshot()},
            "ai_ready": web_search.client.configured and llm.client.configured}
