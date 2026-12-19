import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import bsd_client, bsd_events, bsd_service
from app.bsd_budget import BudgetExceeded, RequestBudget
from app.bsd_client import BsdClient
from tests.test_bsd_budget import FakeStore

NOW = datetime.now(timezone.utc)
KO = (NOW - timedelta(days=1)).replace(hour=15, minute=0, second=0, microsecond=0)
DATE = KO.date().isoformat()


def ev(eid, home, away, status="notstarted", hs=None, as_=None, kickoff=KO, **extra):
    d = {"id": eid, "league_id": 1, "home_team_id": eid * 10 + 1, "away_team_id": eid * 10 + 2, "home_team": home, "away_team": away,
         "event_date": kickoff.isoformat(), "status": status, "home_score": hs, "away_score": as_, "extra_time_score": None, "penalty_shootout": None}
    d.update(extra)
    return d


class Served:
    """A stand-in for BSD keyed by path."""

    def __init__(self, days=None, events=None, odds=None, lineups=None, squads=None, fail=None):
        self.days, self.events, self.odds, self.lineups, self.squads = days or {}, events or {}, odds or {}, lineups or {}, squads or {}
        self.fail = fail or {}
        self.calls = []

    def handler(self, request):
        path = request.url.path.strip("/")
        self.calls.append(path.replace("api/v2/", "") + (("?" + str(request.url.query, "utf-8")) if request.url.query else ""))
        for needle, (status, body) in self.fail.items():
            if needle in path:
                return httpx.Response(status, json=body)
        p = dict(request.url.params)
        if path.endswith("/events") and "date_from" in p:
            rows = self.days.get(p["date_from"][:10], [])
            return httpx.Response(200, json={"count": len(rows), "next": None, "results": rows})
        parts = path.split("/")
        if "events" in parts:
            eid = int(parts[parts.index("events") + 1])
            tail = parts[-1]
            if tail == "odds":
                return httpx.Response(200, json=self.odds[eid])
            if tail == "lineups":
                return httpx.Response(200, json=self.lineups.get(eid, {"event_id": eid, "lineup_status": "unavailable", "lineups": None, "unavailable_players": None, "updated_at": None}))
            if eid in self.events:
                return httpx.Response(200, json=self.events[eid])
            return httpx.Response(404, json={"error": True, "status": 404, "detail": "Not found."})
        if "teams" in parts:
            tid = int(parts[parts.index("teams") + 1])
            return httpx.Response(200, json=self.squads.get(tid, {"team_id": tid, "count": 0, "players": []}))
        return httpx.Response(404, json={"detail": "?"})


class FakeDB:
    def __init__(self):
        self.matchups, self.links, self.due_rows, self.upcoming = [], [], [], []
        self.absences_rows, self.lineup_row = [], None
        self.last_odds, self.first_odds, self.latest_odds, self.odds_count = None, None, None, 0
        self.pin_latest = self.pin_then = None
        self.link_row = None
        self.executed = []

    async def fetch(self, query, *params):
        q = " ".join(query.split())
        if "left join bsd_event_links l" in q and "l.matchup_id is null" in q:
            return self.matchups
        if q.startswith("select event_id from bsd_event_links"):
            return self.links
        if "join bsd_event_links l on l.matchup_id = m.id" in q and "l.status_checked_at" in q:
            return self.due_rows
        if "from bsd_absences" in q:
            return self.absences_rows
        if "l.news_checked_at, l.odds_checked_at" in q:
            return self.upcoming
        raise AssertionError(q)

    async def fetchrow(self, query, *params):
        q = " ".join(query.split())
        if q.startswith("select id, home_team, away_team, league_name, start_time from matchups"):
            return next((m for m in self.matchups if m["id"] == params[0]), None)
        if q.startswith("select 1 from matchups"):
            return {"x": 1} if any(m["id"] == params[0] for m in self.matchups) else None
        if "from bsd_event_links l where l.matchup_id" in q or "join bsd_event_links l on l.matchup_id = m.id where m.id" in q or q.startswith("select event_id from bsd_event_links where matchup_id") \
                or q.startswith("select event_id, bsd_home"):
            return self.link_row
        if "from bsd_lineups" in q:
            return self.lineup_row
        if "from bsd_odds_snapshots" in q and "order by captured_at desc limit 1" in q:
            return self.last_odds if "home_odd, draw_odd, away_odd, over25_odd, under25_odd from" in q else self.latest_odds
        if "from bsd_odds_snapshots" in q and "order by captured_at asc limit 1" in q:
            return self.first_odds
        if "from market_snapshots" in q:
            return self.pin_then if "captured_at <= $2" in q else self.pin_latest
        raise AssertionError(q)

    async def fetchval(self, query, *params):
        return self.odds_count

    async def execute(self, query, *params):
        self.executed.append((" ".join(query.split()), params))


@pytest.fixture
def setup(monkeypatch):
    bsd_events.day_cache.clear()

    def build(served, daily=5000, db=None):
        budget = RequestBudget(daily, 100000, 7500, store=FakeStore())
        client = BsdClient(budget, "tok", "https://bsd.test/api/v2", transport=httpx.MockTransport(served.handler))
        monkeypatch.setattr(bsd_client, "client", client)
        fake = db or FakeDB()
        monkeypatch.setattr(bsd_service, "db", fake)
        return client, fake

    yield build
    bsd_events.day_cache.clear()


def match(mid, home, away, kickoff=KO):
    return {"id": mid, "home_team": home, "away_team": away, "league_name": "Germany - Bundesliga", "start_time": kickoff}


def writes(db, prefix):
    return [p for q, p in db.executed if q.startswith(prefix)]


# ----------------------------------------------------------------------------------------------- linking
@pytest.mark.asyncio
async def test_auto_link_reads_each_match_day_once_and_leaves_doubtful_matches_for_a_person(setup):
    served = Served(days={DATE: [ev(11, "1. FC Union Berlin", "1. FC Köln"), ev(12, "Real Betis", "Real Sociedad"), ev(13, "Bayern Munich", "1. FSV Mainz 05")]})
    client, db = setup(served)
    db.matchups = [match(1, "Union Berlin", "FC Koln"), match(2, "Sevilla FC", "Real Madrid"), match(3, "Bayern Munich", "Mainz 05")]
    plan = await bsd_service.link_plan("R")
    assert plan["unlinked"] == 3 and plan["dates"] == [DATE] and plan["affordable"]
    report = await bsd_service.auto_link("R")
    assert report["requests_used"] == 1 and len(served.calls) == 1
    assert {x["matchup_id"] for x in report["linked"]} == {1, 3} and [x["matchup_id"] for x in report["needs_manual"]] == [2]
    assert {p[0]: p[1] for p in writes(db, "insert into bsd_event_links")} == {1: 11, 3: 13}
    again = await bsd_service.auto_link("R")                       # the day is cached now
    assert again["requests_used"] == 0 and len(served.calls) == 1


@pytest.mark.asyncio
async def test_auto_link_refuses_when_it_cannot_afford_it_and_never_links_a_taken_event(setup):
    served = Served(days={DATE: [ev(11, "Union Berlin", "FC Koln")]})
    client, db = setup(served, daily=0)
    db.matchups = [match(1, "Union Berlin", "FC Koln")]
    with pytest.raises(BudgetExceeded):
        await bsd_service.auto_link("R")
    assert served.calls == []
    client2, db2 = setup(served)
    db2.matchups = [match(1, "Union Berlin", "FC Koln")]
    db2.links = [{"event_id": 11}]
    report = await bsd_service.auto_link("R")
    assert report["linked"] == [] and report["needs_manual"][0]["matchup_id"] == 1


@pytest.mark.asyncio
async def test_candidates_and_manual_link(setup):
    served = Served(days={DATE: [ev(11, "Union Berlin", "FC Koln")]}, events={99: ev(99, "Other", "Match")})
    client, db = setup(served)
    db.matchups = [match(1, "Union Berlin", "FC Koln")]
    out = await bsd_service.candidates_for(1)
    assert out["requests_used"] == 1 and out["candidates"][0]["event_id"] == 11
    assert (await bsd_service.manual_link(1, 11))["requests_used"] == 0           # in the cached day list
    assert (await bsd_service.manual_link(1, 99))["requests_used"] == 1           # looked up by id
    with pytest.raises(LookupError):
        await bsd_service.manual_link(1, 12345)


# ----------------------------------------------------------------------------------------------- scores
def due(mid, event_id, home=None, away=None, source=None, status=None, checked=None):
    return {"id": mid, "home_team": f"H{mid}", "away_team": f"A{mid}", "home_score": home, "away_score": away,
            "score_source": source, "event_id": event_id, "status": status, "status_checked_at": checked}


@pytest.mark.asyncio
async def test_fetch_results_sets_scores_never_overwrites_a_typed_one_and_reports_the_rest(setup):
    served = Served(events={
        1: ev(1, "H1", "A1", "finished", 2, 1), 2: ev(2, "H2", "A2", "finished", 0, 0), 3: ev(3, "H3", "A3", "notstarted"),
        4: ev(4, "H4", "A4", "aet", 3, 2, extra_time_score={"home": 1, "away": 1}), 5: ev(5, "H5", "A5", "postponed"),
        6: ev(6, "H6", "A6", "finished", 1, 0)})
    client, db = setup(served)
    db.due_rows = [due(1, 1), due(2, 2, 3, 3, source="manual"), due(3, 3), due(4, 4), due(5, 5), due(6, 6, 1, 0, source="api", status="inprogress")]
    report = await bsd_service.fetch_results("R", include_typed=True)
    assert report["requests_used"] == 6 and report["checked"] == 6
    assert {u["matchup_id"]: u["score"] for u in report["updated"]} == {1: "2-1"}
    assert [c["matchup_id"] for c in report["conflicts"]] == [2] and report["conflicts"][0]["typed"] == "3-3"
    assert [n["matchup_id"] for n in report["not_finished"]] == [3] and [v["matchup_id"] for v in report["void"]] == [5]
    assert [x["matchup_id"] for x in report["extra_time"]] == [4]            # never guessed: left for the 90-minute score to be typed
    assert report["same"] == 1
    sets = writes(db, "update matchups set home_score")
    assert [p[2] for p in sets] == [1] and all("score_source = 'api'" in q for q, _ in db.executed if q.startswith("update matchups set home_score"))


@pytest.mark.asyncio
async def test_results_skip_typed_matches_by_default_and_the_background_pass_skips_recent_checks(setup):
    served = Served(events={2: ev(2, "H2", "A2", "finished", 1, 0)})
    client, db = setup(served)
    recent = datetime.now(timezone.utc) - timedelta(minutes=10)
    old = datetime.now(timezone.utc) - timedelta(minutes=90)
    db.due_rows = [due(1, 1, 2, 1, source="manual"), due(2, 2, checked=old), due(3, 3, checked=recent), due(4, 4, 1, 1, source="api", status="finished")]
    plan = await bsd_service.results_plan("R")
    assert plan["due"] == 2
    report = await bsd_service.fetch_results(None, only_stale=True)
    assert report["checked"] == 1 and [c.split("?")[0] for c in served.calls] == ["events/2"]


@pytest.mark.asyncio
async def test_max_requests_and_the_budget_stop_early_and_say_so(setup):
    served = Served(events={i: ev(i, f"H{i}", f"A{i}", "finished", 1, 0) for i in range(1, 11)})
    client, db = setup(served)
    db.due_rows = [due(i, i) for i in range(1, 11)]
    report = await bsd_service.fetch_results("R", max_requests=4)
    assert len(served.calls) == 4 and report["left_for_later"] == 6 and len(report["updated"]) == 4
    client2, db2 = setup(Served(events={i: ev(i, f"H{i}", f"A{i}", "finished", 1, 0) for i in range(1, 11)}), daily=3)
    db2.due_rows = [due(i, i) for i in range(1, 11)]
    report = await bsd_service.fetch_results("R")
    assert len(report["updated"]) == 3 and report["errors"] and "budget" in report["errors"][0] and report["left_for_later"] == 7


# ----------------------------------------------------------------------------------------------- team news
SQUAD_HOME = {"team_id": 1, "players": [{"id": 5, "name": "Hurt Home", "position": "D", "availability": "injured", "injury_type": "Knee Injury", "injury_expected_return": "2027-01-10"},
                                        {"id": 6, "name": "Fit Home", "position": "M", "availability": "available", "injury_type": "", "injury_expected_return": None}]}
SQUAD_AWAY = {"team_id": 2, "players": [{"id": 7, "name": "Banned Away", "position": "F", "availability": "suspended", "injury_type": "5 yellow cards", "injury_expected_return": None}]}


@pytest.mark.asyncio
async def test_refresh_news_reads_both_squads_and_the_lineups_then_stores_them(setup):
    served = Served(squads={11: SQUAD_HOME, 12: SQUAD_AWAY},
                    lineups={5: {"event_id": 5, "lineup_status": "predicted", "updated_at": "2026-12-19T10:00:00Z",
                                 "lineups": {"home": {"formation": "4-3-3", "players": [{"name": "A"}], "substitutes": []}, "away": None},
                                 "unavailable_players": {"home": [{"id": 8, "name": "Long Term", "status": "injured", "reason": "Achilles"}], "away": []}}})
    client, db = setup(served)
    db.link_row = {"event_id": 5, "home_team_id": 11, "away_team_id": 12}
    out = await bsd_service.refresh_news(1)
    assert out["requests_used"] == 3 and out["absent"] == {"home": 2, "away": 1} and out["lineup_status"] == "predicted" and out["errors"] == []
    assert [c.split("?")[0] for c in served.calls] == ["teams/11/squad", "teams/12/squad", "events/5/lineups"]
    assert served.calls[0] == "teams/11/squad"                                    # unfiltered: the played_within_days filter drops long-term injured players
    names = {p[2]: (p[1], p[5]) for p in writes(db, "insert into bsd_absences")}
    assert names == {5: ("home", "injured"), 8: ("home", "injured"), 7: ("away", "suspended")}     # 8 is named only by the lineups list
    gone = writes(db, "update bsd_absences set gone_at")
    assert [(p[1], sorted(p[2])) for p in gone] == [("home", [5, 8]), ("away", [7])]   # everyone not in the current list is marked as back
    stored = writes(db, "insert into bsd_lineups")[0]
    assert stored[1] == "predicted" and json.loads(stored[3])["home"]["formation"] == "4-3-3"
    assert writes(db, "update bsd_event_links set news_checked_at")


@pytest.mark.asyncio
async def test_a_failing_squad_does_not_lose_the_rest(setup):
    served = Served(squads={12: SQUAD_AWAY}, fail={"teams/11/squad": (500, {"detail": "boom"})})
    client, db = setup(served)
    db.link_row = {"event_id": 5, "home_team_id": 11, "away_team_id": 12}
    out = await bsd_service.refresh_news(1)
    assert out["absent"] == {"home": None, "away": 1} and "home squad" in out["errors"][0] and out["lineup_status"] == "unavailable"
    assert [p[1] for p in writes(db, "update bsd_absences set gone_at")] == ["away"]    # the side whose squad could not be read is never marked "back"
    with pytest.raises(LookupError):
        db.link_row = None
        await bsd_service.refresh_news(1)


@pytest.mark.asyncio
async def test_news_panel_flags_absences_that_appeared_after_the_first_check_and_counts_those_who_are_back(setup):
    client, db = setup(Served())
    t0 = datetime.now(timezone.utc) - timedelta(hours=10)
    db.link_row = {"event_id": 5, "bsd_home": "Home FC", "bsd_away": "Away FC", "news_checked_at": t0 + timedelta(hours=9)}
    db.absences_rows = [
        {"side": "home", "player_id": 5, "name": "Old Injury", "position": "D", "availability": "injured", "injury_type": "Knee", "expected_return": None, "first_seen": t0, "last_seen": t0, "gone_at": None},
        {"side": "home", "player_id": 6, "name": "New Injury", "position": "F", "availability": "doubtful", "injury_type": "Calf", "expected_return": None, "first_seen": t0 + timedelta(hours=6), "last_seen": t0, "gone_at": None},
        {"side": "away", "player_id": 7, "name": "Back Again", "position": "M", "availability": "injured", "injury_type": "", "expected_return": None, "first_seen": t0, "last_seen": t0, "gone_at": t0 + timedelta(hours=3)}]
    db.lineup_row = {"fetched_at": t0, "status": "confirmed", "data": json.dumps({"status": "confirmed", "home": None, "away": None})}
    out = await bsd_service.news_panel(1)
    flags = {a["name"]: a["new_since_first_check"] for a in out["absences"]["home"]}
    assert flags == {"Old Injury": False, "New Injury": True}
    assert out["absences"]["away"] == [] and out["returned_since"] == {"home": 0, "away": 1} and out["lineups"]["status"] == "confirmed"
    db.link_row = None
    assert await bsd_service.news_panel(1) == {"linked": False}


# ----------------------------------------------------------------------------------------------- consensus odds
def odds_resp(home=2.10, change="2026-12-19T10:40:00Z", nxt="2026-12-19T12:30:00Z"):
    return {"event_id": 5, "odds": {"home_win": home, "draw": 3.5, "away_win": 3.6, "over_25_goals": 1.95, "under_25_goals": 1.9},
            "last_update_at": "2026-12-19T11:00:00Z", "last_change_at": change, "next_update_at": nxt, "update_interval_seconds": 5400}


@pytest.mark.asyncio
async def test_fetch_odds_stores_a_snapshot_only_when_prices_change(setup):
    served = Served(odds={5: odds_resp()})
    client, db = setup(served)
    db.link_row = {"event_id": 5, "start_time": NOW + timedelta(hours=5)}
    out = await bsd_service.fetch_odds(1)
    assert out == {"requests_used": 1, "priced": True, "stored": True}
    ins = writes(db, "insert into bsd_odds_snapshots")[0]
    assert ins[:2] == (1, 5) and ins[5:8] == (2.10, 3.5, 3.6) and ins[8:10] == (1.95, 1.9)
    db.last_odds = {"home_odd": 2.10, "draw_odd": 3.5, "away_odd": 3.6, "over25_odd": 1.95, "under25_odd": 1.9}
    db.executed.clear()
    again = await bsd_service.fetch_odds(1)
    assert again["stored"] is False and not writes(db, "insert into bsd_odds_snapshots")
    assert writes(db, "update bsd_event_links set odds_checked_at")


@pytest.mark.asyncio
async def test_unpriced_matches_store_nothing_and_a_missing_link_is_refused(setup):
    served = Served(odds={5: {"event_id": 5, "odds": {"home_win": None, "draw": None, "away_win": None}, "last_update_at": None, "last_change_at": None, "next_update_at": None}})
    client, db = setup(served)
    db.link_row = {"event_id": 5, "start_time": NOW + timedelta(hours=5)}
    out = await bsd_service.fetch_odds(1)
    assert out["priced"] is False and not writes(db, "insert into bsd_odds_snapshots")
    db.link_row = None
    with pytest.raises(LookupError):
        await bsd_service.fetch_odds(1)


def snap(odds, fair, margin, changed):
    return {"captured_at": changed, "last_change_at": changed, "last_update_at": changed, "next_update_at": changed + timedelta(hours=1),
            "home_odd": odds[0], "draw_odd": odds[1], "away_odd": odds[2], "over25_odd": 1.95, "under25_odd": 1.9,
            "fair_home": fair[0], "fair_draw": fair[1], "fair_away": fair[2], "margin_pct": margin}


def pin(fair, prices, captured):
    return {"captured_at": captured, "home_price": prices[0], "draw_price": prices[1], "away_price": prices[2],
            "fair_home_prob": fair[0], "fair_draw_prob": fair[1], "fair_away_prob": fair[2]}


@pytest.mark.asyncio
async def test_odds_panel_compares_the_consensus_with_pinnacle_at_the_time_of_the_last_price_change(setup):
    client, db = setup(Served())
    changed = NOW - timedelta(hours=2)
    db.link_row = {"event_id": 5}
    db.latest_odds = snap([2.2, 3.4, 3.5], [0.43, 0.29, 0.28], 4.5, changed)
    db.first_odds = {"fair_home": 0.45, "fair_draw": 0.28, "fair_away": 0.27, "captured_at": changed - timedelta(hours=8)}
    db.odds_count = 3
    db.pin_latest = pin([0.47, 0.27, 0.26], [2.05, 3.6, 3.7], NOW - timedelta(minutes=1))
    db.pin_then = pin([0.39, 0.31, 0.30], [2.4, 3.3, 3.3], changed - timedelta(minutes=5))
    out = await bsd_service.odds_panel(1)
    assert out["priced"] and out["pinnacle_is_same_time"] and out["pinnacle"]["fair"] == [0.39, 0.31, 0.30] and out["pinnacle_latest"]["fair"] == [0.47, 0.27, 0.26]
    assert out["delta_pp"][0] == pytest.approx(4.0) and out["off_market"] is True and out["value_pct"][0] == pytest.approx((2.2 * 0.39 - 1) * 100)
    assert out["move_pp"] == [pytest.approx(-2.0), pytest.approx(1.0), pytest.approx(1.0)] and out["snapshots"] == 3 and out["age_hours"] == pytest.approx(2.0, abs=0.05)
    db.latest_odds = None
    assert (await bsd_service.odds_panel(1))["priced"] is False
    db.link_row = None
    assert await bsd_service.odds_panel(1) == {"linked": False}


# ----------------------------------------------------------------------------------------------- background passes
def upcoming(i, hours, news=None, odds=None, nxt=None):
    return {"matchup_id": i, "kickoff": NOW + timedelta(hours=hours), "news_checked_at": news, "odds_checked_at": odds, "odds_next_at": nxt}


@pytest.mark.asyncio
async def test_news_pass_refreshes_only_due_matches_within_the_budget(setup):
    served = Served(squads={}, odds={})
    client, db = setup(served)
    db.upcoming = [upcoming(1, 2, news=NOW - timedelta(minutes=5)), upcoming(2, 2, news=NOW - timedelta(minutes=45)), upcoming(3, 30)]
    db.link_row = {"event_id": 5, "home_team_id": 11, "away_team_id": 12}
    rep = await bsd_service.refresh_news_round(None)
    assert [r["matchup_id"] for r in rep["refreshed"]] == [3, 2] and rep["requests_used"] == 6        # never-checked first; match 1 is fresh


@pytest.mark.asyncio
async def test_odds_pass_follows_bsds_own_schedule(setup):
    served = Served(odds={5: odds_resp()})
    client, db = setup(served)
    db.upcoming = [upcoming(1, 2, odds=NOW - timedelta(minutes=10), nxt=NOW + timedelta(minutes=20)),       # not due yet
                   upcoming(2, 2, odds=NOW - timedelta(minutes=50), nxt=NOW - timedelta(minutes=5))]         # due
    db.link_row = {"event_id": 5, "start_time": NOW + timedelta(hours=2)}
    rep = await bsd_service.fetch_odds_round(None)
    assert [f["matchup_id"] for f in rep["fetched"]] == [2] and rep["requests_used"] == 1


@pytest.mark.asyncio
async def test_a_pass_stops_quietly_when_the_budget_runs_out(setup):
    served = Served(odds={5: odds_resp()})
    client, db = setup(served, daily=600)                # 500 are kept in reserve: 100 left
    client.budget.remaining()                            # starts the day's counter
    client.budget.used_today = 100
    db.upcoming = [upcoming(i, 2) for i in range(1, 5)]
    db.link_row = {"event_id": 5, "start_time": NOW + timedelta(hours=2)}
    rep = await bsd_service.fetch_odds_round(None)
    assert rep["requests_used"] == 0 and served.calls == []


# ----------------------------------------------------------------------------------------------- chart markers
def _absence(side, name, first, gone=None, status="injured"):
    return {"side": side, "name": name, "availability": status, "injury_type": "Knee", "first_seen": first, "gone_at": gone}


def test_absence_events_split_baseline_new_and_back():
    from app import bsd_news
    t0 = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)
    rows = [_absence("home", "A", t0), _absence("home", "B", t0 + timedelta(seconds=2)),                      # already out at the first check
            _absence("away", "C", t0), 
            _absence("home", "D", t0 + timedelta(hours=5)), _absence("home", "E", t0 + timedelta(hours=5, minutes=4)),   # one new event
            _absence("home", "F", t0 + timedelta(hours=7), t0 + timedelta(hours=9)),                           # went out, then back
            _absence("away", "C2", t0, t0 + timedelta(hours=3))]
    ev = bsd_news.absence_events(rows)
    by = [(e["kind"], e["side"], [p["name"] for p in e["players"]]) for e in ev]
    assert by == [("baseline", "away", ["C", "C2"]), ("baseline", "home", ["A", "B"]), ("back", "away", ["C2"]), ("out", "home", ["D", "E"]),
                  ("out", "home", ["F"]), ("back", "home", ["F"])]
    assert [e["time"] for e in ev] == sorted(e["time"] for e in ev)
    assert bsd_news.absence_events([]) == []


def test_a_recorded_first_check_makes_a_later_first_absence_new():
    from app import bsd_news
    t0 = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)
    rows = [_absence("home", "Late", t0 + timedelta(hours=4))]
    assert [e["kind"] for e in bsd_news.absence_events(rows)] == ["baseline"]          # no record of an earlier check: earliest sighting stands in
    assert [e["kind"] for e in bsd_news.absence_events(rows, first_check=t0)] == ["out"]


@pytest.mark.asyncio
async def test_news_events_service_uses_the_first_check_time(setup):
    client, db = setup(Served())
    t0 = datetime.now(timezone.utc) - timedelta(hours=10)
    db.link_row = {"event_id": 5, "news_first_checked_at": t0, "home_team": "Home FC", "away_team": "Away FC"}
    db.absences_rows = [_absence("home", "Late", t0 + timedelta(hours=4))]
    out = await bsd_service.news_events(1)
    assert out["linked"] and out["home"] == "Home FC" and [e["kind"] for e in out["events"]] == ["out"]
    db.link_row = None
    assert await bsd_service.news_events(1) == {"linked": False, "events": []}
