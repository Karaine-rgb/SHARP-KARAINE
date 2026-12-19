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


def groq(handler, model="openai/gpt-oss-120b", **kw):
    lg = ledger("groq", daily_cap=kw.pop("cap", 80))
    return llm.GroqClient("gsk-key", model, lg, "https://groq.test/openai/v1", transport=httpx.MockTransport(handler)), lg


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


def test_search_queries_and_message_fitting():
    qs = match_brief.search_queries(fake_pack())
    assert len(qs) == 4 and all("Liverpool" in q["q"] or "Tottenham" in q["q"] for q in qs) and "Premier League" in qs[0]["q"] and qs[0]["time_range"] == "week"
    results = [{"n": i, "title": f"T{i}", "url": f"https://x.test/{i}", "published": "2026-12-18" if i % 2 else None, "content": "w" * 900} for i in range(1, 9)]
    system, user = match_brief.build_messages("FACTS TEXT", results, 16000)
    assert "[1] T1 (2026-12-18)" in user and "date unknown" in user and "FACTS TEXT" in user and len(user) <= 16000 and "only the FACTS" in system.replace("ONLY", "only")
    system, small = match_brief.build_messages("FACTS TEXT", results, 3000)
    assert len(small) <= 3000 and "FACTS TEXT" in small
    assert "(no web results were found)" in match_brief.build_messages("F", [], 5000)[1]


# ----------------------------------------------------------------------------------------------- ask
class FakeDB:
    def __init__(self):
        self.inserted = []

    async def fetchrow(self, query, *p):
        q = " ".join(query.split())
        if q.startswith("insert into ai_briefs"):
            self.inserted.append(p)
            return {"created_at": NOW}
        if "from ai_briefs" in q:
            return {"created_at": NOW, "model": "m", "answer": "A", "sources": json.dumps([{"n": 1}]), "usage": "{}"} if self.inserted else None
        raise AssertionError(q)


@pytest.fixture
def wired(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(match_brief, "db", fake)

    async def pack(mid):
        return fake_pack()
    monkeypatch.setattr(match_brief, "build_pack", pack)
    state = {"search_calls": [], "chat": None}

    def tav_handler(req):
        body = json.loads(req.content)
        state["search_calls"].append(body["query"])
        n = len(state["search_calls"])
        return httpx.Response(200, json={"results": [{"title": f"R{n}a", "url": f"https://x.test/{n}a", "content": "Liverpool alpha", "published_date": "2026-12-18"},
                                                      {"title": "dup", "url": "https://x.test/shared", "content": "Tottenham same everywhere"}]})

    def groq_handler(req):
        state["chat"] = json.loads(req.content)
        return httpx.Response(200, json={"model": "openai/gpt-oss-120b", "choices": [{"message": {"content": "Hard because X [1]."}}], "usage": {"total_tokens": 900}})
    t, tl = tavily(tav_handler)
    g, gl = groq(groq_handler)
    gl.min_gap_s = 0
    monkeypatch.setattr(web_search, "client", t); monkeypatch.setattr(web_search, "ledger", tl)
    monkeypatch.setattr(llm, "client", g); monkeypatch.setattr(llm, "ledger", gl)
    state.update(db=fake, tav=t, groq=g, tl=tl, gl=gl)
    return state


@pytest.mark.asyncio
async def test_ask_searches_then_asks_the_model_with_only_facts_and_results(wired):
    out = await match_brief.ask(7)
    assert len(wired["search_calls"]) == 4 and out["searches_used"] == 4 and out["answer"] == "Hard because X [1]."
    urls = [s["url"] for s in out["sources"]]
    assert len(urls) == len(set(urls)) == 5 and urls.count("https://x.test/shared") == 1       # the shared result is kept once
    user = wired["chat"]["messages"][1]["content"]
    assert "FACTS:" in user and "Liverpool (home) vs Tottenham (away)" in user and "[1] R1a (2026-12-18)" in user and "What makes this game hard to bet on?" in user
    assert json.loads(wired["db"].inserted[0][3])[0]["n"] == 1 and wired["db"].inserted[0][1] == "openai/gpt-oss-120b"
    assert (await wired["tl"].snapshot())["used"] == 4 and (await wired["gl"].snapshot())["used"] == 1
    assert (await match_brief.latest(7))["answer"] == "A"


@pytest.mark.asyncio
async def test_ask_drops_results_that_name_neither_team(wired, monkeypatch):
    def noisy(req):
        return httpx.Response(200, json={"results": [{"title": "Tottenham & Co", "url": "https://k.test/a", "content": "company profile"},
                                                      {"title": "El Puerto", "url": "https://k.test/b", "content": "department store in Mexico"},
                                                      {"title": "Preview", "url": "https://k.test/c", "content": "Liverpool v Spurs team news"}]})
    t, tl = tavily(noisy)
    monkeypatch.setattr(web_search, "client", t); monkeypatch.setattr(web_search, "ledger", tl)
    out = await match_brief.ask(7)
    assert {s["url"] for s in out["sources"]} == {"https://k.test/a", "https://k.test/c"}      # the one naming neither team is dropped
    assert "El Puerto" not in wired["chat"]["messages"][1]["content"]


@pytest.mark.asyncio
async def test_ask_continues_after_one_failed_search_and_stops_if_all_fail(wired, monkeypatch):
    calls = {"n": 0}

    def flaky(req):
        calls["n"] += 1
        if calls["n"] == 2:
            return httpx.Response(500, text="boom")
        return httpx.Response(200, json={"results": [{"title": "t", "url": f"https://y.test/{calls['n']}", "content": "Liverpool c"}]})
    t, tl = tavily(flaky)
    monkeypatch.setattr(web_search, "client", t); monkeypatch.setattr(web_search, "ledger", tl)
    out = await match_brief.ask(7)
    assert out["searches_used"] == 3 and out["search_errors"] and len(out["sources"]) == 3

    t, tl = tavily(lambda r: httpx.Response(500, text="boom"))
    monkeypatch.setattr(web_search, "client", t); monkeypatch.setattr(web_search, "ledger", tl)
    wired["chat"] = None
    with pytest.raises(AiError, match="no web results"):
        await match_brief.ask(7)
    assert wired["chat"] is None                                                  # nothing was sent to the model


@pytest.mark.asyncio
async def test_ask_refuses_before_spending_when_an_allowance_is_short(wired):
    wired["gl"].daily_cap = 0
    with pytest.raises(AiBudgetExceeded):
        await match_brief.ask(7)
    assert wired["search_calls"] == []                                           # no search credit was used
    wired["gl"].daily_cap = 80
    wired["tl"].monthly_cap = 3
    with pytest.raises(AiBudgetExceeded):
        await match_brief.ask(7)
    assert wired["search_calls"] == []


@pytest.mark.asyncio
async def test_ask_needs_both_keys_and_runs_one_at_a_time(wired, monkeypatch):
    monkeypatch.setattr(web_search, "client", web_search.TavilyClient("", ledger(), "https://t.test"))
    with pytest.raises(AiError, match="TAVILY_API_KEY"):
        await match_brief.ask(7)
    monkeypatch.setattr(web_search, "client", wired["tav"])
    monkeypatch.setattr(llm, "client", llm.GroqClient("", "m", ledger()))
    with pytest.raises(AiError, match="GROQ_API_KEY"):
        await match_brief.ask(7)
    monkeypatch.setattr(llm, "client", wired["groq"])
    async with match_brief._lock:
        with pytest.raises(AiError, match="already running"):
            await match_brief.ask(7)


@pytest.mark.asyncio
async def test_api_endpoints(wired, monkeypatch):
    p = await brief_api.prompt(7)
    assert p["prompt"].startswith("I am judging how hard") and "Liverpool" in p["facts"] and p["chars"] == len(p["prompt"])
    out = await brief_api.ask(brief_api.MatchBody(matchup_id=7))
    assert out["answer"]
    assert (await brief_api.latest(7))["brief"]["answer"] == "A"
    async def missing(mid):
        raise LookupError("no such match")
    monkeypatch.setattr(match_brief, "build_pack", missing)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        await brief_api.prompt(9)
    assert e.value.status_code == 404
    wired["gl"].daily_cap = 0
    async def pack(mid):
        return fake_pack()
    monkeypatch.setattr(match_brief, "build_pack", pack)
    with pytest.raises(HTTPException) as e:
        await brief_api.ask(brief_api.MatchBody(matchup_id=7))
    assert e.value.status_code == 429
    st = await brief_api.status()
    assert st["ai_ready"] is True and st["tavily"]["cap"] == 900 and st["groq"]["model"]


@pytest.mark.asyncio
async def test_a_storage_failure_does_not_lose_the_answer(wired, monkeypatch):
    async def boom(query, *p):
        raise RuntimeError("db down")
    monkeypatch.setattr(wired["db"], "fetchrow", boom)
    out = await match_brief.ask(7)
    assert out["answer"] == "Hard because X [1]." and out["stored"] is False and out["created_at"]


def test_clean_answer_normalises_citation_brackets():
    assert match_brief.clean_answer("Out: Van Dijk【5】 and Endo【9†L1-L3】; see 【FACTS】.") == "Out: Van Dijk[5] and Endo[9]; see (facts)."
    assert match_brief.clean_answer("plain [2] stays") == "plain [2] stays"
    assert "58 matches" in match_brief.SYSTEM and "58 matches" in match_brief.TASK
