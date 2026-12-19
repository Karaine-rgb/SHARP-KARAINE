from datetime import date, datetime, timedelta, timezone

import pytest

from app import bsd_news, bsd_odds

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)

SQUAD = {"team_id": 1, "count": 4, "players": [
    {"id": 325, "name": "Virgil van Dijk", "position": "D", "availability": "doubtful", "injury_type": "Knee Injury", "injury_expected_return": "2026-12-23"},
    {"id": 4710, "name": "Giovanni Leoni", "position": "D", "availability": "injured", "injury_type": "Cruciate Ligament Injury", "injury_expected_return": "2026-12-20"},
    {"id": 327, "name": "Ryan Gravenberch", "position": "M", "availability": "suspended", "injury_type": "5 yellow cards", "injury_expected_return": None},
    {"id": 323, "name": "Joe Gomez", "position": "D", "availability": "available", "injury_type": "", "injury_expected_return": None}]}


def test_squad_absences_keep_only_players_who_are_out():
    out = bsd_news.parse_squad_absences(SQUAD)
    assert [p["name"] for p in out] == ["Virgil van Dijk", "Giovanni Leoni", "Ryan Gravenberch"]
    assert out[0]["expected_return"] == date(2026, 12, 23) and out[2]["expected_return"] is None and out[1]["injury_type"] == "Cruciate Ligament Injury"
    assert bsd_news.parse_squad_absences({}) == [] and bsd_news.parse_squad_absences(None) == []


def test_lineups_confirmed_predicted_and_unavailable():
    resp = {"event_id": 1, "lineup_status": "predicted", "beta": True, "updated_at": "2026-12-19T10:00:00Z",
            "lineups": {"home": {"formation": "4-3-3", "confidence": 0.71, "players": [{"name": "Alisson", "position": "G", "jersey_number": 1}], "substitutes": [{"name": "Sub", "position": "M"}]},
                        "away": {"formation": "4-2-3-1", "confidence": 0.6, "players": [], "substitutes": []}},
            "unavailable_players": {"home": [{"id": 1, "name": "Hurt", "status": "injured", "reason": "Muscle Injury"}], "away": []}}
    out = bsd_news.parse_lineups(resp)
    assert out["status"] == "predicted" and out["home"]["formation"] == "4-3-3" and out["home"]["starters"][0] == {"name": "Alisson", "position": "G", "number": 1}
    assert out["unavailable"]["home"] == [{"id": 1, "name": "Hurt", "status": "injured", "reason": "Muscle Injury"}] and out["unavailable"]["away"] == []
    empty = bsd_news.parse_lineups({"event_id": 1, "lineup_status": "unavailable", "lineups": None, "unavailable_players": None, "updated_at": None})
    assert empty["status"] == "unavailable" and empty["home"] is None and empty["unavailable"] == {"home": [], "away": []}


def consensus(**over):
    odds = {"home_win": 2.10, "draw": 3.50, "away_win": 3.60, "over_25_goals": 1.95, "under_25_goals": 1.90, "btts_yes": None}
    odds.update(over)
    return {"event_id": 1, "odds": odds, "last_update_at": "2026-12-19T11:00:00Z", "last_change_at": "2026-12-19T10:40:00Z",
            "next_update_at": "2026-12-19T12:30:00Z", "update_interval_seconds": 5400}


def test_parse_consensus_gives_fair_probabilities_margin_and_the_refresh_times():
    c = bsd_odds.parse_consensus(consensus())
    assert c["odds"] == [2.10, 3.50, 3.60] and sum(c["fair"]) == pytest.approx(1.0)
    assert c["margin_pct"] == pytest.approx((1 / 2.1 + 1 / 3.5 + 1 / 3.6 - 1) * 100)
    assert c["over25"] == 1.95 and c["under25"] == 1.90
    assert c["last_change_at"] == datetime(2026, 12, 19, 10, 40, tzinfo=timezone.utc) and c["next_update_at"] == datetime(2026, 12, 19, 12, 30, tzinfo=timezone.utc)


def test_parse_consensus_returns_none_when_the_1x2_is_not_priced():
    assert bsd_odds.parse_consensus(consensus(home_win=None)) is None
    assert bsd_odds.parse_consensus(consensus(draw=0.9)) is None
    assert bsd_odds.parse_consensus({"odds": None}) is None and bsd_odds.parse_consensus(None) is None
    assert bsd_odds.parse_consensus(consensus(over_25_goals=None))["over25"] is None


def test_compare_with_pinnacle_and_the_off_market_flag():
    c = bsd_odds.parse_consensus(consensus())
    ref = {"fair": list(c["fair"])}
    same = bsd_odds.compare(c["fair"], c["odds"], ref)
    assert same["off_market"] is False and same["delta_pp"] == [pytest.approx(0)] * 3
    away = bsd_odds.compare(c["fair"], c["odds"], {"fair": [c["fair"][0] + 0.05, c["fair"][1] - 0.05, c["fair"][2]]})
    assert away["off_market"] is True and away["value_pct"][0] == pytest.approx((2.10 * (c["fair"][0] + 0.05) - 1) * 100)
    none = bsd_odds.compare(c["fair"], c["odds"], None)
    assert none["delta_pp"] == [None] * 3 and none["off_market"] is False


@pytest.mark.parametrize("hours,minutes", [(1, 30), (3, 30), (10, 120), (24, 120), (50, 360), (72, 360), (100, 720)])
def test_refresh_interval_widens_with_distance_to_kickoff(hours, minutes):
    assert bsd_odds.refresh_interval(hours) == timedelta(minutes=minutes)


def m(i, hours, last_min_ago, next_in_min=None):
    return {"matchup_id": i, "kickoff": NOW + timedelta(hours=hours),
            "last_fetch": None if last_min_ago is None else NOW - timedelta(minutes=last_min_ago),
            "next_update_at": None if next_in_min is None else NOW + timedelta(minutes=next_in_min)}


def test_plan_follows_the_services_own_next_update_time_when_it_gives_one():
    matches = [m(1, 2, 10, next_in_min=20),     # BSD says next update in 20 min: not due
               m(2, 2, 40, next_in_min=-15),    # its time has passed: due
               m(3, 2, 10),                     # no hint, 2 h interval... (<=3h: 30 min) fetched 10 min ago: not due
               m(4, 2, 45),                     # no hint, 30 min interval, 45 min ago: due
               m(5, 9, None),                   # never fetched: first
               m(6, -1, None)]                  # kicked off: skipped
    assert [x["matchup_id"] for x in bsd_odds.plan_refresh(matches, NOW, requests_available=50)] == [5, 4, 2]


def test_plan_respects_the_budget_and_per_run_limit():
    matches = [m(i, 2, None) for i in range(1, 9)]
    assert len(bsd_odds.plan_refresh(matches, NOW, 3)) == 3 and len(bsd_odds.plan_refresh(matches, NOW, 50, max_n=4)) == 4
    assert bsd_odds.plan_refresh(matches, NOW, 0) == []
    assert [x["matchup_id"] for x in bsd_odds.plan_refresh([m(1, 9, None), m(2, 1, None)], NOW, 5)] == [2, 1]


def test_merge_keeps_the_squad_entry_and_adds_players_only_the_lineups_list_names():
    squad = bsd_news.parse_squad_absences(SQUAD)
    lineup = [{"id": 325, "name": "Virgil van Dijk", "status": "injured", "reason": "something else"},     # same player: the squad entry (with a return date) wins
              {"id": 730, "name": "Richarlison", "status": "injured", "reason": "coach_decision"},
              {"id": None, "name": "No Id Player", "status": "suspended", "reason": "red card"},
              {"id": 9, "name": "Odd Status", "status": "banana", "reason": ""}]
    merged = {a["name"]: a for a in bsd_news.merge_absences(squad, lineup)}
    assert set(merged) == {"Virgil van Dijk", "Giovanni Leoni", "Ryan Gravenberch", "Richarlison", "No Id Player", "Odd Status"}
    assert merged["Virgil van Dijk"]["expected_return"] == date(2026, 12, 23) and merged["Virgil van Dijk"]["availability"] == "doubtful"
    assert merged["Richarlison"]["injury_type"] == "coach_decision" and merged["Richarlison"]["expected_return"] is None
    assert merged["No Id Player"]["player_id"] < 0 and merged["No Id Player"]["availability"] == "suspended"
    assert merged["Odd Status"]["availability"] == "injured"
    again = {a["name"]: a for a in bsd_news.merge_absences([], lineup)}
    assert again["No Id Player"]["player_id"] == merged["No Id Player"]["player_id"]            # the stand-in id is stable across fetches
