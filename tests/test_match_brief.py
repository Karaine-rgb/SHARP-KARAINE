import asyncio
import json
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
    pack = fake_pack()
    ok = {"title": "Liverpool vs Tottenham preview", "content": "x"}
    assert match_brief.relevant(ok, pack) and match_brief.relevant({"title": "t", "content": "news on the Spurs? no: Tottenham injuries"}, pack)
    assert not match_brief.relevant({"title": "El Puerto de Mexico", "content": "department store"}, pack)
    pack2 = fake_pack(match={**pack["match"], "home": "Manchester City", "away": "Hull City"})
    assert match_brief.relevant({"title": "Manchester derby", "content": ""}, pack2) and not match_brief.relevant({"title": "Leeds City council", "content": ""}, pack2)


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
    assert seen["body"]["max_completion_tokens"] == 1400 and seen["body"]["reasoning_effort"] == "medium" and seen["body"]["messages"][0] == {"role": "system", "content": "sys"}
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
    pack = {"match": {"id": 7, "home": "Liverpool", "away": "Tottenham", "league": "England - Premier League", "kickoff": KO, "round": "R1"},
            "pinnacle": {"now": [0.452, 0.281, 0.267], "open": [0.43, 0.29, 0.28], "move_pp": [2.2, -0.9, -1.3], "snapshots": 12, "margin_pct": 3.2,
                         "first_at": NOW.isoformat(), "last_at": NOW.isoformat()},
            "ah": {"opening": -0.5, "current": -0.75, "shift": -0.25, "magnitude": 0.25, "direction": "home"},
            "engine": {"favorite": "home", "lead_change": False, "confirming_move_pp": 2.0, "confidence": "moderate"},
            "steam": [{"side": "home", "magnitude_pp": 2.4, "timing": "early", "hours_before_kickoff": 20.0, "swings": [{"change_pp": 2.4}]}],
            "views": {"linked": True, "agreement": {"same_favourite": False}, "alerts": [{"kind": "kickoff", "old": "a", "new": "b", "text": "BSD moved the kickoff"}],
                      "sources": [{"name": "pinnacle", "probs": [0.452, 0.281, 0.267], "delta_pp": [0, 0, 0], "extra": {}},
                                  {"name": "model", "probs": [0.5, 0.247, 0.253], "delta_pp": [4.8, -3.4, -1.4], "extra": {"xg_home": 1.86, "xg_away": 1.08, "over25": 0.6}},
                                  {"name": "polymarket", "probs": [0.512, 0.244, 0.244], "delta_pp": [6.0, -3.7, -2.3], "extra": {"liquidity": 291142.2}}],
                      "context": {"form_home": {"matches": 5, "form": "WDLLW", "won": 2, "drawn": 1, "lost": 2, "goals_for": 7, "goals_against": 8, "points_per_match": 1.4}, "form_away": None,
                                  "h2h": {"meetings": 74, "home_wins": 39, "draws": 18, "away_wins": 17, "avg_goals": 3.1, "recent": [{"date": "2026-09-15", "home": "Liverpool", "score": "3-1"}]}}},
            "news": {"linked": True, "checked_at": "x", "absences": {"home": [{"name": "Hurt D", "availability": "injured", "injury_type": "Knee", "expected_return": "2027-01-10"}], "away": []},
                     "lineups": {"status": "predicted", "home": {"formation": "4-3-3"}, "away": None}}}
    pack.update(over)
    return pack


def test_render_facts_carries_every_section():
    t = match_brief.render_facts(fake_pack())
    for needle in ("Liverpool (home) vs Tottenham (away)", "45.2%", "margin 3.2%", "+2.2 pts", "opened at -0.5, now -0.75", "FAVOURITE READING: Liverpool",
                   "STEAM MOVE: Liverpool +2.4 pts", "early (20.0 h", "BSD GOALS MODEL", "expected goals 1.86-1.08", "vs Pinnacle +4.8/-3.4/-1.4", "POLYMARKET", "liquidity $291,142",
                   "do not name the same favourite", "SCHEDULE ALERT: BSD moved the kickoff", "FORM Liverpool: WDLLW", "HEAD TO HEAD: 74 meetings",
                   "OUT/DOUBTFUL for Liverpool", "Hurt D (injured, Knee, back about 2027-01-10)", "OUT/DOUBTFUL for Tottenham: nobody listed", "LINEUPS: predicted (BSD's prediction, not official); Liverpool 4-3-3"):
        assert needle in t, needle
    assert "None" not in t


def test_render_facts_with_little_data():
    t = match_brief.render_facts(fake_pack(pinnacle=None, ah=None, engine=None, steam=[], views=None, news=None))
    assert t.startswith("MATCH: Liverpool (home) vs Tottenham (away)") and "no price stored yet" in t and "None" not in t


def test_prompts_keep_the_rules():
    facts = match_brief.render_facts(fake_pack())
    g = match_brief.gemini_prompt(facts)
    assert facts in g and "use web search" in g and "Do not invent facts" in g and "no pick" in g.lower() and "hard (or easier) to bet on" in g
    r = match_brief.round_prompt([facts, facts], "R1")
    assert "--- MATCH 2 ---" in r and "2 in all" in r and "hardest to easiest" in r and "Give no picks" in r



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
    pack["views"]["context"]["situation"] = SITUATION
    t = match_brief.render_facts(pack)
    for needle in ("SITUATION: Round 16 | away side travels 283 km | forecast: rain, 13 C, wind 20.7", "COACHES: Liverpool: Coach A (attacking, usually 4-2-3-1); Tottenham: Coach B",
                   "TABLE Liverpool: position 4, 26 pts from 15, goal difference +6, last five DLWDW, in the Champions League places", "TABLE Tottenham: position 12",
                   "SCHEDULE Liverpool (rest before this match: 3.0 days): last: 2026-12-12 Leeds (H) D 0-0; 2026-12-16 Cup Rivals (H) W 4-2 [League Cup, Quarterfinals] | next: 2026-12-26 Hull (A) [] in 7 d".replace(" []", ""),
                   "REFEREE: Ref Eree (110 matches, 4.4 yellow and 0.19 red cards a match, 2.6 goals a match)"):
        assert needle in t, needle
    assert "SCHEDULE Tottenham" not in t and "None" not in t


# ----------------------------------------------------------------------------------------------- the research run: pure parts
def doc(n, url, title="Liverpool vs Tottenham preview", published="2026-12-18", content="Liverpool Tottenham injuries"):
    return {"n": n, "url": url, "title": title, "published": published, "content": content, "page": None}


def test_search_plan_for_an_english_league_uses_the_national_outlets():
    plan = match_brief.search_plan(fake_pack())
    assert len(plan) == 6 and all("Liverpool" in q["q"] or "Tottenham" in q["q"] for q in plan) and "Premier League" in plan[0]["q"]
    assert sum(1 for q in plan if q.get("domains")) == 2 and "skysports.com" in plan[1]["domains"] and not any(q.get("country") for q in plan)
    assert match_brief.preferred_domains()[0] == "sportsmole.co.uk" and "skysports.com" in match_brief.preferred_domains()


def test_search_plan_for_a_spanish_league_searches_each_club_in_spanish():
    pack = fake_pack()
    pack["match"] = {**pack["match"], "home": "Sevilla", "away": "Real Racing Club", "league": "Spain - La Liga"}
    plan = match_brief.search_plan(pack)
    local = [q for q in plan if q.get("country")]
    assert len(plan) == 6 and [q["country"] for q in local] == ["spain", "spain"] and [q["language"] for q in local] == ["es", "es"] and all(q["topic"] == "general" for q in local)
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
    out = match_brief.rank_for_reading(docs, fake_pack(), pref, k=5)
    urls = [d["url"] for d in out]
    assert "https://www.youtube.com/watch?v=abc" not in urls and "https://www.premierleague.com/en/video/4194254/x" not in urls
    assert sum(1 for u in urls if "skysports.com" in u) == 2                          # at most two pages a site
    assert ("skysports.com" in urls[0] or "sportsmole" in urls[0]) and urls[-1] == "https://random.example/a"      # preferred sites first, the unknown site last


def test_parse_reader_variants():
    notes, fu = match_brief.parse_reader("NOTES:\n- Van Dijk doubtful [4]\n- 4-2-3-1 [1]\nFOLLOWUPS:\n- Van Dijk knee injury update\n2. Tottenham Tonali suspension\n- Van Dijk knee injury update\n- x")
    assert notes == "- Van Dijk doubtful [4]\n- 4-2-3-1 [1]" and fu == ["Van Dijk knee injury update", "Tottenham Tonali suspension"]
    verbose = ("NOTES:\n- x\nFOLLOWUPS:\n- “Liverpool Premier League table December 2026” – to confirm current league position\n"
               "- Virgil van Dijk injury update – latest medical status and expected return\n- \"Tottenham Tonali fitness\" (to verify)\n- " + "word " * 20)
    assert match_brief.parse_reader(verbose)[1] == ["Liverpool Premier League table December 2026", "Virgil van Dijk injury update", "Tottenham Tonali fitness"]
    notes, fu = match_brief.parse_reader("FOLLOWUPS:\n- Van Dijk knee injury update\nNOTES:\n- a [1]\n- Tonali omitted after")      # follow-ups first, notes cut short
    assert fu == ["Van Dijk knee injury update"] and notes == "- a [1]\n- Tonali omitted after"
    assert match_brief.parse_reader("NOTES:\n- only notes here")[1] == []
    notes, fu = match_brief.parse_reader("just some text without markers")
    assert notes == "just some text without markers" and fu == []
    assert len(match_brief.parse_reader("NOTES:\n- a\nFOLLOW-UPS:\n" + "\n".join(f"- query number {i} here" for i in range(9)))[1]) == 3


def test_messages_respect_the_size_caps():
    pack = fake_pack()
    docs = [{**doc(i, f"https://x.test/{i}", content="c" * 900), "page": "p" * 2600 if i <= 4 else None} for i in range(1, 11)]
    msg = match_brief.reader_message(pack, docs, 13000)
    assert len(msg) <= 13000 and msg.startswith("MATCH: Liverpool (home) vs Tottenham (away)") and "[1] " in msg
    big = match_brief.synth_message("F" * 5000, "N" * 4000, docs, docs[:3], 9000)
    assert len(big) <= 9000 and "SOURCES:" in big and big.rstrip().endswith("makes it a jackpot-draw fit?")
    small = match_brief.synth_message("facts", "", docs[:2], [], 15000)
    assert "NOTES FROM ARTICLES:\n(none)" in small and "FOLLOW-UP SEARCH RESULTS" not in small


# ----------------------------------------------------------------------------------------------- the research run
READER_REPLY = "FOLLOWUPS:\n- Van Dijk knee injury update\n- Tottenham predicted lineup Vicario\nNOTES:\n- Van Dijk doubtful with a knee problem [1]\n- Spurs without a win in three [2]"
WRITER_REPLY = "**Team news**\n- Van Dijk is doubtful [1]\n- Spurs winless in three 【2】"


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
        return httpx.Response(200, json={"model": "openai/gpt-oss-120b", "choices": [{"message": {"content": READER_REPLY if len(state["chats"]) == 1 else WRITER_REPLY}}],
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
async def test_run_ask_searches_reads_pages_takes_notes_follows_up_and_writes(wired):
    steps = []
    out = await match_brief.run_ask(7, lambda step, detail="": steps.append(step))
    # searches: 6 planned + 2 follow-ups from the reader's notes; the national-outlet queries carry include_domains
    qs = wired["searches"]
    assert len(qs) == 8 and sum(1 for b in qs if "include_domains" in b) == 2 and "skysports.com" in qs[1]["include_domains"] and "exclude_domains" in qs[0]
    assert [b["query"] for b in qs[6:]] == ["Van Dijk knee injury update", "Tottenham predicted lineup Vicario"]
    # pages: at most 6 read, with the match question as the focus
    ex = wired["extract"]
    assert 1 <= len(ex["urls"]) <= 6 and "injuries" in ex["query"] and "Liverpool Tottenham" in ex["query"]
    assert out["pages_read"] == len(ex["urls"]) - 1 and out["followups"] == ["Van Dijk knee injury update", "Tottenham predicted lineup Vicario"]
    # model calls: reader sees page text, writer sees facts + notes + sources
    reader, writer = wired["chats"]
    assert "FULL TEXT of https://" in reader["messages"][1]["content"] and reader["messages"][0]["content"].startswith("You read football news excerpts")
    wmsg = writer["messages"][1]["content"]
    assert "FACTS:\nMATCH: Liverpool (home)" in wmsg and "Van Dijk doubtful with a knee problem [1]" in wmsg and "SOURCES:\n[1] " in wmsg and "FOLLOW-UP SEARCH RESULTS" in wmsg
    assert writer["max_completion_tokens"] == 1500 and writer["reasoning_effort"] == "medium" and reader["max_completion_tokens"] == 1700 and reader["reasoning_effort"] == "low" and "AT MOST 380 words" in writer["messages"][0]["content"] and "UNCERTAINTY SIGNALS" in writer["messages"][0]["content"]
    # answer: citations normalised, sources flagged
    assert out["answer"] == "**Team news**\n- Van Dijk is doubtful [1]\n- Spurs winless in three [2]" and out["notes"].startswith("- Van Dijk doubtful")
    cited = {s["n"] for s in out["sources"] if s["cited"]}
    assert cited == {1, 2} and any(s["read_in_full"] for s in out["sources"]) and all("junk" not in s["url"] for s in out["sources"])
    assert len({s["url"] for s in out["sources"]}) == len(out["sources"]) <= match_brief.MAX_DOCS
    # budgets and storage
    assert (await wired["tl"].snapshot())["used"] == out["searches_used"] == 8 + 2 and (await wired["gl"].snapshot())["used"] == 2
    assert (await wired["tokens"].snapshot())["used"] == 3000
    row = wired["db"].inserted[0]
    assert row[1] == "openai/gpt-oss-120b" and row[6].startswith("- Van Dijk") and json.loads(row[4])[0].startswith("Liverpool vs Tottenham preview")
    assert json.loads(row[4])[-2:] == ["Van Dijk knee injury update", "Tottenham predicted lineup Vicario"] and json.loads(row[5])["reader"]["total_tokens"] == 1500
    assert steps[0].startswith("Gathering") and any(x.startswith("Searching the web") for x in steps) and any(x.startswith("Reading the") for x in steps)
    assert any(x.startswith("Following up") for x in steps) and steps[-1] == "Writing the brief"
    assert wired["clock"].slept and all(x <= 61 for x in wired["clock"].slept)      # the second model call only waited out the request gap / window
    assert (await match_brief.latest(7))["notes"] == "n"


@pytest.mark.asyncio
async def test_run_ask_survives_a_failed_page_read_and_a_reader_without_followups(wired, monkeypatch):
    real = wired["tav"]

    async def boom(urls, query, chunks=4):
        raise AiError("Tavily HTTP 500: boom")
    monkeypatch.setattr(real, "extract", boom)
    calls = {"n": 0}

    def reader_then_writer(req):
        calls["n"] += 1
        text = "NOTES:\n- nothing much\n" if calls["n"] == 1 else WRITER_REPLY
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": text}}], "usage": {"total_tokens": 900}})
    wired["groq"]._transport = httpx.MockTransport(reader_then_writer)
    out = await match_brief.run_ask(7)
    assert out["pages_read"] == 0 and out["followups"] == [] and any("500" in e for e in out["search_errors"]) and out["answer"].endswith("[2]")
    assert len(wired["searches"]) == 6                                                  # no follow-up searches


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
    assert p["prompt"].startswith("I am judging how hard") and "Liverpool" in p["facts"] and p["chars"] == len(p["prompt"])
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
    assert "58 matches" in match_brief.SYNTH_SYSTEM and "58 matches" in match_brief.TASK
    assert "START EVERY BULLET WITH THE TEAM" in match_brief.READER_SYSTEM and "ALL eleven names" in match_brief.READER_SYSTEM and "**Check before kickoff**" in match_brief.SYNTH_SYSTEM
    assert "(inference)" in match_brief.SYNTH_SYSTEM and "EARLIER game" in match_brief.READER_SYSTEM and "do not search for those" in match_brief.READER_SYSTEM


@pytest.mark.asyncio
async def test_an_empty_reply_is_retried_once_with_light_reasoning(wired):
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body["reasoning_effort"])
        if body["reasoning_effort"] == "medium":
            return httpx.Response(200, json={"choices": [{"message": {"content": None}, "finish_reason": "length"}], "usage": {"total_tokens": 2200}})
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "FOLLOWUPS:\nNOTES:\n- x" if len(seen) < 3 else WRITER_REPLY}}], "usage": {"total_tokens": 900}})
    wired["groq"]._transport = httpx.MockTransport(handler)
    out = await match_brief.run_ask(7)
    assert seen == ["low", "medium", "low"] and out["answer"].startswith("**Team news**")      # reader low; writer medium came back empty, retried low
    assert (await wired["gl"].snapshot())["used"] == 3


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
        text = READER_REPLY if len(wired["chats"]) == 1 else "**Key absentees**\n- Unai Egiluz: 1 200 min this season, rating 6.5 [1]"
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": text}}], "usage": {"total_tokens": 900}})
    wired["groq"]._transport = httpx.MockTransport(handler)
    out = await match_brief.run_ask(7)
    assert len(out["warnings"]) == 1 and "1 200 min, rating 6.5" in out["warnings"][0] and "unreliable" in out["warnings"][0]
    assert "contain NO season statistics for any absentee" in wired["chats"][1]["messages"][1]["content"]       # the model had been told there were none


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
async def test_a_cut_off_verdict_is_written_again_with_light_reasoning(wired):
    seen = []

    def handler(req):
        body = json.loads(req.content)
        seen.append(body["reasoning_effort"])
        if len(seen) == 1:
            return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "FOLLOWUPS:\nNOTES:\n- x"}, "finish_reason": "stop"}], "usage": {"total_tokens": 800}})
        if len(seen) == 2:                                           # the writer, medium reasoning: cut off mid-sentence
            return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "**Verdict** it is hard because"}, "finish_reason": "length"}], "usage": {"total_tokens": 2200}})
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": WRITER_REPLY}, "finish_reason": "stop"}], "usage": {"total_tokens": 1500}})
    wired["groq"]._transport = httpx.MockTransport(handler)
    steps = []
    out = await match_brief.run_ask(7, lambda step, detail="": steps.append(detail))
    assert seen == ["low", "medium", "low"] and out["answer"].startswith("**Team news**") and out["warnings"] == []
    assert any("cut off" in d for d in steps)
    # still cut off after the retry: the answer is shown with a visible warning
    seen.clear()
    wired["groq"]._transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": "partial"}, "finish_reason": "length"}], "usage": {"total_tokens": 900}}))
    out = await match_brief.run_ask(7)
    assert any("cut off" in w for w in out["warnings"])
