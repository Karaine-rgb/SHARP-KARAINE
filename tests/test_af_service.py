from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import af_client, af_fixtures, af_service
from app.af_budget import BudgetExceeded, RequestBudget
from app.af_client import ApiFootballClient
from tests.test_af_budget import FakeStore

NOW = datetime.now(timezone.utc)
KO = (NOW - timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
DATE = KO.date().isoformat()


def raw(fid, home, away, status="NS", ft=(None, None), goals=(None, None), kickoff=KO, country="Germany"):
    return {
        "fixture": {"id": fid, "date": kickoff.isoformat(), "status": {"short": status}},
        "league": {"name": "Bundesliga", "country": country},
        "teams": {"home": {"name": home}, "away": {"name": away}},
        "goals": {"home": goals[0], "away": goals[1]},
        "score": {"fulltime": {"home": ft[0], "away": ft[1]}},
    }


class FakeDB:
    def __init__(self, matchups=None, links=None, results_rows=None):
        self.matchups = matchups or []
        self.links = links or []            # [{"fixture_id": ...}]
        self.results_rows = results_rows or []
        self.executed = []

    async def fetch(self, query, *params):
        if "l.matchup_id is null" in query:
            return self.matchups
        if "select fixture_id from af_fixture_links" in query:
            return self.links
        if "join af_fixture_links" in query:
            return self.results_rows
        raise AssertionError(query)

    async def fetchrow(self, query, *params):
        for m in self.matchups:
            if m["id"] == params[0]:
                return m
        return None

    async def execute(self, query, *params):
        self.executed.append((" ".join(query.split()), params))


class Served:
    def __init__(self, by_date=None, by_id=None, allow_ids=True):
        self.by_date = by_date or {}
        self.by_id = by_id or {}
        self.allow_ids = allow_ids
        self.calls = []

    def handler(self, request):
        p = dict(request.url.params)
        self.calls.append(p)
        if "ids" in p and not self.allow_ids:      # the live free plan answers 200 with an errors object
            return httpx.Response(200, json={"errors": {"plan": "Free plans do not have access to the Ids parameter."}, "results": 0, "response": []})
        if "date" in p:
            rows = self.by_date.get(p["date"], [])
        elif "ids" in p:
            rows = [self.by_id[int(i)] for i in p["ids"].split("-") if int(i) in self.by_id]
        else:
            rows = [self.by_id[int(p["id"])]] if int(p.get("id", 0)) in self.by_id else []
        return httpx.Response(200, json={"errors": [], "results": len(rows), "paging": {"current": 1, "total": 1}, "response": rows})


@pytest.fixture
def setup(monkeypatch):
    af_fixtures.day_cache.clear()

    def build(served, daily=50, db=None, ids=False):
        budget = RequestBudget(daily, 1000, 100, store=FakeStore())
        client = ApiFootballClient(budget, "k", "https://x.test", transport=httpx.MockTransport(served.handler))
        client.ids_supported = ids
        monkeypatch.setattr(af_client, "client", client)
        fake = db or FakeDB()
        monkeypatch.setattr(af_service, "db", fake)
        return client, fake

    yield build
    af_fixtures.day_cache.clear()


def match(mid, home, away, kickoff=KO):
    return {"id": mid, "home_team": home, "away_team": away, "league_name": "Germany - Bundesliga", "start_time": kickoff}


@pytest.mark.asyncio
async def test_auto_link_uses_one_request_per_day_and_leaves_doubtful_ones_for_a_person(setup):
    served = Served(by_date={DATE: [raw(11, "Union Berlin", "1. FC Köln"), raw(12, "Real Betis", "Real Sociedad"), raw(13, "Bayern Munich", "Mainz")]})
    client, db = setup(served)
    db.matchups = [match(1, "Union Berlin", "FC Koln"), match(2, "Sevilla FC", "Real Madrid"), match(3, "Bayern Munich", "FSV Mainz 05")]
    plan = await af_service.link_plan("R")
    assert plan["requests_needed"] == 1 and plan["dates"] == [DATE] and plan["affordable"]
    report = await af_service.auto_link("R")
    assert report["requests_used"] == 1 and len(served.calls) == 1
    assert {x["matchup_id"] for x in report["linked"]} == {1, 3}
    assert [x["matchup_id"] for x in report["needs_manual"]] == [2]
    inserted = [p for q, p in db.executed if q.startswith("insert into af_fixture_links")]
    assert {p[0]: p[1] for p in inserted} == {1: 11, 3: 13}
    again = await af_service.auto_link("R")                 # the day list is cached now
    assert again["requests_used"] == 0 and len(served.calls) == 1


@pytest.mark.asyncio
async def test_auto_link_refuses_to_start_when_it_cannot_afford_the_requests(setup):
    served = Served(by_date={DATE: []})
    client, db = setup(served, daily=0)
    db.matchups = [match(1, "A", "B")]
    with pytest.raises(BudgetExceeded):
        await af_service.auto_link("R")
    assert served.calls == []


@pytest.mark.asyncio
async def test_a_fixture_already_linked_to_another_match_is_not_linked_twice(setup):
    served = Served(by_date={DATE: [raw(11, "Union Berlin", "FC Koln")]})
    client, db = setup(served)
    db.matchups = [match(1, "Union Berlin", "FC Koln")]
    db.links = [{"fixture_id": 11}]
    report = await af_service.auto_link("R")
    assert report["linked"] == [] and report["needs_manual"][0]["matchup_id"] == 1


@pytest.mark.asyncio
async def test_candidates_and_manual_link(setup):
    served = Served(by_date={DATE: [raw(11, "Union Berlin", "FC Koln")]}, by_id={99: raw(99, "Other", "Match")})
    client, db = setup(served)
    db.matchups = [match(1, "Union Berlin", "FC Koln")]
    out = await af_service.candidates_for(1)
    assert out["requests_used"] == 1 and out["candidates"][0]["fixture_id"] == 11
    linked = await af_service.manual_link(1, 11)            # in the cached day list: no request
    assert linked["requests_used"] == 0
    linked = await af_service.manual_link(1, 99)            # not cached: one lookup by id
    assert linked["requests_used"] == 1 and linked["home"] == "Other"
    with pytest.raises(LookupError):
        await af_service.manual_link(1, 12345)


def due(mid, fixture_id, home=None, away=None, source=None, status=None, checked=None):
    return {"id": mid, "home_team": f"H{mid}", "away_team": f"A{mid}", "home_score": home, "away_score": away,
            "score_source": source, "fixture_id": fixture_id, "status_short": status, "status_checked_at": checked}


@pytest.mark.asyncio
async def test_fetch_results_sets_scores_but_never_overwrites_a_typed_one(setup):
    served = Served(by_id={
        1: raw(1, "H1", "A1", "FT", ft=(2, 1), goals=(2, 1)),
        2: raw(2, "H2", "A2", "FT", ft=(0, 0), goals=(0, 0)),
        3: raw(3, "H3", "A3", "NS"),
        4: raw(4, "H4", "A4", "AET", ft=(1, 1), goals=(2, 1)),
        5: raw(5, "H5", "A5", "PST"),
        6: raw(6, "H6", "A6", "FT", ft=(1, 0), goals=(1, 0)),
    })
    client, db = setup(served, ids=True)
    db.results_rows = [due(1, 1), due(2, 2, 3, 3, source="manual"), due(3, 3), due(4, 4), due(5, 5), due(6, 6, 1, 0, source="api", status="2H")]
    report = await af_service.fetch_results("R", include_typed=True)
    assert report["requests_used"] == 1 and len(served.calls) == 1 and served.calls[0]["ids"] == "1-2-3-4-5-6"
    assert {u["matchup_id"]: u["score"] for u in report["updated"]} == {1: "2-1", 4: "1-1"}     # AET stores the 90-minute score
    assert [c["matchup_id"] for c in report["conflicts"]] == [2] and report["conflicts"][0]["typed"] == "3-3"
    assert [n["matchup_id"] for n in report["not_finished"]] == [3]
    assert [v["matchup_id"] for v in report["void"]] == [5]
    assert report["same"] == 1                               # match 6: the API score already stored
    writes = [p for q, p in db.executed if q.startswith("update matchups set home_score")]
    assert sorted(p[2] for p in writes) == [1, 4] and all("score_source = 'api'" in q for q, _ in db.executed if q.startswith("update matchups set home_score"))


@pytest.mark.asyncio
async def test_fetch_results_skips_matches_with_typed_scores_by_default_and_costs_nothing_when_nothing_is_due(setup):
    served = Served()
    client, db = setup(served)
    db.results_rows = [due(1, 1, 2, 1, source="manual"), due(2, 2, 1, 0), due(3, 3, 1, 1, source="api", status="FT")]
    report = await af_service.fetch_results("R")
    assert report["checked"] == 0 and report["requests_used"] == 0 and served.calls == []


@pytest.mark.asyncio
async def test_fetch_results_sends_at_most_20_ids_per_request(setup):
    served = Served(by_id={i: raw(i, f"H{i}", f"A{i}", "FT", ft=(1, 0), goals=(1, 0)) for i in range(1, 26)})
    client, db = setup(served, ids=True)
    db.results_rows = [due(i, i) for i in range(1, 26)]
    report = await af_service.fetch_results("R")
    assert [len(c["ids"].split("-")) for c in served.calls] == [20, 5] and report["requests_used"] == 2 and len(report["updated"]) == 25


@pytest.mark.asyncio
async def test_running_out_of_budget_mid_way_reports_and_keeps_what_was_fetched(setup):
    served = Served(by_id={i: raw(i, f"H{i}", f"A{i}", "FT", ft=(1, 0), goals=(1, 0)) for i in range(1, 26)})
    client, db = setup(served, daily=1, ids=True)
    db.results_rows = [due(i, i) for i in range(1, 26)]
    report = await af_service.fetch_results("R")
    assert len(served.calls) == 1 and len(report["updated"]) == 20
    assert report["errors"] and "budget" in report["errors"][0]
    assert report["missing"] == [] and report["left_for_later"] == 5


# ---------------------------------------------------------------- free plan behaviour (seen on the live API)
def done(i):
    return raw(i, f"H{i}", f"A{i}", "FT", ft=(1, 0), goals=(1, 0))


@pytest.mark.asyncio
async def test_free_plan_fetches_one_fixture_per_request(setup):
    served = Served(by_id={i: done(i) for i in range(1, 6)}, allow_ids=False)
    client, db = setup(served)                                # ids_supported False, like the free plan
    db.results_rows = [due(i, i) for i in range(1, 6)]
    plan = await af_service.results_plan("R")
    assert plan["due"] == 5 and plan["requests_needed"] == 5 and plan["one_per_match"] is True
    report = await af_service.fetch_results("R")
    assert [list(c) for c in served.calls] == [["id", "timezone"]] * 5 and report["requests_used"] == 5 and len(report["updated"]) == 5


@pytest.mark.asyncio
async def test_if_the_plan_refuses_ids_it_falls_back_to_one_at_a_time(setup):
    served = Served(by_id={i: done(i) for i in range(1, 4)}, allow_ids=False)
    client, db = setup(served, ids=True)                      # configured for ids, but the API refuses them
    db.results_rows = [due(i, i) for i in range(1, 4)]
    report = await af_service.fetch_results("R")
    assert len(report["updated"]) == 3 and client.ids_supported is False
    assert "ids" in served.calls[0] and all("id" in c for c in served.calls[1:])
    assert report["errors"] == []


@pytest.mark.asyncio
async def test_max_requests_stops_early_and_reports_what_is_left(setup):
    served = Served(by_id={i: done(i) for i in range(1, 11)})
    client, db = setup(served)
    db.results_rows = [due(i, i) for i in range(1, 11)]
    report = await af_service.fetch_results("R", max_requests=4)
    assert len(served.calls) == 4 and report["left_for_later"] == 6 and len(report["updated"]) == 4


@pytest.mark.asyncio
async def test_the_background_pass_skips_matches_checked_a_moment_ago(setup):
    served = Served(by_id={1: done(1), 2: done(2)})
    client, db = setup(served)
    recent = datetime.now(timezone.utc) - timedelta(minutes=10)
    old = datetime.now(timezone.utc) - timedelta(minutes=90)
    db.results_rows = [due(1, 1, checked=recent), due(2, 2, checked=old)]
    report = await af_service.fetch_results(None, only_stale=True)
    assert [c["id"] for c in served.calls] == ["2"] and report["checked"] == 1
    served.calls.clear()
    await af_service.fetch_results("R")                         # the button looks at everything due
    assert len(served.calls) == 2


@pytest.mark.asyncio
async def test_linking_is_only_planned_for_days_the_free_plan_can_look_up(setup):
    served = Served(by_date={DATE: [raw(11, "Union Berlin", "FC Koln")]})
    client, db = setup(served)
    far = KO + timedelta(days=9)
    db.matchups = [match(1, "Union Berlin", "FC Koln"), match(2, "Bayern Munich", "Mainz", kickoff=far)]
    plan = await af_service.link_plan("R")
    assert plan["linkable"] == 1 and plan["later"] == 1 and plan["requests_needed"] == 1
    assert plan["later_from"] == (far.date() - timedelta(days=1)).isoformat()
    report = await af_service.auto_link("R")
    assert len(served.calls) == 1 and [x["matchup_id"] for x in report["linked"]] == [1]
    assert report["later"] == [{"matchup_id": 2, "home": "Bayern Munich", "away": "Mainz", "link_from": (far.date() - timedelta(days=1)).isoformat()}]
    assert report["needs_manual"] == []


@pytest.mark.asyncio
async def test_find_fixture_for_a_far_away_match_explains_instead_of_spending_a_request(setup):
    served = Served()
    client, db = setup(served)
    db.matchups = [match(1, "A", "B", kickoff=KO + timedelta(days=9))]
    with pytest.raises(af_service.OutsideWindow, match="yesterday to tomorrow"):
        await af_service.candidates_for(1)
    assert served.calls == []
