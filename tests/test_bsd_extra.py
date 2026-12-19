import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import bsd_client, bsd_extra
from app.bsd_budget import RequestBudget
from app.bsd_client import BsdClient
from tests.test_bsd_budget import FakeStore
from tests.test_bsd_views import POLY, PRED

NOW = datetime.now(timezone.utc)
KO = NOW + timedelta(hours=5)


class Served:
    def __init__(self, event=None, poly=POLY, fail=None):
        self.event, self.poly, self.fail, self.calls = event, poly, fail or {}, []

    def handler(self, request):
        path = request.url.path.strip("/").replace("api/v2/", "")
        self.calls.append(path)
        for needle, (status, body) in self.fail.items():
            if needle in path:
                return httpx.Response(status, json=body)
        if path.endswith("/prediction"):
            return httpx.Response(200, json=PRED)
        if path.endswith("/polymarket"):
            return httpx.Response(200, json=self.poly) if self.poly else httpx.Response(404, json={"error": True, "status": 404, "detail": "No Polymarket markets available for this event."})
        if path.endswith("/h2h"):
            return httpx.Response(200, json={"total_matches": 3, "home_wins": 1, "draws": 1, "away_wins": 1, "avg_total_goals": 2.5, "recent_matches": []})
        if path.endswith("/form"):
            return httpx.Response(200, json={"overall": {"matches": 5, "won": 3, "drawn": 1, "lost": 1, "goals_for": 8, "goals_against": 4, "form": "WWDLW", "points_per_match": 2.0}})
        if path.startswith("events/") and self.event is not None:
            return httpx.Response(200, json=self.event)
        return httpx.Response(404, json={"error": True, "status": 404, "detail": "Not found."})


class FakeDB:
    def __init__(self):
        self.link = {"event_id": 5, "home_team_id": 11, "away_team_id": 12, "bsd_kickoff": KO, "start_time": KO}
        self.last = None
        self.executed = []
        self.inserted_alerts = set()

    async def fetchrow(self, query, *p):
        q = " ".join(query.split())
        if "from bsd_forecasts" in q:
            return self.last.get(p[1]) if self.last else None
        return self.link

    async def fetchval(self, query, *p):
        q = " ".join(query.split())
        if q.startswith("insert into bsd_alerts"):
            key = p[1:4]
            if key in self.inserted_alerts:
                return None
            self.inserted_alerts.add(key)
            return len(self.inserted_alerts)
        raise AssertionError(q)

    async def execute(self, query, *p):
        self.executed.append((" ".join(query.split()), p))


def writes(db, start):
    return [p for q, p in db.executed if q.startswith(start)]


@pytest.fixture
def setup(monkeypatch):
    def build(served):
        budget = RequestBudget(5000, 100000, 7500, store=FakeStore())
        client = BsdClient(budget, "tok", "https://bsd.test/api/v2", transport=httpx.MockTransport(served.handler))
        monkeypatch.setattr(bsd_client, "client", client)
        fake = FakeDB()
        monkeypatch.setattr(bsd_extra, "db", fake)
        return client, fake
    return build


def event(kickoff=KO, status="notstarted"):
    return {"id": 5, "home_team": "A", "away_team": "B", "event_date": kickoff.isoformat(), "status": status, "home_score": None, "away_score": None}


@pytest.mark.asyncio
async def test_forecasts_store_model_and_polymarket_once(setup):
    served = Served()
    client, db = setup(served)
    out = await bsd_extra.fetch_forecasts(1)
    assert out["requests_used"] == 2 and out["stored"] == ["model", "polymarket"] and served.calls == ["events/5/prediction", "events/5/polymarket"]
    rows = {p[2]: p for p in writes(db, "insert into bsd_forecasts")}
    assert rows["model"][3:6] == pytest.approx((0.5, 0.247, 0.253)) and json.loads(rows["model"][-1])["likely_score"] == "1-1"
    assert sum(rows["polymarket"][3:6]) == pytest.approx(1.0) and json.loads(rows["polymarket"][-1])["raw_sum"] == pytest.approx(1.005)
    assert writes(db, "update bsd_event_links set forecast_checked_at")


@pytest.mark.asyncio
async def test_unchanged_forecast_is_not_stored_again(setup):
    client, db = setup(Served())
    db.last = {"model": {"p_home": 0.5, "p_draw": 0.247, "p_away": 0.253, "xg_home": 1.86, "xg_away": 1.08, "over25": 0.6, "btts": 0.615}}
    out = await bsd_extra.fetch_forecasts(1)
    assert out["stored"] == ["polymarket"]


@pytest.mark.asyncio
async def test_no_polymarket_market_is_normal(setup):
    client, db = setup(Served(poly=None))
    out = await bsd_extra.fetch_forecasts(1)
    assert out["model"] is True and out["polymarket"] is False and out["stored"] == ["model"]


@pytest.mark.asyncio
async def test_a_server_error_is_not_mistaken_for_no_market(setup):
    client, db = setup(Served(fail={"polymarket": (500, {"detail": "boom"})}))
    with pytest.raises(Exception, match="500"):
        await bsd_extra.fetch_forecasts(1)


@pytest.mark.asyncio
async def test_schedule_alert_once_for_a_moved_kickoff(setup):
    moved = KO + timedelta(hours=2)
    client, db = setup(Served(event=event(moved)))
    out = await bsd_extra.check_schedule(1)
    assert [a["kind"] for a in out["new_alerts"]] == ["kickoff"] and out["requests_used"] == 1
    assert writes(db, "update bsd_event_links set bsd_kickoff")[0][1] == moved
    again = await bsd_extra.check_schedule(1)                       # same state read again: reported, not re-added
    assert again["alerts"] and again["new_alerts"] == []


@pytest.mark.asyncio
async def test_schedule_unchanged_has_no_alerts_and_postponed_is_flagged(setup):
    client, db = setup(Served(event=event()))
    assert (await bsd_extra.check_schedule(1))["alerts"] == []
    client, db = setup(Served(event=event(status="postponed")))
    out = await bsd_extra.check_schedule(1)
    assert [a["kind"] for a in out["new_alerts"]] == ["status"] and "postponed" in out["new_alerts"][0]["text"]


@pytest.mark.asyncio
async def test_schedule_event_gone(setup):
    client, db = setup(Served(event=None))
    out = await bsd_extra.check_schedule(1)
    assert [a["kind"] for a in out["alerts"]] == ["missing"]


@pytest.mark.asyncio
async def test_context_reads_h2h_and_both_forms(setup):
    served = Served()
    client, db = setup(served)
    out = await bsd_extra.fetch_context(1)
    assert out == {"requests_used": 3, "h2h": True, "form_home": True, "form_away": True}
    assert served.calls == ["events/5/h2h", "teams/11/form", "teams/12/form"]
    stored = writes(db, "insert into bsd_context")[0]
    assert json.loads(stored[1])["meetings"] == 3 and json.loads(stored[2])["form"] == "WWDLW"


@pytest.mark.asyncio
async def test_unlinked_matches_raise(setup):
    client, db = setup(Served())
    db.link = None
    for fn in (bsd_extra.fetch_forecasts, bsd_extra.check_schedule, bsd_extra.fetch_context):
        with pytest.raises(LookupError):
            await fn(1)


def test_schedule_and_context_planning():
    now = NOW
    ms = [{"matchup_id": 1, "kickoff": now + timedelta(hours=2), "last_fetch": None},
          {"matchup_id": 2, "kickoff": now + timedelta(hours=2), "last_fetch": now - timedelta(minutes=30)},
          {"matchup_id": 3, "kickoff": now + timedelta(hours=2), "last_fetch": now - timedelta(minutes=70)},
          {"matchup_id": 4, "kickoff": now + timedelta(hours=30), "last_fetch": now - timedelta(hours=2)},
          {"matchup_id": 5, "kickoff": now + timedelta(hours=30), "last_fetch": now - timedelta(hours=4)}]
    assert [m["matchup_id"] for m in bsd_extra._schedule_due(10)(ms, now)] == [1, 3, 5]    # hourly inside 6 h, every 3 h beyond
    ctx = [{"matchup_id": 1, "kickoff": now + timedelta(hours=9), "last_fetch": None}, {"matchup_id": 2, "kickoff": now + timedelta(hours=3), "last_fetch": now - timedelta(hours=25)},
           {"matchup_id": 3, "kickoff": now + timedelta(hours=2), "last_fetch": now - timedelta(hours=5)}]
    assert [m["matchup_id"] for m in bsd_extra._context_due(2)(ctx, now)] == [2, 1]
