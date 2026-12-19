import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import af_odds

SAMPLE = json.loads((Path(__file__).parent / "data" / "af_odds_sample.json").read_text())
NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)


def test_parse_keeps_only_complete_match_winner_quotes():
    rows = af_odds.parse_match_winner(SAMPLE["response"])
    assert [r["bookmaker"] for r in rows] == ["Bwin", "Synthetic A (invented for tests)"]   # B lacks the away odd, C has no Match Winner
    bwin = rows[0]
    assert bwin["odds"] == [2.50, 2.95, 2.95]                                           # ordered home, draw, away whatever the API order
    assert bwin["fixture_id"] == 326090 and bwin["update"] == datetime(2020, 5, 15, 9, 49, 32, tzinfo=timezone.utc)
    assert sum(bwin["fair"]) == pytest.approx(1.0)
    assert bwin["margin_pct"] == pytest.approx((1 / 2.5 + 2 / 2.95 - 1) * 100)


def test_parse_ignores_bad_odds_and_empty_input():
    bad = {"fixture": {"id": 1}, "bookmakers": [{"id": 1, "name": "X", "bets": [{"id": 1, "name": "Match Winner", "values": [
        {"value": "Home", "odd": "n/a"}, {"value": "Draw", "odd": "3.0"}, {"value": "Away", "odd": "0.9"}]}]}]}
    assert af_odds.parse_match_winner([bad]) == [] and af_odds.parse_match_winner([]) == [] and af_odds.parse_match_winner(None) == []


def test_compare_flags_best_prices_and_value_against_pinnacle():
    rows = af_odds.parse_match_winner(SAMPLE["response"])
    ref = {"fair": [0.40, 0.30, 0.30]}
    summary = af_odds.compare(rows, ref)
    assert summary["best_odds"] == [2.60, 3.10, 2.95] and summary["best_books"][0].startswith("Synthetic A")
    bwin, synth = rows
    assert bwin["best"] == [False, False, True] and synth["best"] == [True, True, False]
    assert synth["value_pct"][0] == pytest.approx((2.60 * 0.40 - 1) * 100)         # pays more than Pinnacle's fair price: positive
    assert bwin["value_pct"][0] == pytest.approx((2.50 * 0.40 - 1) * 100)
    assert synth["delta_pp"][0] == pytest.approx((synth["fair"][0] - 0.40) * 100)
    assert summary["mean_margin_pct"] == pytest.approx((bwin["margin_pct"] + synth["margin_pct"]) / 2)


def test_off_market_needs_a_three_point_gap_on_some_outcome():
    rows = af_odds.parse_match_winner(SAMPLE["response"])
    af_odds.compare(rows, {"fair": list(rows[0]["fair"])})                          # reference equal to Bwin's own fair prices
    assert rows[0]["off_market"] is False and rows[0]["delta_pp"] == [pytest.approx(0)] * 3
    af_odds.compare(rows, {"fair": [rows[0]["fair"][0] + 0.05, rows[0]["fair"][1] - 0.05, rows[0]["fair"][2]]})
    assert rows[0]["off_market"] is True


def test_without_a_reference_nothing_is_compared():
    rows = af_odds.parse_match_winner(SAMPLE["response"])
    af_odds.compare(rows, None)
    assert rows[0]["value_pct"] == [None] * 3 and rows[0]["off_market"] is False and any(rows[0]["best"] + rows[1]["best"])


@pytest.mark.parametrize("hours,expected", [(1, 3), (3, 3), (10, 6), (24, 6), (50, 12), (72, 12), (100, 24)])
def test_refresh_interval_widens_with_distance_to_kickoff(hours, expected):
    assert af_odds.interval_for(hours) == timedelta(hours=expected)


def m(i, hours, last_hours_ago):
    return {"matchup_id": i, "kickoff": NOW + timedelta(hours=hours),
            "last_fetch": None if last_hours_ago is None else NOW - timedelta(hours=last_hours_ago)}


def test_plan_picks_due_matches_most_overdue_first_and_never_started_ones():
    matches = [m(1, 2, 1),          # 2 h out, fetched 1 h ago: not due (interval 3 h)
               m(2, 2, 6),          # due, ratio 2.0
               m(3, 20, 7),         # due, ratio 1.17
               m(4, 100, None),     # never fetched: first
               m(5, -1, None),      # kicked off: skipped
               m(6, 50, 5)]         # 12 h interval: not due
    assert [x["matchup_id"] for x in af_odds.plan_refresh(matches, NOW, requests_available=10)] == [4, 2, 3]


def test_plan_respects_the_request_budget_and_the_per_run_limit():
    matches = [m(i, 2, None) for i in range(1, 8)]
    assert len(af_odds.plan_refresh(matches, NOW, requests_available=3)) == 3
    assert len(af_odds.plan_refresh(matches, NOW, requests_available=50, max_n=4)) == 4
    assert af_odds.plan_refresh(matches, NOW, requests_available=0) == []
    assert [x["matchup_id"] for x in af_odds.plan_refresh([m(1, 9, None), m(2, 1, None)], NOW, 5)] == [2, 1]   # ties: nearest kickoff first
