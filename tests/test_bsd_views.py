from datetime import datetime, timedelta, timezone

import pytest

from app import bsd_views as v

# shapes copied from live responses (Liverpool v Tottenham)
PRED = {"updated_at": "2026-12-19T10:05:35Z", "markets": {
    "match_result": {"prob_home": 50.0, "prob_draw": 24.7, "prob_away": 25.3, "predicted": "H"}, "expected_goals": {"home": 1.86, "away": 1.08},
    "over_under": {"prob_over_15": 80.3, "prob_over_25": 60.0, "prob_over_35": 37.9}, "btts": {"prob_yes": 61.5}, "score": {"most_likely": "1-1"}},
    "model": {"confidence": 0.5003, "version": "dc-blend-v1"}}
POLY = {"markets": {"1x2": {"home": 0.515, "draw": 0.245, "away": 0.245}, "btts": {"yes": 0.255, "no": 0.745},
                    "over_under": {"over_25": 0.369, "under_25": 0.631}}, "liquidity": {"volume_24hr": 43.9, "liquidity_clob": 291142.2}}


def test_prediction_is_converted_to_probabilities():
    p = v.parse_prediction(PRED)
    assert p["probs"] == pytest.approx([0.5, 0.247, 0.253]) and sum(p["probs"]) == pytest.approx(1.0)
    assert (p["xg_home"], p["xg_away"], p["over25"], p["btts"]) == (1.86, 1.08, 0.6, 0.615)
    assert p["likely_score"] == "1-1" and p["version"] == "dc-blend-v1"


def test_prediction_without_a_1x2_is_none():
    assert v.parse_prediction({"markets": {"match_result": {"prob_home": 50.0}}}) is None
    assert v.parse_prediction({}) is None and v.parse_prediction(None) is None


def test_polymarket_is_rescaled_and_keeps_the_raw_sum():
    p = v.parse_polymarket(POLY)
    assert sum(p["probs"]) == pytest.approx(1.0) and p["raw_sum"] == pytest.approx(1.005)
    assert p["probs"][0] == pytest.approx(0.515 / 1.005) and p["liquidity"] == 291142.2 and p["over25"] == 0.369
    assert v.parse_polymarket({"markets": {}}) is None


def test_compare_and_agreement():
    c = v.compare_to_pinnacle([0.50, 0.25, 0.25], [0.47, 0.26, 0.27])
    assert c["delta_pp"] == pytest.approx([3.0, -1.0, -2.0]) and c["off_market"] is True
    assert v.compare_to_pinnacle([0.5, 0.25, 0.25], [0.49, 0.26, 0.25])["off_market"] is False
    assert v.compare_to_pinnacle([0.5, 0.25, 0.25], None)["delta_pp"] == [None] * 3
    a = v.agreement([{"name": "pinnacle", "probs": [0.5, 0.3, 0.2]}, {"name": "model", "probs": [0.3, 0.3, 0.4]}])
    assert a["same_favourite"] is False and a["picks"] == {"pinnacle": "home", "model": "away"}
    assert v.agreement([{"name": "pinnacle", "probs": [0.5, 0.3, 0.2]}])["same_favourite"] is None


def test_h2h_and_form():
    h = v.parse_h2h({"total_matches": 74, "home_wins": 39, "draws": 18, "away_wins": 17, "avg_total_goals": 3.12,
                     "recent_matches": [{"home": "A", "away": "B", "date": "2026-09-15T19:00:00+00:00", "score": "3-1"}] * 8})
    assert h["meetings"] == 74 and len(h["recent"]) == 5 and h["recent"][0]["date"] == "2026-09-15"
    assert v.parse_h2h({"total_matches": 0}) is None
    f = v.parse_form({"overall": {"matches": 5, "won": 2, "drawn": 1, "lost": 2, "goals_for": 7, "goals_against": 8, "form": "WDLLW", "points_per_match": 1.4},
                      "from_date": "2026-12-02T19:30:00+00:00", "to_date": "2026-12-16T20:00:00+00:00"})
    assert f["form"] == "WDLLW" and f["to"] == "2026-12-16"
    assert v.parse_form({"overall": {"matches": 0}}) is None


KO = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


def ev(kickoff=KO, state="scheduled", status="notstarted"):
    return {"kickoff": kickoff, "state": state, "status": status}


def test_schedule_alerts():
    assert v.schedule_alerts(KO, KO, ev()) == []
    moved = v.schedule_alerts(KO, KO, ev(KO + timedelta(hours=2)))
    assert [a["kind"] for a in moved] == ["kickoff"]                 # the mismatch with Pinnacle is not reported twice
    assert [a["kind"] for a in v.schedule_alerts(KO, KO, ev(state="void", status="postponed"))] == ["status"]
    assert [a["kind"] for a in v.schedule_alerts(KO, KO + timedelta(hours=1), ev())] == ["mismatch"]
    assert v.schedule_alerts(None, KO, ev(KO + timedelta(minutes=3))) == []      # within tolerance
    assert [a["kind"] for a in v.schedule_alerts(KO, KO, ev(KO + timedelta(minutes=3), "void", "canceled"))] == ["status"]


def test_score_sources_uses_only_matches_every_source_covers():
    matches = [
        {"result": "home", "sources": {"a": [0.6, 0.2, 0.2], "b": [0.4, 0.3, 0.3]}},
        {"result": "away", "sources": {"a": [0.6, 0.2, 0.2], "b": [0.2, 0.3, 0.5]}},
        {"result": "draw", "sources": {"a": [0.3, 0.4, 0.3]}},              # b missing: dropped from both
    ]
    out = v.score_sources(matches)
    assert out["matches"] == 2
    a, b = out["sources"]
    assert (a["name"], a["favourite_right"], b["favourite_right"]) == ("a", 1, 2)
    assert a["brier"] == pytest.approx(((0.4**2 + 0.2**2 + 0.2**2) + (0.6**2 + 0.2**2 + 0.8**2)) / 2)
    assert b["brier"] < a["brier"] and 0 < a["logloss"] < 2
    assert v.score_sources([])["matches"] == 0
