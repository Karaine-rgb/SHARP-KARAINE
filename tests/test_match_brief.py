import asyncio
import json
import re
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import ai_budget, brief_api, llm, match_brief, web_search
from app.ai_budget import AiBudgetExceeded, AiError, UsageLedger

NOW = datetime.now(timezone.utc)
KO = NOW + timedelta(hours=6)


class Store:
    def __init__(self):
        self.rows = []

    async def sum_since(self, provider, since):
        return sum(u for p, t, u in self.rows if p == provider and t >= since)

    async def log(self, provider, units, ok, note):
        self.rows.append((provider, datetime.now(timezone.utc), units))


def ledger(provider="p", **kw):
    return UsageLedger(provider, "units", store=Store(), **kw)


# ----------------------------------------------------------------------------------------------- ledger
@pytest.mark.asyncio
async def test_ledger_caps_gap_and_block():
    lg = ledger(monthly_cap=3)
    await lg.reserve(2)
    await lg.check(1)
    with pytest.raises(AiBudgetExceeded, match="cap of 3"):
        await lg.check(2)
    await lg.reserve(1)
    with pytest.raises(AiBudgetExceeded):
        await lg.reserve(1)
    assert (await lg.snapshot())["remaining"] == 0

    t = [100.0]
    g = ledger(daily_cap=10, min_gap_s=7.0, clock=lambda: t[0])
    await g.reserve(1)
    with pytest.raises(AiError, match="wait"):
        await g.reserve(1)
    t[0] += 8
    await g.reserve(1)
    g.block("key rejected")
    with pytest.raises(AiError, match="key rejected"):
        await g.check(1)


@pytest.mark.asyncio
async def test_ledger_counts_only_the_current_period():
    lg = ledger(monthly_cap=5)
    lg.store.rows.append(("p", NOW - timedelta(days=40), 5))        # last month's spend does not count
    assert (await lg.snapshot())["used"] == 0


# ----------------------------------------------------------------------------------------------- clients
def tavily(handler, **kw):
    lg = ledger("tavily", monthly_cap=kw.pop("cap", 900))
    return web_search.TavilyClient("tvly-key", lg, "https://tav.test", transport=httpx.MockTransport(handler)), lg


@pytest.mark.asyncio
async def test_tavily_search_request_and_parsing():
    seen = {}

    def handler(req):
        seen["auth"], seen["body"] = req.headers["authorization"], json.loads(req.content)
        return httpx.Response(200, json={"results": [
            {"title": "A", "url": "https://a.test/1", "content": "x" * 2000, "published_date": "2026-12-18"},
            {"title": "no content", "url": "https://a.test/2", "content": ""},
            {"title": "B", "url": "https://b.test/1", "content": "b text", "published_date": None}]})
    c, lg = tavily(handler)
    out = await c.search("Liverpool team news", time_range="week", max_results=4)
    assert seen["auth"] == "Bearer tvly-key" and seen["body"]["search_depth"] == "basic" and seen["body"]["topic"] == "news"
    assert seen["body"]["time_range"] == "week" and seen["body"]["include_published_date"] is True and seen["body"]["max_results"] == 4
    assert [r["url"] for r in out] == ["https://a.test/1", "https://b.test/1"] and len(out[0]["content"]) == web_search.MAX_SNIPPET
    assert out[0]["published"] == "2026-12-18" and out[1]["published"] is None
    assert (await lg.snapshot())["used"] == 1
    assert seen["body"]["exclude_domains"] == web_search.EXCLUDE_DOMAINS and "tavily.com" in web_search.EXCLUDE_DOMAINS


def test_dates_are_shown_as_plain_dates():
    assert web_search.iso_date("Wed, 16 Dec 2026 06:03:00 GMT") == "2026-12-16"
    assert web_search.iso_date("2026-12-18T10:00:00Z") == "2026-12-18" and web_search.iso_date("2026-12-18") == "2026-12-18"
    assert web_search.iso_date(None) is None and web_search.iso_date("") is None


def test_results_must_name_one_of_the_teams():
    r = lambda title, content="": match_brief.relevant({"title": title, "content": content}, ["Manchester City", "Tottenham"])
    assert r("Man City injury update") and r("t", "Tottenham injuries") and r("Manchester City v Hull")
    assert not r("Manchester United transfer news") and not r("Leeds City council") and not r("El Puerto de Mexico", "department store")
    assert not r("Tottenham v Hull prediction, odds and betting tips")
    assert not r("Tottenham Women reach the final") and not r("Barcelona open Copa de la Reina defence")         # the men's match only
    assert match_brief.relevant({"title": "1. FC Köln: Ausfälle", "content": ""}, ["FC Koln"])


@pytest.mark.asyncio
async def test_tavily_errors_and_key_rejection():
    c, lg = tavily(lambda r: httpx.Response(401, json={"detail": {"error": "Unauthorized"}}))
    with pytest.raises(AiError, match="rejected the key"):
        await c.search("q")
    with pytest.raises(AiError, match="rejected the key"):            # blocked: no further request is made
        await c.search("q")
    assert (await lg.snapshot())["used"] == 1
    c, _ = tavily(lambda r: httpx.Response(432, json={"detail": {"error": "plan limit"}}))
    with pytest.raises(AiError, match="limit is reached"):
        await c.search("q")
    c, _ = tavily(lambda r: httpx.Response(500, text="boom"))
    with pytest.raises(AiError, match="HTTP 500"):
        await c.search("q")
    c, _ = tavily(lambda r: httpx.Response(200, json={}), cap=1)
    await c.search("q")
    with pytest.raises(AiBudgetExceeded):
        await c.search("q")
    unset = web_search.TavilyClient("", ledger(), "https://tav.test")
    with pytest.raises(AiError, match="TAVILY_API_KEY"):
        await unset.search("q")


class Clock:
    """Fake time for the pacing logic: sleeping just advances it."""
    def __init__(self):
        self.t, self.slept = 1000.0, []

    def now(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


def groq(handler, model="openai/gpt-oss-120b", clock=None, tokens=None, **kw):
    lg = ledger("groq", daily_cap=kw.pop("cap", 80))
    clock = clock or Clock()
    c = llm.GroqClient("gsk-key", model, lg, "https://groq.test/openai/v1", transport=httpx.MockTransport(handler), token_ledger=tokens,
                       tpm=kw.pop("tpm", 7000), min_gap_s=kw.pop("min_gap_s", 7.0), sleep=clock.sleep, clock=clock.now)
    c.test_clock = clock
    return c, lg


@pytest.mark.asyncio
async def test_groq_request_shape_and_result():
    seen = {}

    def handler(req):
        seen["url"], seen["auth"], seen["body"] = str(req.url), req.headers["authorization"], json.loads(req.content)
        return httpx.Response(200, json={"model": "openai/gpt-oss-120b", "choices": [{"message": {"content": " Answer [1] "}}],
                                         "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}})
    c, lg = groq(handler)
    out = await c.chat("sys", "user")
    assert seen["url"] == "https://groq.test/openai/v1/chat/completions" and seen["auth"] == "Bearer gsk-key"
    assert seen["body"]["max_completion_tokens"] == 1400 and seen["body"]["reasoning_effort"] == "low" and seen["body"]["messages"][0] == {"role": "system", "content": "sys"}
    assert out["text"] == "Answer [1]" and out["usage"]["total_tokens"] == 150
    await c.chat("sys", "user", reasoning="high")
    assert seen["body"]["reasoning_effort"] == "high"
    c2, _ = groq(handler, model="llama-3.3-70b-versatile")
    await c2.chat("s", "u")
    assert "reasoning_effort" not in seen["body"]


@pytest.mark.asyncio
async def test_groq_failures():
    c, _ = groq(lambda r: httpx.Response(200, json={"choices": [{"message": {"content": None}}]}))
    with pytest.raises(AiError, match="no text"):
        await c.chat("s", "u")
    c, _ = groq(lambda r: httpx.Response(429, headers={"retry-after": "12"}, json={"error": {"message": "slow down"}}))
    with pytest.raises(AiError, match="429.*retry in 12 s.*slow down"):
        await c.chat("s", "u")
    c, lg = groq(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}}))
    with pytest.raises(AiError, match="rejected the key"):
        await c.chat("s", "u")
    assert lg.blocked
    c, _ = groq(lambda r: httpx.Response(400, json={"error": {"message": "reasoning_effort invalid"}}))
    with pytest.raises(AiError, match="HTTP 400.*reasoning_effort"):
        await c.chat("s", "u")


# ----------------------------------------------------------------------------------------------- facts and prompts
def fake_pack(**over):
    pack = {"match": {"id": 7, "home": "Liverpool", "away": "Tottenham", "league": "England - Premier League", "kickoff": KO, "round": "R1"}, "linked": True,
            "context": {"form_home": {"matches": 5, "form": "WDLLW", "won": 2, "drawn": 1, "lost": 2, "goals_for": 7, "goals_against": 8, "points_per_match": 1.4}, "form_away": None, "situation": None, "research": None},
            "news": {"linked": True, "checked_at": "2026-12-27T05:00:00+00:00", "absences": {"home": [{"player_id": 90, "name": "Hurt D", "availability": "injured", "injury_type": "Knee", "expected_return": "2027-01-10"}], "away": []},
                     "lineups": {"status": "predicted", "home": {"formation": "4-3-3", "starters": [{"name": "Keeper One"}, {"name": "Hurt D"}]}, "away": None}}}
    pack.update(over)
    return pack


NO_PRICES = ("pinnacle", "handicap", "steam", "polymarket", "favourite", "fair prob", "margin", "uncertainty signal", "kelly", "jackpot")


def test_render_facts_carries_team_news_and_form():
    t = match_brief.render_facts(fake_pack())
    for needle in ("Liverpool (home) vs Tottenham (away)", "FORM Liverpool: WDLLW", "FORM Tottenham: not available in this tool", "OUT/DOUBTFUL for Liverpool", "Hurt D (injured, Knee, back about 2027-01-10)",
                   "CONFLICT: also in the listed starting XI", "OUT/DOUBTFUL for Tottenham: nobody listed", "PREDICTED XI (by BSD, not official) Liverpool: 4-3-3 Keeper One, Hurt D"):
        assert needle in t, needle
    assert "None" not in t


def test_no_price_of_any_kind_reaches_the_prompts():
    """The point of this panel: the user already sees the market figures, so none may be in the data or asked for."""
    pack = fake_pack()
    pack["context"]["situation"] = SITUATION
    for facts in (match_brief.render_facts(pack), match_brief.render_facts(pack, compact=True)):
        assert not [w for w in NO_PRICES if w in facts.lower()] and "%" not in facts
    # the instructions name prices only to forbid them
    for text in (match_brief.gemini_prompt("X"), match_brief.round_prompt(["X"], "R1"), match_brief.SYNTH_SYSTEM):
        assert not re.search(r"pinnacle|steam|polymarket", text, re.I) and text.lower().count("handicap") == 1
        assert re.search(r"(?:do not use or|never) mention odds, prices", text, re.I)


@pytest.mark.asyncio
async def test_build_pack_reads_no_market_table(monkeypatch):
    queries = []

    class DB:
        async def fetchrow(self, q, *p):
            queries.append(" ".join(q.split()))
            if "from matchups" in q:
                return {"id": 7, "home_team": "A", "away_team": "B", "league_name": None, "start_time": KO, "mjp_round_label": "R"}
            return {"form_home": json.dumps({"form": "W"}), "form_away": None, "situation": None, "research": None}

    async def news(mid):
        return {"linked": True, "checked_at": None, "absences": {"home": [], "away": []}, "lineups": None}
    monkeypatch.setattr(match_brief, "db", DB())
    monkeypatch.setattr(match_brief.bsd_service, "news_panel", news)
    pack = await match_brief.build_pack(7)
    assert set(pack) == {"match", "linked", "context", "news"} and pack["linked"] and pack["context"]["form_home"] == {"form": "W"}
    assert not any(t in q for q in queries for t in ("odds", "snapshot", "handicap", "market_views"))


def test_render_facts_with_little_data():
    t = match_brief.render_facts(fake_pack(linked=False, context=None, news=None))
    assert t.startswith("MATCH: Liverpool (home) vs Tottenham (away)") and "TEAM NEWS LIST: none stored" in t and "FORM Liverpool: not available" in t and "None" not in t


def test_prompts_keep_the_rules():
    facts = match_brief.render_facts(fake_pack())
    g = match_brief.gemini_prompt(facts)
    assert facts in g and "use web search" in g and "Do not invent facts" in g and "No pick" in g and "purely from team news, performances and form" in g
    r = match_brief.round_prompt([facts, facts], "R1")
    assert "--- MATCH 2 ---" in r and "2 in all" in r and "hardest to easiest" in r and "Give no picks" in r and "purely from team news, performances and form" in r


# ----------------------------------------------------------------------------------------------- facts: the situation
SITUATION = {"round": "Round 16", "derby": False, "neutral": False, "travel_km": 283, "pitch": None,
             "weather": {"description": "rain", "temperature_c": 13, "wind": 20.7}, "coaches": {"home": {"name": "Coach A", "style": "attacking", "formation": "4-2-3-1"}, "away": {"name": "Coach B", "style": None, "formation": None}},
             "table": {"home": {"position": 4, "played": 15, "points": 26, "gd": 6, "form": "DLWDW", "zone": "Champions League"}, "away": {"position": 12, "played": 15, "points": 20, "gd": 1, "form": "LDDWW", "zone": None}, "zones": []},
             "schedule": {"home": {"last": [{"date": "2026-12-12", "opponent": "Leeds", "home": True, "competition": "league", "round": None, "days": -7.1, "result": "D 0-0"},
                                            {"date": "2026-12-16", "opponent": "Cup Rivals", "home": True, "competition": "League Cup", "round": "Quarterfinals", "days": -3.0, "result": "W 4-2"}],
                                   "next": [{"date": "2026-12-26", "opponent": "Hull", "home": False, "competition": "league", "round": None, "days": 7.0}]},
                          "away": {"last": [], "next": []}},
             "referee": {"name": "Ref Eree", "matches": 110, "yellow": 4.42, "red": 0.19, "goals": 2.65, "fouls": 22.9}}


def test_render_facts_includes_the_situation():
    pack = fake_pack()
    pack["context"]["situation"] = SITUATION
    t = match_brief.render_facts(pack)
    for needle in ("OCCASION: Round 16", "COACHES: Liverpool: Coach A (usually 4-2-3-1); Tottenham: Coach B",
                   "TABLE Liverpool: position 4, 26 pts from 15, goal difference +6, in the Champions League places", "TABLE Tottenham: position 12",
                   "SCHEDULE Liverpool (3.0 days of rest before this match): last game: 2026-12-16 Cup Rivals (H) W 4-2 [League Cup, Quarterfinals] | next: 2026-12-26 Hull (A) in 7 d",
                   "RECORDS COMPARED (Liverpool v Tottenham; each side's own games, not meetings between them): league points a game 1.73 v 1.33 (Liverpool ahead). Liverpool is ahead on every measure."):
        assert needle in t, needle
    assert "SCHEDULE Tottenham" not in t and "None" not in t and "Ref Eree" not in t and "rain" not in t


# ----------------------------------------------------------------------------------------------- accuracy checks made by code
def squad_pack():
    pack = fake_pack()
    mk = lambda names: [{"id": i, "name": n, "apps": 10, "min": 900, "goals": 1, "assists": 0, "rating": 7.0} for i, n in enumerate(names)]
    pack["context"]["research"] = {"form": {}, "squads": {"home": mk(["Joan García", "Kike García", "Pol Lozano"]), "away": mk(["Roony Bardghji", "Gerard Martín", "Eric García"])}}
    pack["news"]["absences"] = {"home": [{"player_id": 0, "name": "Pol Lozano", "availability": "injured", "injury_type": "Knee", "expected_return": None, "position": "M"}],
                                "away": [{"player_id": 0, "name": "Roony Bardghji", "availability": "injured", "injury_type": None, "expected_return": None}]}
    pack["news"]["lineups"] = None
    return pack


def test_bullets_about_the_other_clubs_players_are_removed():
    """A live run listed a Barcelona player under Espanyol: articles about a match name both teams."""
    pack = squad_pack()
    notes = "- Roony - injured [9]\n- Gerard Martin: suspended [9]\n- Kike García - doubtful [9]\n- García - doubtful [9]\n- Someone New - out [3]\n- Manager said Roony is a threat [2]"
    kept, dropped = match_brief.drop_wrong_club(notes, pack, "home")
    assert dropped == ["- Roony - injured [9]", "- Gerard Martin: suspended [9]"]            # accents ignored; a surname both clubs have is kept
    assert "Kike García" in kept and "- García" in kept and "Someone New" in kept and "Manager said Roony" in kept
    answer = "**Verdict** Hard.\n\n**Team news: LIVERPOOL**\n- Roony – injured [9]\n- Pol Lozano – out [1]\n\n**Team news: Tottenham**\n- Roony – injured [9]\n- **Pol Lozano** – out [1]\n\n**Still unknown**\n- Roony"
    fixed, dropped = match_brief.fix_team_sections(answer, pack)
    assert len(dropped) == 2 and fixed.split("**Team news: Tottenham**")[0].count("Roony") == 0 and "- Roony – injured" in fixed.split("**Team news: Tottenham**")[1] and fixed.endswith("- Roony")


def test_an_absence_cannot_keep_its_own_teams_win_alive():
    pack = squad_pack()
    bad = match_brief.backwards_reasons("1. **Pol Lozano absent** - weakens the midfield, keeping a home win alive.\n2. Pol Lozano out - keeps the draw alive.\n3. Roony Bardghji out - keeps a home win alive.", pack)
    assert len(bad) == 1 and "Pol Lozano" in bad[0] and "home win" in bad[0]


def test_claims_about_one_goal_margins_are_checked_against_the_games():
    pack = squad_pack()
    g = lambda res, score: {"result": res, "score": score, "opponent": "Hull", "date": "d", "home": True}
    pack["context"]["research"]["form"] = {"home": {"overall": [], "venue": [g("L", "1-3"), g("L", "2-3"), g("W", "1-0"), g("W", "2-1")]}, "away": {"overall": [], "venue": [g("L", "0-1")]}}
    f = match_brief.false_margin_claims
    assert len(f("- Liverpool won two of four but both defeats came by a single goal; they fight.", pack)) == 1
    assert len(f("Liverpool have lost twice, each by a single goal", pack)) == 1 and "1-3 v Hull" in f("Liverpool have lost twice, each by a single goal", pack)[0]
    assert f("Liverpool: all wins by one goal, one of two defeats by one goal", pack) == [] and f("Tottenham: every defeat by one goal", pack) == [] and f("Liverpool lost once by one goal", pack) == []


def test_a_wrong_count_of_one_goal_games_is_caught():
    pack = squad_pack()
    g = lambda res, score: {"result": res, "score": score, "opponent": "Hull", "date": "d", "home": True}
    pack["context"]["research"]["form"] = {"home": {"overall": [], "venue": [g("D", "1-1"), g("W", "1-0"), g("W", "3-0"), g("W", "2-1"), g("W", "3-0")]}, "away": {"overall": [], "venue": []}}
    f = match_brief.false_margin_claims
    assert len(f("Three of Liverpool’s last five home victories were by a single goal", pack)) == 1
    assert f("Two of Liverpool’s last five home games were won by a single goal", pack) == [] and f("Liverpool won three of their last five, two of them by a single goal", pack) == []


def test_invented_shares_and_totals_are_flagged():
    known = "5 goals + 0 assists (14% of the team's); 3 goals + 1 assist (11% of the team's)"
    assert match_brief.unsupported_shares("Mateta 14\u202f% (5 goals, 0 assists); together 25 % (8 goals, 1 assist)", known) == ["25%", "8 goals + 1 assists"]


def test_records_compared_say_who_is_ahead_and_who_is_missing_more():
    pack = squad_pack()
    pack["context"]["situation"] = SITUATION
    t = match_brief.form_balance(pack)
    assert "Liverpool is ahead on every measure." in t and "Liverpool 1 (Pol Lozano); Tottenham 1 (Roony Bardghji)." in t
    g = lambda r: {"result": r, "score": "1-0"}
    pack["context"]["research"]["form"] = {"home": {"overall": [g("W")] * 5, "venue": [g("W")] * 5}, "away": {"overall": [g("L")] * 5, "venue": [g("W")] * 5}}
    assert "Liverpool is ahead or level on every measure." in match_brief.form_balance(pack)
    pack["context"]["research"]["form"]["home"]["venue"] = [g("L")] * 5
    assert "The measures point in different directions." in match_brief.form_balance(pack)


def test_old_articles_with_a_new_date_are_recognised():
    """A live run found a years-old team-news page dated this week; its line-up had none of today's players."""
    squad = [f"First{i} Surname{i}x" for i in range(20)]
    d = lambda text: {"title": "Team news", "page": text + " filler words here" * 40, "content": ""}
    assert match_brief.looks_old(d("Paulinho and Coutinho start"), squad)
    assert not match_brief.looks_old(d("Surname1x and Surname7x start"), squad)
    assert not match_brief.looks_old(d("Mikel Arteta on Saka"), squad, "Mikel Arteta")                 # a press conference: few names, but today's coach
    assert not match_brief.looks_old(d("Paulinho starts"), squad[:5])                              # squad not known well enough to judge
    assert not match_brief.looks_old({"title": "", "page": "Αθλητικός " * 200, "content": ""}, squad)   # another alphabet: cannot be judged by names


def test_unverified_absences_are_taken_out_of_the_team_news():
    """A live run reported a player who had left the club, and two absences no source was given for."""
    pack = squad_pack()
    pack["context"]["research"]["squads"]["home"] += [{"id": 50 + i, "name": f"Extra{i} Player{i}", "apps": 1, "min": 90, "goals": 0, "assists": 0, "rating": 6.5} for i in range(15)]
    docs = [{"n": 4, "title": "Lozano out", "page": None, "content": ""}]
    ans = ("**Team news: Liverpool**\n- Pol Lozano – out, knee (confirmed)\n- Thomas Partey – out, ankle [2]\n- Joan García – suspended (reported)\n- Kike García – doubtful [3] (reported)\n- No other absentees listed – fine\n\n**Still unknown**\n- x")
    out, dropped = match_brief.fix_team_sections(ans, pack, docs)
    assert "- Pol Lozano – out, knee (confirmed) Named in [4]" in out and "Partey" not in out and "Joan García" not in out and "No other absentees" in out
    assert "- Kike García – doubtful [3] (reported) Not on BSD's list: check the source." in out
    assert len(dropped) == 2 and dropped[0].endswith("squad data)") and dropped[1].endswith("no article given)")


def test_the_clubs_own_site_is_recognised():
    ok = match_brief.official_site
    assert ok("https://www.arsenal.com/news/x", "Arsenal") and ok("https://www.fcbarcelona.com/en", "FC Barcelona") and ok("https://www.mancity.com/", "Manchester City") is False
    assert not ok("https://arsenalinsider.com/x", "Arsenal") and not ok("https://www.city.com/", "Manchester City")


def test_corroboration_says_which_articles_name_a_player():
    docs = [{"n": 1, "title": "x", "page": "OutPol LozanoMuscle injury", "content": ""}, {"n": 2, "title": "Joan Garcia back", "page": None, "content": ""}]
    assert match_brief.corroboration("Pol Lozano", docs) == "named in [1]"                         # table cells run together by the page reader
    assert match_brief.corroboration("Eric García", docs, ["Joan García"]) == "not named in any article found"      # shared surname: needs the full name
    assert match_brief.corroboration("Joan García", docs, ["Eric García"]) == "named in [2]"


def test_betting_sentences_are_cut_and_ordinary_words_are_not():
    text = "- Salah is out [1]. Pinnacle has them at 45%.\n- The odds are 2.10\n**Price** Bookmakers favour the draw.\nFlick apuesta por Balde. El pronóstico es reservado. The manager's quote was short."
    out, n = match_brief.strip_market(text)
    assert out == "- Salah is out [1].\nFlick apuesta por Balde. El pronóstico es reservado. The manager's quote was short." and n == 3


def test_scores_that_no_source_contains_are_flagged():
    known = "Won 2-1 v Hull; formation 4-3-3"
    assert match_brief.unsupported_scores("They won 2-1, lost 1–2 and drew 3-3 in a 4-2-3-1; out 2-3 weeks since 2026-12-19", known) == ["3-3"]


# ----------------------------------------------------------------------------------------------- the research run: pure parts
def doc(n, url, title="Liverpool vs Tottenham preview", published="2026-12-18", content="Liverpool Tottenham injuries"):
    return {"n": n, "url": url, "title": title, "published": published, "content": content, "page": None}


def test_search_plan_for_an_english_league_uses_the_national_outlets():
    plan = match_brief.search_plan(fake_pack())
    assert len(plan) == 7 and all("Liverpool" in q["q"] or "Tottenham" in q["q"] for q in plan) and "Premier League" in plan[0]["q"]
    assert [q["side"] for q in plan] == [None] + ["home"] * 3 + ["away"] * 3                    # the same effort for both clubs
    assert sum(1 for q in plan if q.get("domains")) == 2 and "skysports.com" in plan[1]["domains"] and not any(q.get("country") for q in plan)
    assert match_brief.preferred_domains()[0] == "sportsmole.co.uk" and "skysports.com" in match_brief.preferred_domains()


def test_search_plan_for_a_spanish_league_searches_each_club_in_spanish():
    pack = fake_pack()
    pack["match"] = {**pack["match"], "home": "Sevilla", "away": "Real Racing Club", "league": "Spain - La Liga"}
    plan = match_brief.search_plan(pack)
    local = [q for q in plan if q.get("country")]
    assert len(plan) == 7 and [q["country"] for q in local] == ["spain", "spain"] and [q["language"] for q in local] == ["es", "es"] and all(q["topic"] == "general" for q in local)
    assert "Sevilla bajas lesionados" in local[0]["q"] and "Real Racing Club bajas" in local[1]["q"]
    outlets = [q for q in plan if q.get("domains")]
    assert len(outlets) == 2 and "marca.com" in outlets[0]["domains"] and "alineación probable" in outlets[0]["q"]
    pack["match"]["league"] = "Atlantis - Premier"                                         # an unknown country: English, generic preferred sites
    unknown = match_brief.search_plan(pack)
    assert not any(q.get("country") for q in unknown) and any(q.get("domains") == match_brief.preferred_domains() for q in unknown)


def test_rank_for_reading_prefers_good_pages_and_skips_video():
    pref = ["skysports.com", "sportsmole.co.uk"]
    docs = [doc(1, "https://www.youtube.com/watch?v=abc"), doc(2, "https://random.example/a", content="Liverpool only", published=None),
            doc(3, "https://www.skysports.com/football/news/1"), doc(4, "https://www.skysports.com/football/news/2"), doc(5, "https://www.skysports.com/football/news/3"),
            doc(6, "https://www.sportsmole.co.uk/x"), doc(7, "https://www.premierleague.com/en/video/4194254/x")]
    out = match_brief.rank_for_reading(docs, "Liverpool", pref, k=5)
    urls = [d["url"] for d in out]
    assert "https://www.youtube.com/watch?v=abc" not in urls and "https://www.premierleague.com/en/video/4194254/x" not in urls
    assert sum(1 for u in urls if "skysports.com" in u) == 2                          # at most two pages a site
    assert ("skysports.com" in urls[0] or "sportsmole" in urls[0]) and urls[-1] == "https://random.example/a"      # preferred sites first, the unknown site last


def test_parse_reader_variants():
    notes, fu = match_brief.parse_reader("NOTES:\n- Van Dijk doubtful [4]\n- 4-2-3-1 [1]\nFOLLOWUPS:\n- Van Dijk knee injury update\n2. Tottenham Tonali suspension\n- Van Dijk knee injury update\n- x")
    assert notes == "- Van Dijk doubtful [4]\n- 4-2-3-1 [1]" and fu == ["Van Dijk knee injury update", "Tottenham Tonali suspension"]
    verbose = ("NOTES:\n- x\nFOLLOWUPS:\n- “Liverpool Premier League table December 2026” – to confirm current league position\n"
               "- Virgil van Dijk injury update – latest medical status and expected return\n- \"Tottenham Tonali fitness\" (to verify)\n- " + "word " * 20)
    assert match_brief.parse_reader(verbose)[1] == ["Liverpool Premier League table December 2026", "Virgil van Dijk injury update"]
    notes, fu = match_brief.parse_reader("FOLLOWUPS:\n- Van Dijk knee injury update\nNOTES:\n- a [1]\n- Tonali omitted after")      # follow-ups first, notes cut short
    assert fu == ["Van Dijk knee injury update"] and notes == "- a [1]\n- Tonali omitted after"
    assert match_brief.parse_reader("NOTES:\n- only notes here")[1] == []
    notes, fu = match_brief.parse_reader("just some text without markers")
    assert notes == "just some text without markers" and fu == []
    assert len(match_brief.parse_reader("NOTES:\n- a\nFOLLOW-UPS:\n" + "\n".join(f"- query number {i} here" for i in range(9)))[1]) == match_brief.FOLLOWUPS == 2


def test_messages_respect_the_size_caps():
    pack = fake_pack()
    docs = [{**doc(i, f"https://x.test/{i}", content="c" * 900), "page": "p" * 2600 if i <= 4 else None} for i in range(1, 11)]
    msg = match_brief.reader_message(pack, "home", docs, 11000)
    assert len(msg) <= 11000 and msg.startswith("TEAM: Liverpool\nMATCH: Liverpool (home) vs Tottenham (away)") and "[1] " in msg and "PROVIDER LIST of Liverpool's absentees: Hurt D (injured, Knee)" in msg
    # the biggest prompts fit under the per-minute pace (7,600 of Groq's 8,000), so no call can be refused as too large
    assert llm.estimate_tokens(match_brief.READER_SYSTEM, "x" * match_brief.READER_CHARS) + 1500 <= 7600
    assert llm.estimate_tokens(match_brief.SYNTH_SYSTEM, "x" * match_brief.SYNTH_CHARS) + match_brief.WRITER_TOKENS <= 7600
    big = match_brief.synth_message("F" * 5000, "N" * 4000, docs, docs[:3], 9000)
    assert len(big) <= 9000 and "SOURCES:" in big and big.rstrip().endswith("how hard is this match to call, and why?")
    small = match_brief.synth_message("facts", "", docs[:2], [], 15000)
    assert "NOTES FROM ARTICLES:\n(none)" in small and "FOLLOW-UP SEARCH RESULTS" not in small


# ----------------------------------------------------------------------------------------------- the research run
READER_REPLY = "FOLLOWUPS:\n- Van Dijk knee injury update\nNOTES:\n- Van Dijk doubtful with a knee problem [1]\n- Spurs without a win in three [2]"
WRITER_REPLY = "**Team news**\n- Van Dijk is doubtful [1]\n- Spurs winless in three 【2】\n\n**More negatively affected: Liverpool** - its defence is short of players [1]."


class FakeDB:
    def __init__(self):
        self.inserted, self.executed = [], []

    async def execute(self, query, *p):
        self.executed.append((" ".join(query.split()), p))

    async def fetchrow(self, query, *p):
        q = " ".join(query.split())
        if q.startswith("insert into ai_briefs"):
            self.inserted.append(p)
            return {"created_at": NOW, "id": 11}
        if "from ai_briefs" in q:
            return {"created_at": NOW, "model": "m", "answer": "A", "sources": json.dumps([{"n": 1}]), "usage": "{}", "notes": "n"} if self.inserted else None
        if "from bsd_context" in q or "from bsd_event_links" in q:
            return None
        raise AssertionError(q)


@pytest.fixture
def wired(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(match_brief, "db", fake)

    async def pack(mid):
        return fake_pack()

    async def no_situation(mid):
        raise LookupError("no BSD in this test")
    monkeypatch.setattr(match_brief, "build_pack", pack)
    monkeypatch.setattr(match_brief.bsd_extra, "fetch_situation", no_situation)
    monkeypatch.setattr(match_brief.bsd_extra, "fetch_research", no_situation)
    state = {"searches": [], "extract": None, "chats": [], "steps": []}

    def tav_handler(req):
        body = json.loads(req.content)
        if req.url.path.endswith("/extract"):
            state["extract"] = body
            return httpx.Response(200, json={"results": [{"url": u, "raw_content": f"FULL TEXT of {u}: Liverpool and Tottenham team news, Van Dijk doubtful"} for u in body["urls"][:-1]],
                                             "failed_results": [{"url": body["urls"][-1], "error": "Failed to fetch url"}]})
        state["searches"].append(body)
        n = len(state["searches"])
        return httpx.Response(200, json={"results": [
            {"title": f"Liverpool v Spurs news {n}a", "url": f"https://www.skysports.com/news/{n}a", "content": "Liverpool Tottenham alpha", "published_date": "Fri, 18 Dec 2026 07:00:00 GMT"},
            {"title": f"Spurs report {n}b", "url": f"https://site{n}.test/b", "content": "Tottenham beta", "published_date": None},
            {"title": "shared", "url": "https://x.test/shared", "content": "Liverpool shared everywhere"},
            {"title": "El Puerto de Mexico", "url": "https://k.test/junk", "content": "department store"}]})

    def groq_handler(req):
        body = json.loads(req.content)
        state["chats"].append(body)
        return httpx.Response(200, json={"model": "openai/gpt-oss-120b", "choices": [{"message": {"content": READER_REPLY if body["messages"][0]["content"] == match_brief.READER_SYSTEM else WRITER_REPLY}}],
                                         "usage": {"total_tokens": 1500}})
    t, tl = tavily(tav_handler)
    clock = Clock()
    tokens = ledger("groq_tokens", daily_cap=170000)
    g, gl = groq(groq_handler, clock=clock, tokens=tokens)
    monkeypatch.setattr(web_search, "client", t); monkeypatch.setattr(web_search, "ledger", tl)
    monkeypatch.setattr(llm, "client", g); monkeypatch.setattr(llm, "ledger", gl); monkeypatch.setattr(llm, "token_ledger", tokens)
    monkeypatch.setattr(match_brief, "_job", {"state": "idle"})
    state.update(db=fake, tav=t, groq=g, tl=tl, gl=gl, tokens=tokens, clock=clock)
    return state


@pytest.mark.asyncio
async def test_run_ask_treats_both_clubs_alike_and_writes_one_answer(wired):
    steps = []
    out = await match_brief.run_ask(7, lambda step, detail="": steps.append(step))
    qs = wired["searches"]
    assert len(qs) == 9 and sum(1 for b in qs if "include_domains" in b) == 2 and "exclude_domains" in qs[0]            # 7 planned + 1 follow-up a club
    assert [b["query"] for b in qs[7:]] == ["Van Dijk knee injury update"] * 2
    # three model calls: notes on each club, then the verdict
    home, away, writer = wired["chats"]
    assert home["messages"][1]["content"].startswith("TEAM: Liverpool") and away["messages"][1]["content"].startswith("TEAM: Tottenham")
    assert "FULL TEXT of https://" in home["messages"][1]["content"] and home["reasoning_effort"] == "low"
    w = writer["messages"][1]["content"]
    assert "FACTS:\nMATCH: Liverpool (home)" in w and "LIVERPOOL (home side):\n- Van Dijk doubtful" in w and "TOTTENHAM (away side):" in w and "SOURCES:\n[1] " in w
    assert not [x for x in NO_PRICES if x in w.lower()]
    # the answer: the model's verdict, then the parts this code writes; citations normalised, sources flagged
    assert out["answer"].startswith("**Team news**\n- Van Dijk is doubtful [1]\n- Spurs winless in three [2]\n\n**More negatively affected: Liverpool (slightly)** - its defence is short of players [1].\n\n### Who is out or doubtful, full list") and "- Hurt D (injured, Knee" in out["answer"]
    assert out["notes"].startswith("#### Liverpool\n- Van Dijk doubtful") and "#### Tottenham" in out["notes"]
    assert {s["n"] for s in out["sources"] if s["cited"]} == {1, 2} and any(s["read_in_full"] for s in out["sources"]) and all("junk" not in s["url"] for s in out["sources"])
    assert len({s["url"] for s in out["sources"]}) == len({s["n"] for s in out["sources"]}) == len(out["sources"])
    assert any("no game-by-game form" in x for x in out["warnings"])                                                    # none stored in this test: said plainly
    # budgets and storage
    assert (await wired["tl"].snapshot())["used"] == out["searches_used"] <= 13 and (await wired["gl"].snapshot())["used"] == 3 and (await wired["tokens"].snapshot())["used"] == 4500
    row = wired["db"].inserted[0]
    assert row[1] == "openai/gpt-oss-120b" and json.loads(row[5])["style"] == match_brief.STYLE and json.loads(row[5])["reader_home"]["total_tokens"] == 1500
    assert steps[0].startswith("Gathering") and "Taking notes on Liverpool" in steps and "Taking notes on Tottenham" in steps and steps[-1] == "Writing the verdict"
    assert all(x <= 61 for x in wired["clock"].slept)
    latest = await match_brief.latest(7)
    assert latest["notes"] == "n" and latest["outdated"] is True                                                         # a stored answer without the style mark is from the price-based version


@pytest.mark.asyncio
async def test_an_answer_with_errors_is_rewritten_once_and_kept_only_if_better(wired):
    replies = ["1. Hurt D out - keeps a home win alive.\nThey drew 7-7.", "1. Hurt D out - keeps the draw alive."]
    seen = []

    def handler(req):
        body = json.loads(req.content)
        if body["messages"][0]["content"] == match_brief.READER_SYSTEM:
            text = "FOLLOWUPS:\nNOTES:\n- x [1]"
        else:
            seen.append(body["messages"][1]["content"])
            text = replies[len(seen) - 1]
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": text}, "finish_reason": "stop"}], "usage": {"total_tokens": 900}})
    wired["groq"]._transport = httpx.MockTransport(handler)
    out = await match_brief.run_ask(7)
    assert len(seen) == 2 and "7-7" in seen[1] and "cannot be what keeps the home win alive" in seen[1] and out["answer"].startswith("1. Hurt D out - keeps the draw alive.")
    assert not any("wrong way round" in w or "scores" in w for w in out["warnings"])
    seen.clear()
    replies[1] = replies[0] + " And 8-8."                                       # the rewrite is worse: the first stays, with its errors named
    out = await match_brief.run_ask(7)
    assert "8-8" not in out["answer"] and any("wrong way round" in w for w in out["warnings"]) and any("7-7" in w for w in out["warnings"])


@pytest.mark.asyncio
async def test_run_ask_survives_a_failed_page_read_and_a_reader_without_followups(wired, monkeypatch):
    real = wired["tav"]

    async def boom(urls, query, chunks=4):
        raise AiError("Tavily HTTP 500: boom")
    monkeypatch.setattr(real, "extract", boom)
    calls = {"n": 0}

    def reader_then_writer(req):
        calls["n"] += 1
        text = "NOTES:\n- nothing much\n" if calls["n"] < 3 else WRITER_REPLY
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": text}}], "usage": {"total_tokens": 900}})
    wired["groq"]._transport = httpx.MockTransport(reader_then_writer)
    out = await match_brief.run_ask(7)
    assert out["pages_read"] == 0 and out["followups"] == [] and any("500" in e for e in out["search_errors"]) and out["answer"].startswith("**Team news**")
    assert len(wired["searches"]) == 7                                                  # no follow-up searches


@pytest.mark.asyncio
async def test_run_ask_stops_before_the_model_when_nothing_is_found(wired, monkeypatch):
    t, tl = tavily(lambda r: httpx.Response(500, text="boom"))
    monkeypatch.setattr(web_search, "client", t); monkeypatch.setattr(web_search, "ledger", tl)
    with pytest.raises(AiError, match="no web results"):
        await match_brief.run_ask(7)
    assert wired["chats"] == []


@pytest.mark.asyncio
async def test_run_ask_refuses_before_spending_when_an_allowance_is_short(wired):
    wired["gl"].daily_cap = 1
    with pytest.raises(AiBudgetExceeded):
        await match_brief.run_ask(7)
    wired["gl"].daily_cap = 80
    wired["tl"].monthly_cap = 9
    with pytest.raises(AiBudgetExceeded):
        await match_brief.run_ask(7)
    assert wired["searches"] == []


@pytest.mark.asyncio
async def test_a_storage_failure_does_not_lose_the_answer(wired, monkeypatch):
    async def boom(query, *p):
        raise RuntimeError("db down")
    monkeypatch.setattr(wired["db"], "fetchrow", boom)
    out = await match_brief.run_ask(7)
    assert out["answer"].startswith("**Team news**") and out["stored"] is False and out["created_at"]


@pytest.mark.asyncio
async def test_run_ask_needs_both_keys_and_runs_one_at_a_time(wired, monkeypatch):
    monkeypatch.setattr(web_search, "client", web_search.TavilyClient("", ledger(), "https://t.test"))
    with pytest.raises(AiError, match="TAVILY_API_KEY"):
        await match_brief.run_ask(7)
    monkeypatch.setattr(web_search, "client", wired["tav"])
    monkeypatch.setattr(llm, "client", llm.GroqClient("", "m", ledger()))
    with pytest.raises(AiError, match="GROQ_API_KEY"):
        await match_brief.run_ask(7)
    monkeypatch.setattr(llm, "client", wired["groq"])
    async with match_brief._lock:
        with pytest.raises(AiError, match="already running"):
            await match_brief.run_ask(7)


@pytest.mark.asyncio
async def test_background_job_reports_progress_and_the_result(wired):
    assert match_brief.job_status(7) == {"state": "idle"}
    assert match_brief.start_ask(7) == {"state": "running"}
    with pytest.raises(AiError, match="already running"):
        match_brief.start_ask(8)
    assert match_brief.job_status(8) == {"state": "idle"}                      # another match's page sees nothing
    for _ in range(300):
        if match_brief.job_status(7)["state"] != "running":
            break
        await asyncio.sleep(0.01)
    st = match_brief.job_status(7)
    assert st["state"] == "done" and st["result"]["answer"].startswith("**Team news**") and "task" not in st
    wired["gl"].daily_cap = 0                                                   # a failure is reported, not raised
    match_brief.start_ask(7)
    for _ in range(300):
        if match_brief.job_status(7)["state"] != "running":
            break
        await asyncio.sleep(0.01)
    assert match_brief.job_status(7)["state"] == "error" and "cap of" in match_brief.job_status(7)["error"]


@pytest.mark.asyncio
async def test_api_endpoints(wired, monkeypatch):
    p = await brief_api.prompt(7)
    assert p["prompt"].startswith("I want to understand how hard") and "Liverpool" in p["facts"] and p["chars"] == len(p["prompt"])
    assert await brief_api.ask(brief_api.MatchBody(matchup_id=7)) == {"state": "running"}
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        await brief_api.ask(brief_api.MatchBody(matchup_id=7))
    assert e.value.status_code == 409
    for _ in range(300):
        if (await brief_api.ask_status(7))["state"] != "running":
            break
        await asyncio.sleep(0.01)
    assert (await brief_api.ask_status(7))["state"] == "done" and (await brief_api.latest(7))["brief"]["answer"] == "A"
    async def missing(mid):
        raise LookupError("no such match")
    monkeypatch.setattr(match_brief, "build_pack", missing)
    with pytest.raises(HTTPException) as e:
        await brief_api.prompt(9)
    assert e.value.status_code == 404
    monkeypatch.setattr(web_search, "client", web_search.TavilyClient("", ledger(), "https://t.test"))
    with pytest.raises(HTTPException) as e:
        await brief_api.ask(brief_api.MatchBody(matchup_id=7))
    assert e.value.status_code == 503
    st = await brief_api.status()
    assert st["ai_ready"] is False and st["tavily"]["cap"] == 900 and st["groq"]["tokens"]["cap"] == 170000


# ----------------------------------------------------------------------------------------------- pacing under Groq's per-minute limits
@pytest.mark.asyncio
async def test_groq_waits_for_the_token_window_instead_of_failing():
    waits = []
    clock = Clock()

    def handler(req):
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 4500}})
    c, lg = groq(handler, clock=clock)
    c.on_wait = waits.append
    big = "x" * 9000                                                           # about 3,050 estimated tokens + 1,400 output
    await c.chat("s", big)
    t1 = clock.t
    await c.chat("s", big)                                                    # 4,500 used + ~4,450 estimated > 7,000: must wait for the minute to pass
    assert clock.t - t1 >= 59 and waits and max(waits) >= 59
    clock.slept.clear()
    await c.chat("s", "tiny", max_tokens=100)                                 # fits beside the second call's 4,500: only the request gap applies
    assert clock.slept and max(clock.slept) <= 7.1
    with pytest.raises(AiError, match="too large"):
        await c.chat("s", "y" * 30000)


@pytest.mark.asyncio
async def test_groq_daily_token_cap_and_actual_usage_is_recorded():
    tokens = ledger("groq_tokens", daily_cap=5000)
    c, _ = groq(lambda r: httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 4000}}), tokens=tokens)
    await c.chat("s", "u", max_tokens=300)
    assert (await tokens.snapshot())["used"] == 4000
    with pytest.raises(AiBudgetExceeded, match="cap of 5000"):
        await c.chat("s", "u", max_tokens=1400)


@pytest.mark.asyncio
async def test_tavily_extract_costs_a_credit_per_five_pages_and_skips_failures():
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"results": [{"url": "https://a.test/1", "raw_content": "x" * 5000}, {"url": "https://a.test/2", "raw_content": ""}],
                                         "failed_results": [{"url": "https://a.test/3", "error": "Failed"}]})
    c, lg = tavily(handler)
    out = await c.extract([f"https://a.test/{i}" for i in range(1, 7)], "Liverpool injuries")
    assert (await lg.snapshot())["used"] == 2 and seen["body"]["chunks_per_source"] == 4 and seen["body"]["extract_depth"] == "basic"
    assert [o["url"] for o in out] == ["https://a.test/1"] and len(out[0]["content"]) == web_search.MAX_PAGE
    assert await c.extract([], "q") == []
    c, _ = tavily(lambda r: httpx.Response(401, json={"detail": {"error": "Unauthorized"}}))
    with pytest.raises(AiError, match="rejected the key"):
        await c.extract(["https://a.test/1"], "q")

def test_clean_answer_normalises_citation_brackets():
    assert match_brief.clean_answer("Out: Van Dijk【5】 and Endo【9†L1-L3】; see 【FACTS】.") == "Out: Van Dijk[5] and Endo[9]; see (facts)."
    assert match_brief.clean_answer("Check lineups【NOTE [11]】 and the signals【UNCERTAINTY SIGNALS】.") == "Check lineups[11] and the signals(facts)."
    assert match_brief.clean_answer("plain [2] stays") == "plain [2] stays"
    assert "NEVER mention odds" in match_brief.SYNTH_SYSTEM and "**Still unknown**" in match_brief.SYNTH_SYSTEM
    assert "about ONE club" in match_brief.READER_SYSTEM and "PROVIDER LIST CHECK" in match_brief.READER_SYSTEM and "never his own team's win" in match_brief.SYNTH_SYSTEM
    assert "(inference)" in match_brief.SYNTH_SYSTEM and "EARLIER game" in match_brief.READER_SYSTEM


@pytest.mark.asyncio
async def test_an_empty_reply_is_retried_once_with_light_reasoning(wired):
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body["reasoning_effort"])
        if body["messages"][0]["content"] == match_brief.SYNTH_SYSTEM and len(seen) == 3:
            return httpx.Response(200, json={"choices": [{"message": {"content": None}, "finish_reason": "length"}], "usage": {"total_tokens": 2200}})
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "FOLLOWUPS:\nNOTES:\n- x" if len(seen) < 3 else WRITER_REPLY}}], "usage": {"total_tokens": 900}})
    wired["groq"]._transport = httpx.MockTransport(handler)
    out = await match_brief.run_ask(7)
    assert seen == ["low"] * 4 and out["answer"].startswith("**Team news**")      # two notes calls; the verdict came back empty and was asked again
    assert (await wired["gl"].snapshot())["used"] == 4


@pytest.mark.asyncio
async def test_only_the_latest_answer_per_match_is_kept(wired, monkeypatch):
    await match_brief.run_ask(7)
    assert wired["db"].executed == [("delete from ai_briefs where matchup_id = $1 and id <> $2", (7, 11))]       # everything but the new row goes

    async def boom(query, *p):
        raise RuntimeError("delete failed")
    monkeypatch.setattr(wired["db"], "execute", boom)
    out = await match_brief.run_ask(7)
    assert out["stored"] is True and out["answer"]                         # the new answer is saved even if cleaning up older ones failed


@pytest.mark.asyncio
async def test_a_run_warns_when_the_answer_quotes_stats_the_tool_never_supplied(wired):
    def handler(req):
        wired["chats"].append(json.loads(req.content))
        text = READER_REPLY if len(wired["chats"]) < 3 else "**Key absentees**\n- Unai Egiluz: 1 200 min this season, rating 6.5 [1]"
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": text}}], "usage": {"total_tokens": 900}})
    wired["groq"]._transport = httpx.MockTransport(handler)
    out = await match_brief.run_ask(7)
    w = [x for x in out["warnings"] if "season statistics" in x]
    assert len(w) == 1 and "1 200 min, rating 6.5" in w[0] and "unreliable" in w[0]
    assert "contain NO season statistics for any absentee" in wired["chats"][2]["messages"][1]["content"]       # the model had been told there were none


@pytest.mark.asyncio
async def test_stale_team_news_is_refreshed_before_the_facts_are_built(wired, monkeypatch):
    calls = []

    async def row(query, *p):
        q = " ".join(query.split())
        if "from bsd_event_links" in q:
            return {"news_checked_at": NOW - timedelta(hours=5)}
        return await orig(query, *p)

    async def refresh(mid):
        calls.append(mid)
        return {}
    orig = wired["db"].fetchrow
    monkeypatch.setattr(wired["db"], "fetchrow", row)
    monkeypatch.setattr(match_brief.bsd_service, "refresh_news", refresh)
    steps = []
    await match_brief.run_ask(7, lambda step, detail="": steps.append(step))
    assert calls == [7] and "Refreshing the team news" in steps
    calls.clear()

    async def fresh(query, *p):
        q = " ".join(query.split())
        return {"news_checked_at": NOW - timedelta(minutes=30)} if "from bsd_event_links" in q else await orig(query, *p)
    monkeypatch.setattr(wired["db"], "fetchrow", fresh)
    await match_brief.run_ask(7)
    assert calls == []                                                           # recent news is not fetched again


@pytest.mark.asyncio
async def test_a_cut_off_verdict_is_written_again_with_light_reasoning(wired, monkeypatch):
    monkeypatch.setattr(match_brief.settings, "groq_reasoning", "medium")
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body["reasoning_effort"])
        if len(seen) <= 2:
            return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "FOLLOWUPS:\nNOTES:\n- x"}, "finish_reason": "stop"}], "usage": {"total_tokens": 800}})
        if len(seen) == 3:                                           # the writer, medium reasoning: cut off mid-sentence
            return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "**Verdict** it is hard because"}, "finish_reason": "length"}], "usage": {"total_tokens": 2200}})
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": WRITER_REPLY}, "finish_reason": "stop"}], "usage": {"total_tokens": 1500}})
    wired["groq"]._transport = httpx.MockTransport(handler)
    steps = []
    out = await match_brief.run_ask(7, lambda step, detail="": steps.append(detail))
    assert seen == ["low", "low", "medium", "low"] and out["answer"].startswith("**Team news**") and not any("cut off" in w for w in out["warnings"])
    assert any("cut off" in d for d in steps)
    # still cut off after the retry: the answer is shown with a visible warning
    seen.clear()
    wired["groq"]._transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "partial"}, "finish_reason": "length"}], "usage": {"total_tokens": 900}}))
    out = await match_brief.run_ask(7)
    assert any("cut off" in w for w in out["warnings"])


# ----------------------------------------------------------------------------------------------- performance statistics
def split(n, ppg=1.5, gf=1.2, ga=1.1, xg=1.34, **kw):
    return {"matches": n, "ppg": ppg, "gf": gf, "ga": ga, "xg": xg, "shots": 12.4, "on_target": 4.6, "big_chances": 2.0, "box_touches": 25.0, "possession": 51.4, **kw}


def perf(**kw):
    return {"estimated": False, "overall": split(10), "venue": split(4, gf=0.5), "vs_stronger": split(6, ppg=0.8), "vs_weaker": split(4, ppg=2.25), "rating": {"attack": (18, 20), "defence": (14, 20)},
            "season": {"league_id": 1, "position": 18, "played": 18, "xg_games": 18, "gf": 16, "ga": 29, "xgf": 23.0, "xga": 31.0, "created": (14, 20), "allowed": (17, 20)}, **kw}


def game(date, opp, score, xg=None, home=True, event_id=1, tier=None):
    a, b = (int(x) for x in score.split("-"))
    e = {"event_id": event_id, "date": date, "opponent": opp, "home": home, "result": "W" if a > b else "D" if a == b else "L", "score": score, "competition": "league", "round": None,
         "opp_rank": None, "opp_of": None, "opp_rating": None, "tier": tier, "detail": None}
    return {**e, "xg": xg} if xg else e


def form_pack(**over):
    pack = fake_pack(**over)
    ov = [game("2026-12-01", "Weak", "1-0", [0.4, 1.9], event_id=1), game("2026-12-05", "Mid", "1-1", [2.1, 0.6], event_id=2), game("2026-12-09", "Top", "0-2", [0.9, 1.0], event_id=3)]
    pack["context"]["research"] = {"form": {"home": {"overall": ov, "venue": []}, "away": {"overall": [game("2026-12-02", "Hull", "2-0", home=False, event_id=4)], "venue": []}}, "squads": {}}
    return pack


def test_facts_carry_the_performance_of_both_sides():
    facts = match_brief.render_facts(form_pack(performance={"home": perf(), "away": perf(season=None, rating=None, vs_stronger=split(0), estimated=True)}))
    for needle in ("PERFORMANCE Liverpool (league games):", "created 23.0 xG (14th most of 20) and allowed 31.0 (17th fewest of 20) in 18 games; scored 16, conceded 29 = 7.0 fewer scored and 2.0 fewer conceded than the xG",
                   "at home, last 4, a game: goals 0.50 for, 1.10 against, xG created 1.34, 12.4 shots, 4.6 on target, 2.0 big chances, 51% possession", "against teams above it in the table (6 games) 0.80 points a game",
                   "attack 18th best, defence 14th best of 20", "PERFORMANCE Tottenham (league games, xG estimated by BSD):", "all its recent opponents are below it in the table", "xG 0.40-1.90"):
        assert needle in facts, needle
    assert "None" not in facts and not [w for w in NO_PRICES if w in facts.lower()]
    short = match_brief.render_facts(form_pack(performance={"home": perf(), "away": None}), compact=True)
    assert "all, last 10" not in short and "season: created 23.0 xG" in short and "result better than its chances: won 1-0 v Weak" in short


def test_the_verdict_model_gets_the_statistics_in_words_and_points_the_right_way_round():
    top = perf(season={**perf()["season"], "position": 1, "gf": 40, "ga": 10, "xgf": 30.0, "xga": 18.0, "created": (1, 20), "allowed": (3, 20)}, vs_weaker=split(9, ppg=1.2))
    pack = form_pack(performance={"home": top, "away": perf(vs_stronger=split(6, ppg=1.5), venue=split(4, xg=0.9))})
    facts = match_brief.render_facts(pack, docs=[])
    for needle in ("PERFORMANCE of Liverpool: this season it has scored 40 goals from chances worth 30.0 xG, MORE than its chances were worth; it has conceded 10 from chances worth 18.0 xG, FEWER than",
                   "it ranks 1st for chances created (1st = most) and 3rd for chances allowed (1st = fewest)", "today's opponent is below it in the table, and against such teams it took 1.20 points a game in its last 9",
                   "away it creates 0.90 xG a game, less than its average of 1.34", "about what the chances it allowed were worth"):
        assert needle in facts, needle
    assert "shots" not in facts                                       # the table of numbers goes to the Gemini prompt only
    pts = match_brief.performance_points(pack)
    assert [x.split(" -> ")[1] for x in pts] == ["keeps the draw / away win alive"] * 3 + ["keeps the draw / away win alive"] * 2        # all against Liverpool, or for Tottenham
    # one side ahead on every record: only what speaks against it is listed
    ctx = {**pack["context"], "situation": SITUATION}
    pts = match_brief.performance_points({**pack, "context": ctx})
    assert "Liverpool is ahead on every measure" in match_brief.form_balance({**pack, "context": ctx}) and pts and not any("home win alive" in x for x in pts)
    assert match_brief.performance_points(fake_pack()) == []


def test_results_are_set_against_the_chances_by_code():
    from app import team_research
    ov = form_pack()["context"]["research"]["form"]["home"]["overall"]
    assert team_research.xg_pattern(ov) == ("xG a game 1.13 created, 1.17 allowed; clearly better chances than the opponent in 1, clearly worse in 1; result better than its chances: won 1-0 v Weak; "
                                            "result worse than its chances: drew 1-1 v Mid")
    assert "(known for 1 of 2 games)" in team_research.xg_pattern([ov[0], game("2026-12-20", "X", "1-0")])
    assert team_research.xg_pattern([game("2026-12-20", "X", "1-0")]) == ""
    assert "xG 2.10-0.60" in match_brief.form_section(form_pack())


def test_season_xg_joins_the_records_compared_only_within_one_league():
    strong = perf(season={**perf()["season"], "xgf": 36.0, "xga": 18.0})
    ctx = {**fake_pack()["context"], "situation": SITUATION}
    t = match_brief.form_balance(fake_pack(context=ctx, performance={"home": strong, "away": perf()}))
    assert "xG created minus allowed a game this season +1.00 v -0.44 (Liverpool ahead)" in t and "Liverpool is ahead on every measure" in t
    other = perf(season={**perf()["season"], "league_id": 2})
    assert "xG" not in match_brief.form_balance(fake_pack(context=ctx, performance={"home": strong, "away": other}))


def test_wrong_leaders_and_invented_superlatives_are_caught():
    strong = perf(season={**perf()["season"], "xgf": 36.0, "xga": 18.0})
    pack, f = fake_pack(performance={"home": strong, "away": perf()}), match_brief.wrong_comparisons
    assert f("Tottenham lead on points per game and overall xG, but Liverpool are strong at home.", pack, "") == ["Liverpool, not Tottenham, is ahead on xG this season"]
    assert f("Liverpool are ahead on xG; Tottenham lead on recent points.", pack, "") == [] and f("Tottenham lead the table. Liverpool have more xG.", pack, "") == []
    assert len(f("They create 2.49 xG per away game, the highest of any visitor, yet lose.", pack, "")) == 1 and f("the best defence in the league", pack, "It has The Best Defence in the League.") == []
    assert f("Tottenham lead on xG", fake_pack(), "") == []
    # both score fewer (16 from 23.0) and concede about as many (29 from 31.0) goals as the chances were worth
    even = fake_pack(performance={"home": perf(), "away": perf()})
    assert f("- **Liverpool** - tight at home; they concede **FEWER** than the xG they allow, which is solid.", even, "") == ["Liverpool concedes about as many goals as the chances were worth this season"]
    assert f("- Tottenham score fewer goals than their chances are worth.", even, "") == [] and len(f("- Tottenham score more than their xG.", even, "")) == 1
    assert f("- Tottenham scored first in four of five and create more than their usual xG.", even, "") == []


def test_live_sentences_about_the_statistics_are_judged_right():
    f = match_brief.wrong_comparisons
    season = lambda gf, xgf, ga, xga: {**perf()["season"], "gf": gf, "xgf": xgf, "ga": ga, "xga": xga, "xg_games": 15, "played": 15}
    def pack(home, away, hs, as_, hv, av):
        p = fake_pack(performance={"home": perf(season=season(*hs), venue=split(5, xg=hv[0]), overall=split(10, xg=hv[1])), "away": perf(season=season(*as_), venue=split(5, xg=av[0]), overall=split(10, xg=av[1]))})
        p["match"] = {**p["match"], "home": home, "away": away}
        return p
    spain = pack("Real Sociedad", "Osasuna", (28, 25.5, 37, 31.5), (17, 23.1, 32, 27.8), (1.48, 1.63), (1.11, 1.47))
    assert f("2. **Osasuna\u2019s away creation dip** \u2013 The visitors generate only 1.11 xG per away game, well below their 1.47 xG average, yet they have over\u2011performed their goal tally (17 goals from 23.1 xG).", spain, "") \
        == ["Osasuna scores fewer goals than the chances were worth this season, so 'over\u2011performed' is wrong"]
    assert f("Osasuna, away, create only 1.11 xG per game **about** their season average", spain, "") == ["Osasuna creates less xG away than its average"]
    england = pack("Leeds United", "Everton", (27, 27.8, 14, 18.3), (18, 24.6, 25, 27.8), (2.46, 1.80), (1.26, 1.33))
    for right in ("Everton have created 24.6 xG for only 18 goals this season, meaning their attack is under\u2011delivering.",
                  "Leeds have conceded only 14 goals despite allowing 18.3 xG, indicating their defence may be over\u2011performing.",
                  "Leeds United create 2.46 xG at home (well above their season average) and allow just 0.59.",
                  "Everton: their away xG creation (1.26 per game) mirrors their overall average."):
        assert f(right, england, "") == [], right


def test_stray_bold_marks_and_copied_capitals_are_tidied():
    f = match_brief.tidy_emphasis
    assert f("**Form** \u2013 **conceding MORE** than it allows\nfine") == "**Form** \u2013 **conceding more** than it allows\nfine"
    assert f("**Form** \u2013 they **concede more than") == "**Form** \u2013 they concede more than" and f("**FEWER** goals") == "**fewer** goals"


def test_the_statistics_are_also_shown_in_words_under_the_verdict():
    t = match_brief.performance_section(form_pack(performance={"home": perf(), "away": perf()}))
    assert t.startswith("### Results against chances") and "- **Liverpool**: this season it has scored 16 goals from chances worth 23.0 xG, fewer than its chances were worth" in t
    assert "#### What the statistics leave open" in t and ". Keeps the draw / home win alive." in t and "->" not in t and match_brief.performance_section(fake_pack()) == ""


def test_numbers_the_model_worked_out_itself_are_flagged():
    known = "xG 1.79-0.60, created 23.0 xG, 12.45 shots"
    f = match_brief.unsupported_decimals
    assert f("1.79 xG, about 1.8, 23.0 and 12.5; 0.6", known) == [] and f("rating 7.17 and 3 games, 2-1", known) == []
    assert f("an xG of 2.4, a gap of 1.19", known) == ["1.19", "2.4"]


@pytest.mark.asyncio
async def test_add_performance_puts_each_games_xg_the_right_way_round(monkeypatch):
    asked = []

    async def performance(mid):
        return {"home": perf(), "away": None}

    async def game_xg(event_id):
        asked.append(event_id)
        if event_id == 2:
            raise RuntimeError("boom")
        return {"home": 1.5, "away": 0.5, "estimated": event_id == 4} if event_id != 3 else None
    monkeypatch.setattr(match_brief.bsd_stats, "performance", performance)
    monkeypatch.setattr(match_brief.bsd_stats, "game_xg", game_xg)
    pack = form_pack()
    for e in pack["context"]["research"]["form"]["home"]["overall"]:
        e.pop("xg")
    await match_brief.add_performance(pack)
    h, a = (pack["context"]["research"]["form"][s]["overall"] for s in ("home", "away"))
    assert h[0]["xg"] == [1.5, 0.5] and "xg" not in h[1] and "xg" not in h[2] and a[0]["xg"] == [0.5, 1.5] and a[0]["xg_estimated"] is True       # an away game: own side first
    assert sorted(asked) == [1, 2, 3, 4] and pack["performance"]["home"]["season"]["xgf"] == 23.0

    async def down(mid):
        raise RuntimeError("no BSD")
    monkeypatch.setattr(match_brief.bsd_stats, "performance", down)
    assert "performance" not in await match_brief.add_performance(form_pack())          # the brief goes on without it
    asked.clear()
    await match_brief.add_performance(form_pack(linked=False))
    assert asked == []


def test_form_lists_stored_without_game_ids_are_read_again():
    r = form_pack()["context"]["research"]
    assert match_brief._without_ids(r) is False and match_brief._without_ids({}) is False
    r["form"]["home"]["overall"][0].pop("event_id")
    assert match_brief._without_ids(r) is True


# ----------------------------------------------------------------------------------------------- which team is more negatively affected
def burden_pack(home_out=(), away_out=(), rest=(3.0, 3.0), form=("WWWWW", "LLLLL"), xg=(0.5, -0.2)):
    """Absentees as (name, minutes of 900, status, expected return)."""
    squad = lambda rows: [{"id": i, "name": r[0], "apps": 10, "min": r[1], "goals": 1, "assists": 0, "rating": 7.0} for i, r in enumerate(rows)] + [{"id": 99, "name": "Ever Present", "apps": 10, "min": 900, "goals": 2, "assists": 1, "rating": 7.1}]
    absent = lambda rows: [{"player_id": i, "name": r[0], "availability": r[2], "injury_type": "", "expected_return": r[3] if len(r) > 3 else None, "position": "M"} for i, r in enumerate(rows)]
    score = {"W": "1-0", "D": "1-1", "L": "0-1"}
    runs = {x: [game(f"2026-12-0{i + 1}", "Opp", score[c]) for i, c in enumerate(f)] for x, f in zip(("home", "away"), form)}
    last = lambda d: {"last": [{"date": "d", "opponent": "o", "home": True, "competition": "league", "round": None, "days": -d, "result": "W 1-0"}], "next": []}
    season = lambda d: perf(season={**perf()["season"], "xgf": 18 * (1 + d), "xga": 18.0})
    pack = fake_pack(performance={"home": season(xg[0]), "away": season(xg[1])})
    pack["context"] = {"situation": {"schedule": {"home": last(rest[0]), "away": last(rest[1])}},
                       "research": {"form": {x: {"overall": r, "venue": r} for x, r in runs.items()}, "squads": {"home": squad(home_out), "away": squad(away_out)}}}
    pack["news"] = {**pack["news"], "lineups": None, "absences": {"home": absent(home_out), "away": absent(away_out)}}
    return pack


def more(pack):
    return {r["what"]: r["more"] for r in match_brief.burdens(pack)}


def test_what_weighs_on_each_team_is_compared_the_right_way_round():
    p = burden_pack(home_out=[("Key Man", 810, "injured")], rest=(3.0, 6.0))
    assert more(p) == {"players missing": "home", "rest": "home", "last five games": "away", "home and away run": "away", "chances this season": "away"}
    t = match_brief.render_facts(p, docs=[])
    for needle in ("WHAT WEIGHS ON EACH TEAM", "players missing: more against Liverpool (regulars' worth of season minutes lost, where 1.0 is one player who has played every minute: Liverpool 0.9 (Key Man) v Tottenham 0.0)",
                   "rest: more against Liverpool (days since the last game: Liverpool 3.0 v Tottenham 6.0)", "last five games: more against Tottenham (points: Liverpool 15 v Tottenham 0)",
                   "Count: more against Liverpool on 2, more against Tottenham on 3."):
        assert needle in t, needle
    assert match_brief.burden_balance(match_brief.burdens(p)) == (None, "even") and match_brief.burden_balance(match_brief.burdens(burden_pack())) == ("away", "clearly")


def test_small_differences_are_level_and_missing_data_is_left_out():
    p = burden_pack(home_out=[("Squad Man", 180, "injured")], rest=(6.0, 9.0), form=("WDLWL", "WDLWD"), xg=(0.1, 0.0))
    assert set(more(p).values()) == {None}                         # 20% of one player, a long break for both, one point, a tenth of a goal
    assert match_brief.burden_balance(match_brief.burdens(p)) == (None, "even")
    bare = fake_pack()
    assert match_brief.burdens(bare) == [] and match_brief.burden_facts(bare) == "" == match_brief.burden_section(bare)


def test_doubtful_players_can_leave_the_absences_open():
    day = KO.strftime("%Y-%m-%d")
    p = burden_pack(home_out=[("Doubt", 880, "doubtful"), ("Due Back", 450, "injured", day)], away_out=[("Banned", 600, "suspended", day)])
    row = match_brief.burdens(p)[0]
    assert row["more"] is None and row["depends"] and "Liverpool 0.0 v Tottenham 0.7 (Banned); if the doubtful players miss out too: Liverpool 1.5 (Doubt, Due Back) v Tottenham 0.7" in row["text"]
    sec = match_brief.burden_section(p)
    assert "- **Players missing: depends on the doubtful players.** Regulars' worth" in sec and "does not mean that it will lose" in sec and "level or open on 2" in sec


def test_the_named_team_is_read_from_the_line():
    f = lambda who: match_brief.affected_side(f"**Verdict** \u2013 Hard; Liverpool lead.\n\n{who}\n\n**Why it is hard to call**\n1. x", fake_pack())
    assert f("**More negatively affected: Tottenham** \u2013 more than Liverpool, who lost nobody.") == "away"
    assert f("**More negatively affected: LIVERPOOL**\nTwo regulars are out.") == "home" and f("### More negatively affected: Liverpool") == "home"
    assert f("**More negatively affected:** Liverpool - two are out") == "home" and f("**More negatively affected: about equal** - both miss one") == "equal"
    assert f("") is None and f("**More negatively affected: hard to say**") is None


def test_naming_the_other_team_needs_an_article():
    p, f = burden_pack(), match_brief.affected_problems                # everything decided speaks against Tottenham
    line = "**Verdict** \u2013 Clear.\n\n**More negatively affected: {}** \u2013 {}\n\n**What still leaves it open**\n1. A thing [4]"
    assert f(line.format("Tottenham", "form."), p) == []
    assert "clearly more against Tottenham" in f(line.format("Liverpool", "tired."), p)[0] and len(f(line.format("about equal", "both."), p)) == 1        # the [4] belongs to another part
    assert f(line.format("Liverpool", "three players fell ill today [3]."), p) == []
    assert "is missing" in f("**Verdict** Clear.", p)[0]


def test_the_tool_says_it_when_the_model_does_not():
    f = match_brief.ensure_affected
    t = f("**Verdict** \u2013 Clear.\n\n**What still leaves it open**\n1. x", burden_pack())
    assert t.index("**Verdict**") < t.index("**More negatively affected: Tottenham** - worked out by the tool") < t.index("**What still leaves it open**")
    assert match_brief.affected_side(t, burden_pack()) == "away" and f(t, burden_pack()) == t
    assert "about equal" in f("x", burden_pack(home_out=[("Key Man", 810, "injured")])) and "not known" in f("x", fake_pack())
    assert f("**More negatively affected: hard to say** - x\n\n**Why it is hard to call**\n1. y", burden_pack()).count("More negatively affected") == 1


def test_both_copy_prompts_ask_for_it_too():
    assert "WHICH TEAM IS MORE NEGATIVELY AFFECTED" in match_brief.gemini_prompt("F") and "which team is more negatively affected" in match_brief.round_prompt(["F"], "R")


def test_the_kind_of_burden_is_checked():
    """A live run named the right team 'mainly' for its team news although the absences were about level and the form was not."""
    p, f = burden_pack(), match_brief.affected_problems
    line = "**More negatively affected: {}** \u2013 {}\n\n**Why it is hard to call**\n1. x"
    assert "What is against Tottenham is form, not team news." in match_brief.burden_facts(p) and "against Liverpool is" not in match_brief.burden_facts(p)
    assert "mainly form, not team news" in f(line.format("Tottenham", "The impact is mainly **team news** [3]."), p)[0]
    assert f(line.format("Tottenham", "This is mainly form, not team news."), p) == [] and f(line.format("Tottenham", "Ten points fewer; their main absentee is back."), p) == []
    q = burden_pack(home_out=[("Key Man", 810, "injured")])
    assert f(line.format("Liverpool", "Mainly team news: Key Man is out."), q) == [] and "mainly team news, not form" in f(line.format("Liverpool", "It is mostly their form."), q)[0]


def test_other_slips_of_that_live_run_are_caught():
    m = match_brief
    assert m.clean_answer("out [5\u201112\u20119\u201110] and [1, 2], back [3], 2026-12-30, [12]") == "out [5][12][9][10] and [1][2], back [3], 2026-12-30, [12]"
    both = "**How they are playing** \u2013 Liverpool create more. {}\n\n**Still unknown** \u2013 Tottenham's keeper"
    assert m.one_team_left_out(both.format(""), fake_pack()) == ["'How they are playing' says nothing about Tottenham"]
    assert m.one_team_left_out(both.format("Spurs and Tottenham do not."), fake_pack()) == [] and m.one_team_left_out("no such part", fake_pack()) == []
    f = lambda t: m.wrong_comparisons(t, fake_pack(), "")
    assert len(f("season xG created (+0.57) versus allowed (\u20110.01) is the only measure")) == 1
    assert f("xG created minus allowed (-0.01)") == [] and f("xG created-minus-allowed -0.01") == [] and f("it allowed 0.59 a game") == []
    p = burden_pack(form=("WLLDW", "LLLLL"))                         # every result there is by one goal
    g = lambda t: m.false_margin_claims(t, p)
    assert g("Liverpool had 2 defeats by a single goal") == [] and g("Liverpool: two of their three defeats by a single goal") == []
    assert len(g("Liverpool had 1 win, with 3 defeats by a single goal")) == 1 and len(g("Liverpool had three wins by one goal")) == 1


def test_xg_keeps_its_spelling_in_the_section():
    assert "** xG created minus allowed a game" in match_brief.burden_section(burden_pack())


def test_a_close_call_is_marked_and_changes_only_with_news():
    """Two live runs on the same match named different teams: the data leaned only slightly, and the absences hung on doubtful players."""
    p = burden_pack(home_out=[("James Hill", 880, "doubtful")], away_out=[("Victor Lindel\u00f6f", 700, "doubtful"), ("Tyrone Mings", 300, "suspended")], xg=(0.9, -0.1), form=("LLLLW", "WWWDL"))
    rows = match_brief.burdens(p)
    assert [r["more"] for r in rows] == [None, None, "home", "home", "away"] and match_brief.burden_balance(rows) == ("home", "slightly")
    assert "ON BALANCE: slightly more against Liverpool." in match_brief.burden_facts(p) and "**On balance: slightly more against Liverpool** (more against Liverpool on 2" in match_brief.burden_section(p)
    f = match_brief.affected_problems
    line = "**More negatively affected: {}** \u2013 {}\n\n**Why it is hard to call**\n1. x"
    assert f(line.format("Liverpool", "form."), p) == [] == f(line.format("about equal", "form against absences."), p)
    assert len(f(line.format("Tottenham", "they look weaker."), p)) == 1 and len(f(line.format("Tottenham", "Mings is suspended [3]."), p)) == 1          # BSD's list has that already
    assert f(line.format("Tottenham", "Lindel\u00f6f is confirmed out [3]."), p) == [] and len(f(line.format("Tottenham", "Lindel\u00f6f is doubtful [3]."), p)) == 1
    assert f(line.format("Tottenham", "Mings is suspended [3]. Hill is fit again [4]."), p) == []
    assert "mainly form" in f(line.format("Liverpool", "mainly a **team\u2011news** issue: Hill is doubtful [1]."), p)[0]
    t = match_brief.ensure_affected(line.format("Liverpool", "form."), p)
    assert "**More negatively affected: Liverpool (slightly)** \u2013 form." in t and match_brief.affected_side(t, p) == "home" and match_brief.ensure_affected(t, p) == t
    clear = burden_pack()
    assert "(slightly)" not in match_brief.ensure_affected(line.format("Tottenham", "form."), clear)


def test_changes_the_articles_confirm_are_counted():
    """Lines from two live runs: a left-back suspended and a midfielder banned that BSD did not list, and two listed players who were back."""
    mk = lambda names: [{"id": i, "name": n, "apps": 10, "min": 900 - 90 * i, "goals": 0, "assists": 0, "rating": 7.0} for i, n in enumerate(names)]
    p = burden_pack(form=("WWWWW", "WWWWW"), xg=(0, 0))
    p["context"]["research"]["squads"] = {"home": mk(["Adrien Truffert", "James Hill", "Veljko Milosavljevi\u0107", "Lewis Cook", "Evanilson"]), "away": mk(["Jo\u00e3o Gomes", "Abel Bretones", "Enzo Boyomo", "Alysson"])}
    ab = lambda i, n, st: {"player_id": i, "name": n, "availability": st, "injury_type": "", "expected_return": None, "position": "D"}
    p["news"]["absences"] = {"home": [ab(1, "James Hill", "doubtful")], "away": [ab(1, "Abel Bretones", "injured"), ab(2, "Enzo Boyomo", "suspended")]}
    notes = {"home": "- Adrien Truffert \u2013 suspended (five yellow cards), confirmed by club in [9] (2026\u201112\u201130) and [12]. He will miss the Villa game.\n"
                     "- James Hill \u2013 not mentioned as injured or suspended in any document; availability is unverified [9].\n- Veljko Milosavljevi\u0107 \u2013 out (quad injury) mentioned in [5]; still out.\n"
                     "- Lewis Cook \u2013 not mentioned in any document; status unverified.\n- Evanilson \u2013 available, mentioned in [12].\n- Marco Rose \u2013 manager, out of patience, confirmed [9]\n- \u00c1dri\u00e1n Truffert \u2013 suspended (confirmed) \u2013 already covered.",
             "away": "- **Jo\u00e3o Gomes** \u2013 suspended (second of two\u2011game ban) \u2013 listed as absent in Mirror [13] and Al Jazeera [16].\n- Abel Bretones \u2013 fit, competing for left\u2011back spot [14].\n"
                     "- Alysson \u2013 personal matters, may miss \u2013 reported by Mirror [13]\n- Enzo Boyomo \u2013 suspended, confirmed [14]"}
    got = match_brief.article_changes(p, notes)
    assert [(c["name"], c["kind"], c["cite"]) for c in got["home"]] == [("Adrien Truffert", "out", "[9][12]")]
    assert [(c["name"], c["kind"], c["listed"]) for c in got["away"]] == [("Jo\u00e3o Gomes", "out", False), ("Abel Bretones", "back", True), ("Enzo Boyomo", "out", True)]
    before = match_brief.burdens(p)[0]["text"]
    row = match_brief.burdens({**p, "article_changes": got})[0]
    assert "Liverpool 0.0 v Tottenham 1.7 (Abel Bretones, Enzo Boyomo)" in before
    assert "Liverpool 1.0 (Adrien Truffert) v Tottenham 1.8 (Jo\u00e3o Gomes, Enzo Boyomo)" in row["text"]
    assert "not on BSD's list: Adrien Truffert of Liverpool [9][12] (100% of the minutes), Jo\u00e3o Gomes of Tottenham [13][16] (100% of the minutes); not counted, back according to the articles: Abel Bretones of Tottenham [14]" in row["text"]
    both = {**notes, "away": "- Abel Bretones \u2013 fit [14]\n- Abel Bretones \u2013 out, confirmed [15]\n- Boyomo \u2013 doubtful [2]"}
    assert match_brief.article_changes(p, both)["away"] == [] and match_brief.article_changes(p, {}) == {"home": [], "away": []}
    # news already counted is no reason to go against the balance
    assert not match_brief._newer_news("Truffert is suspended [9].", {**p, "article_changes": got}) and match_brief._newer_news("Truffert is suspended [9].", p)


def test_whose_form_is_worse_is_checked_in_the_line():
    """A live run called ten points from five games the 'poorer recent form' against four."""
    p = burden_pack(home_out=[("Key Man", 810, "injured")], form=("LLLLW", "WWWDL"), xg=(0.9, -0.1))
    f, line = match_brief.affected_problems, "**More negatively affected: Liverpool** \u2013 {}\n\n**Why it is hard to call**\n1. x"
    assert "What is against Liverpool is both its team news and its form." in match_brief.burden_facts(p)
    assert "recent form is worse at Liverpool, not Tottenham" in f(line.format("Key Man is out, while Tottenham's main drawback is its poorer recent form."), p)[0]
    assert "both team news and form" in f(line.format("The weight comes mainly from team news rather than form."), p)[0]
    for fine in ("Liverpool's poor recent form and Key Man's absence weigh most.", "Mainly team news, with form on top.", "Both count, while Tottenham allow more chances."):
        assert f(line.format(fine), p) == [], fine


def test_names_of_the_tools_own_lines_are_not_shown_as_sources():
    assert match_brief.drop_labels("against stronger sides) [WHAT WEIGHS ON EACH TEAM]. More (RECORDS COMPARED) [3].") == "against stronger sides). More [3]."


# ----------------------------------------------------------------------------------------------- why the bookie may see a tough bet
def tough(pack):
    return {r["label"]: r["points"] for r in match_brief.tough_factors(pack)}


BOOKIE = "**Why the bookie may see a tough bet: {}** \u2013 Most people will probably see the recent results first and miss what {} says about this match."


def test_the_factors_behind_a_tough_bet():
    even = burden_pack(form=("WWWLL", "WWLLL"), xg=(-0.2, 0.5))
    assert tough(even)["evenly matched teams"] >= 2 and "Liverpool is ahead on" in match_brief.tough_facts(even)
    # the better side misses regulars; the same absences in the weaker side are no reason
    hurt = [("Key Man", 810, "injured"), ("Other Man", 810, "injured")]
    assert tough(burden_pack(home_out=hurt))["absences in the stronger team"] == 3
    assert "absences in the stronger team" not in tough(burden_pack(away_out=hurt))
    assert "doubt over key players" in tough(burden_pack(home_out=[("Key Man", 810, "doubtful")]))
    # the better side is away and poor there, the hosts strong at home
    p = burden_pack(form=("WWWLL", "WWWWW"), xg=(-0.5, 0.5))
    p["context"]["research"]["form"]["away"]["venue"] = [game(f"2026-12-0{i + 1}", "Opp", "0-1") for i in range(5)]
    p["context"]["research"]["form"]["away"]["overall"] = [game(f"2026-11-0{i + 1}", "Opp", "3-0") for i in range(5)]
    assert match_brief.performance_points(p) is not None and "None" not in match_brief.tough_facts(p)
    draws = burden_pack()
    for x in ("home", "away"):
        draws["performance"][x]["season"] = {**draws["performance"][x]["season"], "played": 20, "drawn": 8}
    assert tough(draws)["teams that draw often"] == 2 and "drew 8 of 20 league games" in match_brief.tough_facts(draws)


def test_no_strong_factor_is_said_plainly_and_missing_data_gives_no_section():
    p = burden_pack(form=("WWWWW", "LLLLL"), xg=(0.5, -0.2))
    for r in (e for x in ("home", "away") for part in p["context"]["research"]["form"][x].values() for e in part):
        r["score"] = {"W": "3-0", "L": "0-3"}[r["result"]]
    weak = [r for r in match_brief.tough_factors(p) if r["points"] > 1]
    if not weak:
        assert "NO CLEAR FACTOR" in match_brief.tough_facts(p) and "**No clear factor.**" in match_brief.tough_section(p)
    assert match_brief._top_factors([]) == ["no clear factor"] and match_brief._top_factors([{"label": "tight games", "points": 1}]) == ["no clear factor"]
    empty = {**fake_pack(), "performance": {}, "context": {}}
    assert match_brief.tough_section(empty) == "" and match_brief.tough_problems("x", empty) == [] and match_brief.ensure_tough("x", empty) == "x"


def test_the_bookie_part_must_name_the_strongest_factor_or_cite_news():
    p = burden_pack(home_out=[("Key Man", 810, "injured"), ("Other Man", 810, "injured")])
    top = match_brief._top_factors(match_brief.tough_factors(p))
    assert "absences in the stronger team" in top
    assert match_brief.tough_problems(BOOKIE.format(top[0].upper(), "this"), p) == []
    assert "must be" in match_brief.tough_problems(BOOKIE.format("bad weather", "this"), p)[0]
    assert match_brief.tough_problems(BOOKIE.format("bad weather", "the storm [3]"), p) == []
    assert "is missing" in match_brief.tough_problems("**Verdict** - hard.", p)[0]
    text = match_brief.ensure_tough("**Verdict** - hard.\n\n**Why it is hard to call**\n1. x", p)
    assert f"**Why the bookie may see a tough bet: {top[0]}** - worked out by the tool, as the AI did not say" in text and text.index("Why the bookie") < text.index("Why it is hard")
    sec = match_brief.tough_section(p)
    assert "### What makes it a tough bet" in sec and "not a fact" in sec and "(strong).**" in sec


def test_only_the_bookie_part_may_name_the_bookie_and_never_a_price():
    text = ("**Verdict** - hard. The bookies like it.\n\n" + BOOKIE.format("EVENLY MATCHED TEAMS", "the jackpot") + " The bookie probably counts on that. Pinnacle has the odds at 2.10. Fans miss it.\n\n"
            "**Why it is hard to call**\n1. Salah is out [1]. The jackpot is big.")
    out, n = match_brief.strip_answer(text)
    assert "The bookie probably counts on that. Fans miss it.\n\n**Why it is hard to call**\n1. Salah is out [1]." in out
    assert n == 3 and "2.10" not in out and "bookies like" not in out and "jackpot is big" not in out
    assert match_brief.strip_answer("The odds are 2.0. Salah is out.") == match_brief.strip_market("The odds are 2.0. Salah is out.")


def test_slips_of_the_live_run_in_the_bookie_part():
    line = BOOKIE.format("EVENLY MATCHED TEAMS", "xG")
    out, n = match_brief.strip_answer(line + " This split makes the market uncertain, which is why the bookmaker likely chose it [WHAT MAKES IT A TOUGH CALL]. The market undervalues them.")
    assert match_brief.drop_labels(out) == line + " This split makes the outcome uncertain, which is why the bookmaker likely chose it." and n == 1
    assert match_brief.drop_labels("a jackpot\u202f.") == "a jackpot."
    assert match_brief.strip_answer(line + " It makes the market uncertain.\n\n**Why it is hard to call**")[0].endswith("the outcome uncertain.\n\n**Why it is hard to call**")
    assert match_brief.drop_labels("four points . Then 1.5 xG , fine") == "four points. Then 1.5 xG, fine"
    # a good record against teams above is not a result that misleads
    p = burden_pack()
    assert "holds its own" not in " ".join(r["text"] for r in match_brief.tough_factors(p) if r["label"] == "results that mislead")
