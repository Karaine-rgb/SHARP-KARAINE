import json
from pathlib import Path

import pytest

from app import af_fixtures as F
from app.af_results import decide_score_update

SAMPLE = json.loads((Path(__file__).parent / "data" / "af_fixture_sample.json").read_text())


def test_parse_the_documented_fixture_shape():
    fx = F.parse_many(SAMPLE["response"])[0]
    assert fx["id"] == 239625 and fx["home"] == "Rapide Oued ZEM" and fx["away"] == "Wydad AC"
    assert fx["status"] == "HT" and fx["kickoff"].isoformat() == "2020-02-06T14:00:00+00:00"
    assert fx["goals_home"] == 0 and fx["goals_away"] == 1 and fx["ft_home"] is None


def test_unusable_fixture_is_dropped():
    assert F.parse_fixture({"fixture": {}}) is None
    assert F.parse_many([{"teams": {}}]) == []


def fixture(status, ft=(None, None), goals=(None, None)):
    return {"status": status, "ft_home": ft[0], "ft_away": ft[1], "goals_home": goals[0], "goals_away": goals[1]}


@pytest.mark.parametrize("fx,expected", [
    (fixture("FT", ft=(2, 1), goals=(2, 1)), ("finished", 2, 1)),
    (fixture("AET", ft=(1, 1), goals=(3, 2)), ("finished", 1, 1)),       # extra time: the 90-minute score, not the final goals
    (fixture("PEN", ft=(0, 0), goals=(0, 0)), ("finished", 0, 0)),
    (fixture("FT", goals=(3, 0)), ("finished", 3, 0)),                    # plain FT without a fulltime block: goals are the 90-minute score
    (fixture("AET", goals=(3, 2)), ("finished", None, None)),             # AET without fulltime: unknown, never guessed
    (fixture("NS"), ("scheduled", None, None)),
    (fixture("TBD"), ("scheduled", None, None)),
    (fixture("2H", goals=(1, 0)), ("live", None, None)),
    (fixture("HT", goals=(1, 0)), ("live", None, None)),
    (fixture("PST"), ("void", None, None)),
    (fixture("CANC"), ("void", None, None)),
    (fixture("ABD"), ("void", None, None)),
])
def test_result_of(fx, expected):
    r = F.result_of(fx)
    assert (r["state"], r["home"], r["away"]) == expected


def test_day_cache_expires_and_finds_fixtures():
    t = [0.0]
    cache = F.DayCache(ttl_seconds=100, now_fn=lambda: t[0])
    cache.put("2026-12-19", [{"id": 7}])
    assert cache.get("2026-12-19") == [{"id": 7}] and cache.find(7) == {"id": 7} and cache.find(8) is None
    t[0] = 101.0
    assert cache.get("2026-12-19") is None


@pytest.mark.parametrize("db,source,api,expected", [
    ((None, None), None, (2, 1), "set"),
    ((2, 1), "manual", (2, 1), "same"),
    ((2, 1), None, (3, 1), "conflict"),          # typed (or older) score is never overwritten
    ((2, 1), "manual", (3, 1), "conflict"),
    ((2, 1), "api", (3, 1), "set"),              # the API corrected its own earlier score
    ((2, 1), "api", (2, 1), "same"),
    ((None, None), None, (None, None), "skip"),
    ((2, 1), "manual", (None, None), "skip"),
])
def test_decide_score_update(db, source, api, expected):
    assert decide_score_update(db[0], db[1], source, api[0], api[1]) == expected
