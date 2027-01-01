import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import HTTPException

from app import bsd_api, bsd_client, bsd_stats
from app.bsd_budget import RequestBudget
from app.bsd_client import BsdClient, BsdError
from tests.test_bsd_budget import FakeStore

NOW = datetime.now(timezone.utc)


def block(n, **stats):
    return {"matches": n, "won": n, "drawn": 0, "lost": 0, "goals_for": 2 * n, "goals_against": n, "form": "W" * n, "points_per_match": 3.0 if n else None,
            "stats": {k: {"average": v, "total": v * n, "matches": n} for k, v in stats.items()}}


def form(**stats):
    return {"team_name": "X", "from_date": "2026-10-01T15:00:00+00:00", "to_date": "2026-12-20T15:00:00+00:00", "overall": block(4, **stats), "home": block(2, **stats),
            "away": block(2, **stats), "vs_stronger": block(0), "vs_weaker": block(4, **stats)}


def rating(team, league, rank):
    return {"team": {"id": team, "name": f"T{team}"}, "league": {"id": league, "name": f"L{league}"}, "attack": 1.2412, "defence": 0.6735, "rating": 0.816, "goals_for": 1.783,
            "goals_against": 0.968, "rank_in_league": rank, "league_teams": 20, "global_rating": 2048.0, "global_rank": 2, "effective_matches": 50.1}


def row(team, pos, **kw):
    return {"position": pos, "team_id": team, "team_name": f"T{team}", "played": 18, "won": 12, "drawn": 5, "lost": 1, "gf": 31, "ga": 16, "gd": 15, "pts": 41,
            "xgf": 32.0, "xga": 18.8, "xgd": 13.2, "xg_games": 18, "form": "WDWWD", "zone": {"label": "Champions League", "type": "qualification"}, **kw}


STATS = {"stats": {
    "home": {"total_shots": 8, "crosses": {"value": 4, "total": 19, "pct": 21}, "xg": {"actual": 0.9, "estimated": None}, "distance_covered": "121.4 km", "tackles": 9, "total_tackles": 9, "offsides": None},
    "away": {"total_shots": 15, "crosses": {"value": 2, "total": 10, "pct": 20}, "xg": {"actual": 1.7}, "tackles": 11, "total_tackles": 11},
    "first_half": {"home": {"total_shots": 3}, "away": {"total_shots": 6}}}, "xg_estimated": False, "shotmap": [
    {"min": 80, "home": False, "type": "block", "sit": "assisted", "body": "right-foot", "xg": 0.032, "xgot": None, "pos": {"x": 20.1, "y": 34.2}, "player_id": 7},
    {"min": 45, "added": 2, "home": True, "type": "goal", "gtype": "own", "sit": "own-goal", "xg": None, "pos": {"x": 3, "y": 50}, "player_id": 99},
    {"min": 12, "home": True, "type": "goal", "sit": "penalty", "body": "left-foot", "xg": 0.79, "xgot": 0.9, "pos": {"x": 11.5, "y": 50}, "player_id": 5, "xg_estimated": True},
    {"min": 120, "home": True, "type": "goal", "sit": "shootout", "xg": 0.79, "pos": {"x": 11.5, "y": 50}, "player_id": 5}]}
LINEUPS = {"lineups": {"home": {"players": [{"id": 5, "name": "Five"}], "substitutes": []}, "away": {"players": [], "substitutes": [{"id": 7, "name": "Seven"}]}}}


def game(eid, days_ago, home, away, status="finished"):
    return {"id": eid, "event_date": (NOW - timedelta(days=days_ago)).isoformat(), "status": status, "home_team_id": home, "home_team": f"T{home}", "away_team_id": away,
            "away_team": f"T{away}", "home_score": 1 if status == "finished" else None, "away_score": 0 if status == "finished" else None, "league_id": 1}


@pytest.fixture
def setup(monkeypatch):
    def build(kickoff=NOW + timedelta(days=1), linked=True, event=None, fail=(), ratings=None, teams=(11, 12)):
        calls = []
        ratings_ = ratings if ratings is not None else [rating(11, 1, 1), rating(12, 1, 2)]

        def handler(request):
            path, q = request.url.path.replace("/api/v2/", "").strip("/"), dict(request.url.params)
            calls.append((path, q))
            if any(f in path for f in fail):
                return httpx.Response(500, json={"detail": "boom"})
            if path == "events/5":
                return httpx.Response(200, json={"id": 5, "league_id": 1, "season_id": 100, "home_team": "T11", "away_team": "T12", "status": "notstarted", "event_date": kickoff.isoformat(), **(event or {})})
            if path.endswith("/form"):
                return httpx.Response(200, json=form(xg=1.6, expected_goals=1.5, tackles=10, total_tackles=10, crosses=22.0) if "11" in path else form(xg=1.1, fouls=9))
            if path == "ratings":
                key = "team_id" if "team_id" in q else "league_id"
                out = [r for r in ratings_ if str(r["team" if key == "team_id" else "league"]["id"]) == q[key]]
                return httpx.Response(200, json={"results": out})
            if path.endswith("/standings"):
                lid = int(path.split("/")[1])
                return httpx.Response(200, json={"season": {"id": 100 * lid, "name": f"S{lid}"}, "standings": [row(11 if lid == 1 else 12, 1), row(50, 2, zone=None, xgf=None)], "zones": []})
            if path.endswith("/player-stats"):
                return httpx.Response(200, json={"players": [{"player": {"id": 1, "name": "Sub"}, "minutes": 10, "goals": 0}, {"player": {"id": 2, "name": "Star"}, "minutes": 900, "goals": 7, "expected_goals": 5.25}]})
            if path.endswith("/fixtures"):
                tid = int(path.split("/")[1])
                return httpx.Response(200, json={"results": [game(tid * 10 + 1, 9, tid, 50), game(tid * 10 + 2, 2, 51, tid), game(tid * 10 + 3, 1, tid, 52, "postponed"), game(5, 0, 11, 12)]})
            if path.endswith("/stats"):
                return httpx.Response(200, json=STATS)
            if path.endswith("/lineups"):
                return httpx.Response(200, json=LINEUPS)
            return httpx.Response(404, json={"detail": "?"})

        class DB:
            async def fetchrow(self, query, *p):
                return {"event_id": 5, "home_team_id": teams[0], "away_team_id": teams[1], "bsd_home": "Home FC", "bsd_away": "Away FC", "start_time": kickoff} if linked else None

            async def execute(self, *a):
                raise AssertionError("team statistics must not be written to the database")

        monkeypatch.setattr(bsd_client, "client", BsdClient(RequestBudget(5000, 100000, 7500, store=FakeStore()), "t", "https://x.test/api/v2", transport=httpx.MockTransport(handler)))
        monkeypatch.setattr(bsd_stats, "db", DB())
        bsd_stats.clear()
        return calls
    yield build
    bsd_stats.clear()


def paths(calls):
    return [p for p, _ in calls]


@pytest.mark.asyncio
async def test_team_averages_come_in_all_five_splits(setup):
    calls = setup()
    out = await bsd_stats.team_stats(1, 20)
    home, away = out["teams"]["home"], out["teams"]["away"]
    assert list(home["splits"]) == ["overall", "home", "away", "vs_stronger", "vs_weaker"] and home["name"] == "Home FC"
    assert home["splits"]["home"]["stats"]["crosses"] == [22.0, 2] and home["splits"]["vs_stronger"] == {
        "matches": 0, "won": 0, "drawn": 0, "lost": 0, "goals_for": 0, "goals_against": 0, "form": "", "points_per_match": None, "stats": {}}
    # measured xG wins over the blended "xg"; a team with only "xg" has estimated values and says so; BSD's duplicate of tackles is dropped
    assert home["splits"]["overall"]["stats"]["expected_goals"] == [1.5, 4] and home["xg_estimated"] is False
    assert away["splits"]["overall"]["stats"]["expected_goals"] == [1.1, 4] and away["xg_estimated"] is True
    labels = {s["key"]: s for g in out["groups"] for s in g["stats"]}
    assert set(labels) == {"expected_goals", "tackles", "crosses", "fouls"} and labels["crosses"]["kind"] == "ratio"
    forms = [q for p, q in calls if p.endswith("/form")]
    assert forms == [{"last": "20", "league_id": "1"}] * 2 and out["before_kickoff"] is False


@pytest.mark.asyncio
async def test_after_kickoff_only_earlier_games_count_and_all_competitions_can_be_asked_for(setup):
    ko = NOW - timedelta(days=2)
    calls = setup(kickoff=ko)
    out = await bsd_stats.team_stats(1, 10, league_only=False)
    forms = [q for p, q in calls if p.endswith("/form")]
    assert forms == [{"last": "10", "date_to": ko.strftime("%Y-%m-%dT%H:%M:%SZ")}] * 2 and out["before_kickoff"] is True
    assert "ratings" not in paths(calls) and "events/5" not in paths(calls)


@pytest.mark.asyncio
async def test_answers_are_kept_in_memory_and_shared(setup, monkeypatch):
    calls = setup()
    await asyncio.gather(bsd_stats.team_stats(1), bsd_stats.team_stats(1))
    first = len(calls)
    assert first == 4                                                          # event, league ratings, two forms: the two callers shared them
    await bsd_stats.team_stats(1)
    assert len(calls) == first
    monkeypatch.setattr(bsd_stats, "_now", lambda: NOW + timedelta(hours=4))
    await bsd_stats.team_stats(1)
    assert [p for p in paths(calls)[first:]] == ["teams/11/form", "teams/12/form"]


@pytest.mark.asyncio
async def test_the_cache_stays_bounded_and_errors_are_not_kept(setup, monkeypatch):
    setup()
    monkeypatch.setattr(bsd_stats, "MAX_CACHED", 3)

    async def value():
        return 1

    for i in range(10):
        await bsd_stats._cached(("k", i), timedelta(hours=1), value)
    assert len(bsd_stats._cache) == 3 and len(bsd_stats._locks) <= 4
    tries = []

    async def flaky():
        tries.append(1)
        if len(tries) == 1:
            raise BsdError("boom")
        return "ok"

    with pytest.raises(BsdError):
        await bsd_stats._cached(("f",), timedelta(hours=1), flaky)
    assert await bsd_stats._cached(("f",), timedelta(hours=1), flaky) == "ok"


@pytest.mark.asyncio
async def test_league_table_has_xg_for_and_against(setup):
    setup()
    out = await bsd_stats.league_tables(1)
    assert len(out["tables"]) == 1 and out["team_ids"] == {"home": 11, "away": 12}
    t = out["tables"][0]
    assert (t["league"], t["season"]) == ("L1", "S1")
    assert (t["rows"][0]["xgf"], t["rows"][0]["xga"], t["rows"][0]["xgd"], t["rows"][0]["zone"]) == (32.0, 18.8, 13.2, "Champions League")
    assert t["rows"][1]["xgf"] is None and t["rows"][1]["zone"] is None


@pytest.mark.asyncio
async def test_a_tie_between_leagues_uses_each_teams_own_league_and_season(setup):
    calls = setup(event={"league_id": 7, "season_id": 700}, ratings=[rating(11, 1, 1), rating(12, 2, 3)])
    assert [t["league_id"] for t in (await bsd_stats.league_tables(1))["tables"]] == [1, 2]
    await bsd_stats.team_stats(1)
    assert [q["league_id"] for p, q in calls if p.endswith("/form")] == ["1", "2"]
    await bsd_stats.players(1, "away")
    assert [q for p, q in calls if p == "teams/12/player-stats"] == [{"season_id": "200"}]
    r = await bsd_stats.ratings(1)
    assert [x["league"] for x in r["leagues"]] == ["L1", "L2"] and r["teams"]["away"]["rank"] == 3


@pytest.mark.asyncio
async def test_ratings_keep_attack_defence_and_overall(setup):
    setup(ratings=[rating(11, 1, 1)])
    r = await bsd_stats.ratings(1)
    h = r["teams"]["home"]
    assert (h["attack"], h["defence"], h["rating"], h["rank"], h["global_rating"]) == (1.2412, 0.6735, 0.816, 1, 2048.0) and h["name"] == "Home FC"
    assert r["teams"]["away"] is None                                           # a team BSD does not rate


@pytest.mark.asyncio
async def test_every_player_is_listed_most_minutes_first(setup):
    calls = setup()
    out = await bsd_stats.players(1, "home")
    assert [(p["name"], p["minutes"], p["goals"]) for p in out["players"]] == [("Star", 900, 7), ("Sub", 10, 0)] and out["names"] == {"home": "Home FC", "away": "Away FC"}
    assert [q for p, q in calls if p == "teams/11/player-stats"] == [{"season_id": "100"}]


@pytest.mark.asyncio
async def test_only_finished_games_are_offered_and_this_match_once_it_is_over(setup):
    setup()
    out = await bsd_stats.matches(1)
    assert [g["event_id"] for g in out["teams"]["home"]["games"]] == [112, 111] and out["this_match"] is None
    setup(kickoff=NOW - timedelta(hours=3), event={"status": "finished", "home_score": 2, "away_score": 1})
    assert (await bsd_stats.matches(1))["this_match"]["home_score"] == 2
    setup(kickoff=NOW - timedelta(hours=1), event={"status": "inprogress", "home_score": 2, "away_score": 1})
    assert (await bsd_stats.matches(1))["this_match"] is None


@pytest.mark.asyncio
async def test_one_match_gives_all_statistics_halves_and_named_shots(setup):
    setup()
    m = await bsd_stats.match_stats(1, 112)
    home = m["periods"]["match"]["home"]
    assert home["crosses"] == {"won": 4, "total": 19, "pct": 21.0} and home["expected_goals"] == 0.9 and home["distance_covered"] == "121.4 km"
    assert "total_tackles" not in home and "offsides" not in home and list(m["periods"]) == ["match", "first_half"]
    assert [(s["minute"], s["player"], s["own_goal"]) for s in m["shots"]] == [(12, "Five", False), (45, None, True), (80, "Seven", False)]    # the shoot-out kick is left out
    assert m["shots"][0]["estimated"] is True and (m["shots"][0]["x"], m["shots"][0]["y"]) == (11.5, 50.0)
    with pytest.raises(LookupError):
        await bsd_stats.match_stats(1, 999)                                     # not one of the two teams' games


@pytest.mark.asyncio
async def test_missing_lineups_only_cost_the_names(setup):
    setup(fail=("lineups",))
    m = await bsd_stats.match_stats(1, 112)
    assert len(m["shots"]) == 3 and all(s["player"] is None for s in m["shots"])


def test_a_match_with_basic_counters_or_nothing_does_not_break():
    m = bsd_stats.parse_match({"stats": {"home": {"attack": 90, "total_shots": None}, "away": {"attack": 80}}, "shotmap": None}, None)
    assert m["periods"]["match"]["home"] == {"attack": 90.0} and m["shots"] == []
    assert bsd_stats.parse_match({}, None) == {"periods": {}, "groups": [], "shots": [], "xg_estimated": False}
    assert bsd_stats._catalogue({"brand_new_stat"}) == [{"title": "More", "stats": [{"key": "brand_new_stat", "label": "Brand new stat", "kind": "dec"}]}]


@pytest.mark.asyncio
async def test_endpoints_report_requests_and_map_errors(setup):
    setup()
    out = await bsd_api.stats_team(matchup_id=1, last=10, league_only=True)
    assert out["requests_used"] == 4 and (await bsd_api.stats_team(matchup_id=1, last=10, league_only=True))["requests_used"] == 0
    setup(linked=False)
    with pytest.raises(HTTPException) as e:
        await bsd_api.stats_table(matchup_id=1)
    assert e.value.status_code == 404
    setup(teams=(None, 12))
    with pytest.raises(HTTPException) as e:
        await bsd_api.stats_players(matchup_id=1, side="home")
    assert e.value.status_code == 404
    setup(fail=("form",))
    with pytest.raises(HTTPException) as e:
        await bsd_api.stats_team(matchup_id=1, last=10, league_only=True)
    assert e.value.status_code == 502


@pytest.mark.asyncio
async def test_the_offline_mock_serves_every_tab(monkeypatch):
    from app import bsd_mock
    client = BsdClient(RequestBudget(5000, 100000, 7500, store=FakeStore()), "t", "https://x.test/api/v2", transport=httpx.MockTransport(bsd_mock.handler))
    monkeypatch.setattr(bsd_client, "client", client)
    day = (NOW + timedelta(days=1)).date().isoformat()
    ev = (await client.events_on(day))[0]

    class DB:
        async def fetchrow(self, *a):
            return {"event_id": ev["id"], "home_team_id": ev["home_team_id"], "away_team_id": ev["away_team_id"], "bsd_home": ev["home_team"], "bsd_away": ev["away_team"],
                    "start_time": datetime.fromisoformat(ev["event_date"])}
    monkeypatch.setattr(bsd_stats, "db", DB())
    bsd_stats.clear()
    assert (await bsd_stats.team_stats(1))["teams"]["home"]["splits"]["vs_weaker"]["stats"]
    assert (await bsd_stats.league_tables(1))["tables"][0]["rows"] and (await bsd_stats.ratings(1))["teams"]["away"]["attack"]
    assert (await bsd_stats.players(1, "away"))["players"]
    games = (await bsd_stats.matches(1))["teams"]["home"]["games"]
    assert len(games) == 6 and len((await bsd_stats.match_stats(1, games[0]["event_id"]))["shots"]) == 10
    bsd_stats.clear()


@pytest.mark.asyncio
async def test_performance_is_cut_down_to_what_says_how_a_team_plays(setup, monkeypatch):
    setup()
    monkeypatch.setattr(bsd_stats, "_table_rows", lambda data: [{"team_id": t, "position": 1, "played": 10, "xg_games": 10, "gf": 9, "ga": 8, "xgf": x, "xga": y} for t, x, y in ((11, 20.0, 9.0), (12, 10.0, 15.0), (50, 15.0, 10.0), (51, 12.0, 12.0))])
    p = await bsd_stats.performance(1)
    h = p["home"]
    assert h["overall"]["matches"] == 4 and h["overall"]["gf"] == 2.0 and h["overall"]["xg"] == 1.5 and h["venue"]["matches"] == 2 and h["vs_stronger"]["matches"] == 0 and h["vs_stronger"]["gf"] is None
    assert h["season"]["created"] == (1, 4) and h["season"]["allowed"] == (1, 4) and p["away"]["season"]["created"] == (4, 4) and p["away"]["season"]["allowed"] == (4, 4)
    assert h["rating"] is None and p["away"]["estimated"] is True                        # two rated teams are too few to rank
    setup(fail=("form", "standings"))
    p = await bsd_stats.performance(1)
    assert p["home"]["overall"] is None and p["home"]["season"] is None


@pytest.mark.asyncio
async def test_one_games_xg_is_read_once(setup):
    calls = setup()
    assert await bsd_stats.game_xg(9) == {"home": 0.9, "away": 1.7, "estimated": False}
    await bsd_stats.game_xg(9)
    assert paths(calls) == ["events/9/stats"]


@pytest.mark.asyncio
async def test_a_game_without_xg_gives_none(setup, monkeypatch):
    setup()

    async def basic(event_id):
        return {"stats": {"home": {"attack": 90}, "away": {"attack": 80}}}
    monkeypatch.setattr(bsd_client.client, "event_stats", basic)
    assert await bsd_stats.game_xg(10) is None
