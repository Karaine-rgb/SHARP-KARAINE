import pytest

from app import bsd_events as E
from app.score_rules import decide_score_update


def raw(status, hs=None, as_=None, **extra):
    base = {"id": 7, "league_id": 1, "home_team_id": 11, "away_team_id": 22, "home_team": "Liverpool FC", "away_team": "Tottenham Hotspur",
            "event_date": "2026-12-19T17:30:00+00:00", "status": status, "home_score": hs, "away_score": as_,
            "extra_time_score": None, "penalty_shootout": None}
    base.update(extra)
    return base


def test_parse_event_keeps_the_fields_the_tool_uses():
    ev = E.parse_event(raw("finished", 2, 1))
    assert ev["id"] == 7 and ev["home"] == "Liverpool FC" and ev["home_team_id"] == 11 and ev["away_team_id"] == 22
    assert ev["kickoff"].isoformat() == "2026-12-19T17:30:00+00:00" and ev["state"] == "finished" and (ev["ft_home"], ev["ft_away"]) == (2, 1)


def test_unusable_events_are_dropped():
    assert E.parse_event({"id": 1}) is None and E.parse_event({"home_team": "A", "away_team": "B"}) is None
    assert E.parse_event(raw("finished", home_team="")) is None
    assert E.parse_many([{"nope": 1}, raw("notstarted")])[0]["state"] == "scheduled"


@pytest.mark.parametrize("status,state", [
    ("notstarted", "scheduled"), ("upcoming", "scheduled"), ("inprogress", "live"), ("1st_half", "live"), ("halftime", "live"), ("live", "live"),
    ("finished", "finished"), ("aet", "extra_time"), ("penalties", "extra_time"),
    ("postponed", "void"), ("cancelled", "void"), ("unresolved", "void"), ("something_new", "unknown"), ("", "unknown"),
])
def test_status_vocabularies(status, state):
    assert E.parse_event(raw(status))["state"] == state


@pytest.mark.parametrize("ev,expected", [
    (raw("finished", 2, 1), ("finished", 2, 1)),
    (raw("finished", 0, 0), ("finished", 0, 0)),
    (raw("finished"), ("finished", None, None)),                                            # finished without a score: unknown, never guessed
    (raw("aet", 3, 2, extra_time_score={"home": 1, "away": 1}), ("extra_time", None, None)),  # unclear if 3-2 includes extra time: left for a person
    (raw("penalties", 1, 1, penalty_shootout={"home": 4, "away": 3}), ("extra_time", None, None)),
    (raw("notstarted"), ("scheduled", None, None)),
    (raw("2nd_half", 1, 0), ("live", None, None)),
    (raw("postponed"), ("void", None, None)),
    (raw("weird"), ("unknown", None, None)),
])
def test_result_of(ev, expected):
    r = E.result_of(E.parse_event(ev))
    assert (r["state"], r["home"], r["away"]) == expected


def test_day_cache_expires_and_finds_events():
    t = [0.0]
    cache = E.DayCache(ttl_seconds=100, now_fn=lambda: t[0])
    cache.put("2026-12-19", [{"id": 7}])
    assert cache.get("2026-12-19") == [{"id": 7}] and cache.find(7) == {"id": 7} and cache.find(8) is None
    t[0] = 101.0
    assert cache.get("2026-12-19") is None


@pytest.mark.parametrize("db,source,api,expected", [
    ((None, None), None, (2, 1), "set"),
    ((2, 1), "manual", (2, 1), "same"),
    ((2, 1), None, (3, 1), "conflict"),
    ((2, 1), "manual", (3, 1), "conflict"),
    ((2, 1), "api", (3, 1), "set"),
    ((2, 1), "api", (2, 1), "same"),
    ((None, None), None, (None, None), "skip"),
])
def test_decide_score_update(db, source, api, expected):
    assert decide_score_update(db[0], db[1], source, api[0], api[1]) == expected
