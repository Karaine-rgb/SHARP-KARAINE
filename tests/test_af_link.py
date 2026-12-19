from datetime import datetime, timedelta, timezone

import pytest

from app import af_link
from app.af_fixtures import parse_fixture

KO = datetime(2026, 12, 19, 15, 0, tzinfo=timezone.utc)


def fx(fid, home, away, kickoff=KO, country="Germany", league="Bundesliga", status="NS"):
    return parse_fixture({
        "fixture": {"id": fid, "date": kickoff.isoformat(), "status": {"short": status}},
        "league": {"name": league, "country": country},
        "teams": {"home": {"name": home}, "away": {"name": away}},
        "goals": {"home": None, "away": None}, "score": {"fulltime": {"home": None, "away": None}},
    })


@pytest.mark.parametrize("a,b", [
    ("Panathinaikos FC", "Panathinaikos"),
    ("FC Koln", "1. FC Köln"),
    ("Brøndby IF", "Brondby"),
    ("Bohemians Praha 1905", "Bohemians 1905"),
    ("Paris Saint Germain", "Paris Saint-Germain"),
    ("Union Berlin", "1. FC Union Berlin"),
    ("Club Atlético Unión de Santa Fe", "Union de Santa Fe"),
    ("Man Utd", "Manchester United"),
])
def test_same_club_different_spelling_scores_high(a, b):
    assert af_link.name_score(a, b) >= 0.8


@pytest.mark.parametrize("a,b", [
    ("Real Madrid", "Real Sociedad"),
    ("Bayern Munich", "Borussia Dortmund"),
    ("Sevilla FC", "Real Betis"),
    ("Barcelona", "Barcelona B"),
])
def test_different_clubs_score_low(a, b):
    assert af_link.name_score(a, b) < 0.8


def test_normalize_strips_accents_punctuation_and_filler_words():
    assert af_link.normalize("1. FC Köln") == ("koln",)
    assert af_link.normalize("Club Atlético Unión") == ("atletico", "union")
    assert af_link.normalize("") == ()


def test_clear_match_is_linked_automatically():
    fixtures = [fx(1, "Union Berlin", "FC Koln"), fx(2, "Bayern Munich", "Mainz")]
    cands = af_link.rank_candidates("Union Berlin", "FC Koln", KO, "Germany", fixtures)
    verdict, best = af_link.decide(cands)
    assert verdict == "auto" and best["fixture"]["id"] == 1


def test_a_kickoff_far_away_is_not_a_candidate():
    cands = af_link.rank_candidates("Union Berlin", "FC Koln", KO, None, [fx(1, "Union Berlin", "FC Koln", KO + timedelta(hours=5))])
    assert cands == []
    assert af_link.decide(cands) == ("manual", None)
    wide = af_link.rank_candidates("Union Berlin", "FC Koln", KO, None, [fx(1, "Union Berlin", "FC Koln", KO + timedelta(hours=5))], max_gap_h=24)
    assert len(wide) == 1


def test_two_equally_good_fixtures_need_a_person():
    # the same pairing listed twice within the window (e.g. a rescheduled duplicate)
    fixtures = [fx(1, "Union Berlin", "FC Koln"), fx(2, "Union Berlin", "FC Koln", KO + timedelta(hours=1))]
    verdict, best = af_link.decide(af_link.rank_candidates("Union Berlin", "FC Koln", KO, None, fixtures))
    assert verdict == "manual"


def test_the_reserve_team_fixture_is_not_mistaken_for_the_first_team():
    fixtures = [fx(1, "Union Berlin II", "FC Koln II"), fx(2, "Union Berlin", "FC Koln")]
    verdict, best = af_link.decide(af_link.rank_candidates("Union Berlin", "FC Koln", KO, None, fixtures))
    assert verdict == "auto" and best["fixture"]["id"] == 2


def test_home_and_away_swapped_is_never_linked_automatically():
    cands = af_link.rank_candidates("Union Berlin", "FC Koln", KO, None, [fx(1, "FC Koln", "Union Berlin")])
    verdict, best = af_link.decide(cands)
    assert best["swapped"] is True and verdict == "manual"


def test_weak_names_are_not_auto_linked():
    verdict, _ = af_link.decide(af_link.rank_candidates("Sevilla FC", "Real Madrid", KO, None, [fx(1, "Real Betis", "Real Sociedad")]))
    assert verdict == "manual"
