import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app import af_api, af_client, af_service
from app.af_budget import RequestBudget
from app.af_client import ApiFootballClient
from tests.test_af_budget import FakeStore

SAMPLE = json.loads((Path(__file__).parent / "data" / "af_odds_sample.json").read_text())
NOW = datetime.now(timezone.utc)


class FakeDB:
    """Answers the odds queries by recognising their SQL."""

    def __init__(self):
        self.link = {"fixture_id": 326090, "start_time": NOW + timedelta(hours=5)}
        self.last = []            # rows for "last stored per bookmaker"
        self.latest = []
        self.first = []
        self.counts = []
        self.pin_latest = None
        self.pin_then = None
        self.candidates = []
        self.odds_today = 0
        self.inserted = []
        self.pin_queries = []

    async def fetchrow(self, query, *params):
        q = " ".join(query.split())
        if "join af_fixture_links l on l.matchup_id = m.id where m.id = $1" in q:
            return self.link
        if q.startswith("select fixture_id from af_fixture_links where matchup_id"):
            return self.link and {"fixture_id": self.link["fixture_id"]}
        if "from market_snapshots" in q:
            self.pin_queries.append((q, params))
            return self.pin_then if "captured_at <= $2" in q else self.pin_latest
        raise AssertionError(q)

    async def fetch(self, query, *params):
        q = " ".join(query.split())
        if "order by bookmaker_id, captured_at desc" in q and "home_odd, draw_odd, away_odd, af_update" in q:
            return self.last
        if "order by bookmaker_id, captured_at desc" in q:
            return self.latest
        if "order by bookmaker_id, captured_at asc" in q:
            return self.first
        if "group by bookmaker_id" in q:
            return self.counts
        if "max(captured_at) from af_odds_snapshots" in q:
            return self.candidates
        raise AssertionError(q)

    async def fetchval(self, query, *params):
        return self.odds_today

    async def execute(self, query, *params):
        self.inserted.append(params)


def served(calls, items=None):
    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"errors": [], "results": 1, "paging": {"current": 1, "total": 1},
                                         "response": SAMPLE["response"] if items is None else items})
    return handler


@pytest.fixture
def setup(monkeypatch):
    def build(db=None, daily=90, items=None):
        calls = []
        budget = RequestBudget(daily, 1000, 100, store=FakeStore())
        client = ApiFootballClient(budget, "k", "https://x.test", transport=httpx.MockTransport(served(calls, items)))
        monkeypatch.setattr(af_client, "client", client)
        fake = db or FakeDB()
        monkeypatch.setattr(af_service, "db", fake)
        return client, fake, calls
    return build


@pytest.mark.asyncio
async def test_fetch_odds_stores_each_complete_bookmaker_once(setup):
    client, db, calls = setup()
    out = await af_service.fetch_odds(7)
    assert calls == [{"fixture": "326090", "bet": "1"}]
    assert out["requests_used"] == 1 and out["bookmakers"] == 2 and out["stored"] == 2 and out["unchanged"] == 0
    assert len(db.inserted) == 2 and db.inserted[0][0] == 7 and db.inserted[0][1] == 326090
    # the same prices again are not stored twice
    db.last = [{"bookmaker_id": 6, "home_odd": 2.5, "draw_odd": 2.95, "away_odd": 2.95, "af_update": None},
               {"bookmaker_id": 901, "home_odd": 2.6, "draw_odd": 3.1, "away_odd": 2.8, "af_update": None}]
    db.inserted.clear()
    again = await af_service.fetch_odds(7)
    assert again["stored"] == 0 and again["unchanged"] == 2 and db.inserted == []
    db.last = [{"bookmaker_id": 6, "home_odd": 2.4, "draw_odd": 2.95, "away_odd": 3.05, "af_update": None}]   # Bwin moved
    again = await af_service.fetch_odds(7)
    assert again["stored"] == 2 and again["unchanged"] == 0       # Bwin changed, and the other bookmaker was never stored


@pytest.mark.asyncio
async def test_fetch_odds_needs_a_link_and_a_future_kickoff_and_spends_nothing_otherwise(setup):
    client, db, calls = setup()
    db.link = None
    with pytest.raises(LookupError, match="link the match"):
        await af_service.fetch_odds(7)
    db.link = {"fixture_id": 1, "start_time": NOW - timedelta(minutes=5)}
    with pytest.raises(af_service.KickedOff):
        await af_service.fetch_odds(7)
    assert calls == []


@pytest.mark.asyncio
async def test_a_fixture_without_odds_stores_nothing_and_says_so(setup):
    client, db, calls = setup(items=[])
    out = await af_service.fetch_odds(7)
    assert out["bookmakers"] == 0 and out["stored"] == 0 and out["requests_used"] == 1 and db.inserted == []


def snap_row(book_id, name, odds, fair, margin, captured, update):
    return {"bookmaker_id": book_id, "bookmaker": name, "captured_at": captured, "af_update": update,
            "home_odd": odds[0], "draw_odd": odds[1], "away_odd": odds[2], "fair_home": fair[0], "fair_draw": fair[1], "fair_away": fair[2],
            "margin_pct": margin}


def pin(fair, prices, captured):
    return {"captured_at": captured, "home_price": prices[0], "draw_price": prices[1], "away_price": prices[2],
            "fair_home_prob": fair[0], "fair_draw_prob": fair[1], "fair_away_prob": fair[2]}


@pytest.mark.asyncio
async def test_panel_compares_with_pinnacle_at_the_time_of_the_api_update(setup):
    client, db, calls = setup()
    update = NOW - timedelta(hours=2)
    db.latest = [snap_row(6, "Bwin", [2.5, 2.95, 2.95], [0.39, 0.305, 0.305], 5.0, NOW - timedelta(hours=1), update),
                 snap_row(2, "Other", [2.7, 3.0, 2.7], [0.36, 0.31, 0.33], 4.0, NOW - timedelta(hours=1), update)]
    db.first = [{"bookmaker_id": 6, "fair_home": 0.40, "fair_draw": 0.30, "fair_away": 0.30}, {"bookmaker_id": 2, "fair_home": 0.36, "fair_draw": 0.31, "fair_away": 0.33}]
    db.counts = [{"bookmaker_id": 6, "n": 3}, {"bookmaker_id": 2, "n": 1}]
    db.pin_latest = pin([0.45, 0.28, 0.27], [2.15, 3.6, 3.7], NOW - timedelta(minutes=2))
    db.pin_then = pin([0.38, 0.31, 0.31], [2.55, 3.1, 3.1], update - timedelta(minutes=20))
    out = await af_service.odds_panel(7)
    assert out["linked"] and out["pinnacle_is_same_time"] is True
    assert out["pinnacle"]["fair"] == [0.38, 0.31, 0.31] and out["pinnacle_latest"]["fair"] == [0.45, 0.28, 0.27]
    q, params = [x for x in db.pin_queries if "captured_at <= $2" in x[0]][0]
    assert params[1] == update                                       # as-of the API's own update time
    rows = {r["bookmaker"]: r for r in out["bookmakers"]}
    assert [r["bookmaker"] for r in out["bookmakers"]] == ["Other", "Bwin"]                      # lowest margin first
    assert rows["Bwin"]["delta_pp"][0] == pytest.approx((0.39 - 0.38) * 100)
    assert rows["Bwin"]["move_pp"] == [pytest.approx(-1.0), pytest.approx(0.5), pytest.approx(0.5)] and rows["Other"]["move_pp"] is None
    assert rows["Other"]["off_market"] is False and out["age_hours"] == pytest.approx(2.0, abs=0.05)
    assert out["summary"]["best_odds"] == [2.7, 3.0, 2.95]


@pytest.mark.asyncio
async def test_panel_for_an_unlinked_or_empty_match(setup):
    client, db, calls = setup()
    db.link = None
    assert await af_service.odds_panel(7) == {"linked": False}
    db.link = {"fixture_id": 5, "start_time": NOW}
    out = await af_service.odds_panel(7)
    assert out["linked"] is True and out["bookmakers"] == []


@pytest.mark.asyncio
async def test_round_refresh_stays_within_the_odds_budget_and_leaves_a_reserve(setup):
    client, db, calls = setup(daily=30)
    db.candidates = [{"matchup_id": i, "kickoff": NOW + timedelta(hours=2 + i), "last_snap": None, "status_checked_at": None} for i in range(1, 9)]
    db.odds_today = 43                                              # of a 45-request odds budget
    rep = await af_service.fetch_odds_round(None, max_requests=6, daily_budget=45)
    assert rep["requests_used"] == 2 and len(calls) == 2            # 45 - 43
    calls.clear()
    db.odds_today = 0
    rep = await af_service.fetch_odds_round(None, max_requests=6, daily_budget=45)
    assert len(calls) == 6
    calls.clear()
    client.budget.used_today = 20                                   # cap 30: 10 left, 15 are kept for links and scores
    assert (await af_service.fetch_odds_round(None, max_requests=6, daily_budget=45))["requests_used"] == 0 and calls == []


@pytest.mark.asyncio
async def test_manual_round_refresh_ignores_the_odds_budget_but_not_the_daily_cap(setup):
    client, db, calls = setup(daily=3)
    db.candidates = [{"matchup_id": i, "kickoff": NOW + timedelta(hours=2), "last_snap": None, "status_checked_at": None} for i in range(1, 6)]
    rep = await af_service.fetch_odds_round("R1", max_requests=20)
    assert len(calls) == 3 and rep["requests_used"] == 3


@pytest.mark.asyncio
async def test_kicked_off_maps_to_http_400(setup, monkeypatch):
    from fastapi import HTTPException

    async def boom(_):
        raise af_service.KickedOff("the match has kicked off")

    monkeypatch.setattr(af_service, "fetch_odds", boom)
    with pytest.raises(HTTPException) as e:
        await af_api.odds_fetch(af_api.OddsBody(matchup_id=1))
    assert e.value.status_code == 400
