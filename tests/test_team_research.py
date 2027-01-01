import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app import bsd_client, bsd_extra, local_media, match_brief, team_research as tr, web_search
from app.bsd_budget import RequestBudget
from app.bsd_client import BsdClient
from tests.test_bsd_budget import FakeStore
from tests.test_match_brief import fake_pack, tavily

KO = datetime(2026, 12, 19, 17, 30, tzinfo=timezone.utc)


def inc(**kw):
    return kw


RAW = {"incidents": [
    inc(type="goal", minute=12, is_home=True, player="Scorer A", goal_type="regular", home_score=1, away_score=0),
    inc(type="card", minute=40, is_home=False, player="Defender B", card_type="red", reason="Foul"),
    inc(type="varDecision", minute=41, is_home=False, player="Defender B", decision="cardUpgrade", confirmed=False),
    inc(type="goal", minute=55, is_home=False, player="Defender C", goal_type="ownGoal", home_score=2, away_score=0),     # an away player's own goal: home benefits
    inc(type="penalty_missed", minute=60, is_home=False, player="Taker D", reason="saved"),
    inc(type="goal", minute=70, added_time=2, is_home=False, player="Scorer E", goal_type="penalty", home_score=2, away_score=1),
    inc(type="card", minute=80, is_home=True, player="Mid F", card_type="yellow", reason="Foul"),
    inc(type="card", minute=85, is_home=True, player="Mid G", card_type="yellowRed", reason="Argument"),
    inc(type="substitution", minute=60, is_home=True), inc(type="period", minute=90, text="FT")]}


def test_incidents_credit_goals_to_the_side_that_benefited():
    comp = tr.compact_incidents(RAW)
    assert [(g["m"], g["a"], g["home"], g["k"]) for g in comp["goals"]] == [(12, 0, True, ""), (55, 0, True, "og"), (70, 2, False, "pen")]
    assert comp["score"] == [2, 1] and len(comp["cards"]) == 3 and comp["missed"][0]["home"] is False and comp["var"][0]["d"] == "cardUpgrade"
    home, away = tr.team_view(comp, True), tr.team_view(comp, False)
    assert [g["m"] for g in home["for"]] == [12, 55] and [(g["m"], g["a"]) for g in home["against"]] == [(70, 2)] and home["first_goal"] == "for" and away["first_goal"] == "against"
    assert [c["m"] for c in home["reds_own"]] == [85] and [c["m"] for c in home["reds_opp"]] == [40] and home["yellows_own"] == 1
    assert len(home["pens_against"]) == 1 and len(away["pens_for"]) == 1 and len(home["missed_opp"]) == 1 and len(away["missed_own"]) == 1
    assert home["var"] == [{"m": 41, "a": 0, "d": "cardUpgrade", "ours": False, "ok": False}] and away["var"][0]["ours"] is True


def test_incidents_given_newest_first_are_read_in_playing_order():
    """BSD returns incidents newest first (a real 3-0 defeat read as '2 scored, 1 conceded' before this was handled)."""
    incs = [inc(type="period", minute=90, text="FT"),
            inc(type="goal", minute=90, added_time=5, is_home=False, player="C", goal_type="regular", home_score=0, away_score=3),
            inc(type="goal", minute=70, is_home=False, player="B", goal_type="regular", home_score=0, away_score=2),
            inc(type="card", minute=60, is_home=True, player="R", card_type="red", reason="Foul"),
            inc(type="goal", minute=17, is_home=False, player="A", goal_type="regular", home_score=0, away_score=1)]
    comp = tr.compact_incidents({"incidents": incs})
    assert [(g["m"], g["home"]) for g in comp["goals"]] == [(17, False), (70, False), (90, False)] and comp["score"] == [0, 3]
    home = tr.team_view(comp, True)
    assert home["for"] == [] and len(home["against"]) == 3 and home["first_goal"] == "against" and [c["m"] for c in home["reds_own"]] == [60]
    away = tr.team_view(comp, False)
    assert len(away["for"]) == 3 and away["first_goal"] == "for"
    line = tr.describe({"date": "2026-12-05", "opponent": "Chelsea", "home": True, "result": "L", "score": "0-3", "competition": "league", "round": None, "opp_rank": 6, "opp_of": 20, "tier": "weaker", "detail": home})
    assert "scored none; conceded 17', 70', 90+5'; conceded first; own red card 60'" in line


def test_tiers_and_ordinals():
    assert tr.tier(1900, 1980) == "stronger" and tr.tier(1900, 1830) == "weaker" and tr.tier(1900, 1930) == "similar" and tr.tier(None, 1900) is None
    assert [tr._ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22)] == ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd"]


def fx(i, date, home_id, home, away_id, away, hs, as_, league=1, rnd=None, status="finished"):
    return {"id": i, "event_date": f"{date}T15:00:00+00:00", "home_team_id": home_id, "home_team": home, "away_team_id": away_id, "away_team": away,
            "home_score": hs, "away_score": as_, "league_id": league, "round_name": rnd, "status": status}


GAMES = [fx(1, "2026-11-20", 11, "Home FC", 50, "Weak Town", 3, 0), fx(2, "2026-11-27", 51, "Strong United", 11, "Home FC", 2, 1), fx(3, "2026-12-02", 11, "Home FC", 52, "Mid Rovers", 1, 1),
         fx(4, "2026-12-09", 53, "Euro Giants", 11, "Home FC", 1, 0, league=7), fx(5, "2026-12-12", 11, "Home FC", 50, "Weak Town", 2, 1),
         fx(6, "2026-12-16", 11, "Home FC", 54, "Cup Side", 4, 2, league=40, rnd="Quarterfinals"), fx(7, "2026-12-26", 55, "Later FC", 11, "Home FC", None, None, status="notstarted"),
         fx(8, "2026-12-19", 11, "Home FC", 12, "Away FC", None, None, status="finished")]
RATINGS = {50: {"rank_in_league": 19, "league_teams": 20, "global_rating": 1700.0}, 51: {"rank_in_league": 2, "league_teams": 20, "global_rating": 1990.0},
           52: {"rank_in_league": 10, "league_teams": 20, "global_rating": 1860.0}, 53: {"rank_in_league": None, "league_teams": None, "global_rating": 2000.0},
           54: {"rank_in_league": None, "league_teams": None, "global_rating": 1650.0}}


def test_form_entries_describe_how_each_game_went():
    done = tr.finished_before(GAMES, 11, KO)
    assert [g["id"] for g in done] == [1, 2, 3, 4, 5, 6]                       # not the unplayed ones, not the match itself
    comp = tr.compact_incidents(RAW)
    e = tr.form_entry(done[-1], 11, comp, RATINGS, 1860.0, 1, {40: "League Cup"})
    assert (e["result"], e["score"], e["home"], e["competition"], e["round"], e["tier"], e["opp_rank"]) == ("W", "4-2", True, "League Cup", "Quarterfinals", "weaker", None)
    e1 = tr.form_entry(done[0], 11, None, RATINGS, 1860.0, 1, {})
    assert (e1["opp_rank"], e1["opp_of"], e1["tier"]) == (19, 20, "weaker") and e1["detail"] is None
    line = tr.describe({**tr.form_entry(done[4], 11, comp, RATINGS, 1860.0, 1, {}), "date": "2026-12-12"})
    assert line.startswith("2026-12-12 Weak Town (H) W 2-1 [opponent 19th of 20, weaker]: scored 12', 55'(og); conceded 70+2'(pen)")
    assert "scored first" in line and "own red card 85'" in line and "opponent red card 40'" in line and "1 penalty scored against" in line
    assert "1 opponent penalty missed" in line and "VAR: card upgraded 41' (their player involved, overturned)" in line
    assert "[League Cup, Quarterfinals; opponent weaker]" in tr.describe(e)
    assert tr.describe(e1).endswith("[opponent 19th of 20, weaker]")


def test_form_summary_splits_results_by_opposition_strength():
    done = tr.finished_before(GAMES, 11, KO)
    entries = [tr.form_entry(g, 11, None, RATINGS, 1860.0, 1, {}) for g in done[-5:]]
    assert tr.form_summary(entries) == "LDLWW (vs stronger: LL; vs similar: D; vs weaker: WW)"
    assert tr.form_summary([]) == ""


SQUAD = {"players": [{"player": {"id": 1, "name": "Star Forward"}, "matches": 15, "minutes": 1300, "goals": 9, "goal_assist": 4, "avg_rating": 7.6, "penalty_won": 2},
                     {"player": {"id": 2, "name": "Solid Back"}, "matches": 15, "minutes": 1350, "goals": 0, "goal_assist": 1, "avg_rating": 7.1},
                     {"player": {"id": 3, "name": "Fringe Guy"}, "matches": 4, "minutes": 120, "goals": 0, "goal_assist": 0, "avg_rating": 6.4},
                     {"player": {"id": 4, "name": "Other Mid"}, "matches": 14, "minutes": 1100, "goals": 2, "goal_assist": 5, "avg_rating": 7.3},
                     {"player": {"name": "no id"}, "matches": 3}]}


def test_absentees_are_ranked_by_how_key_they_have_been():
    squad = tr.squad_compact(SQUAD)
    assert len(squad) == 4 and squad[0]["goals"] == 9 and squad[0]["assists"] == 4
    rows = tr.absentee_rows([{"player_id": 3, "name": "Fringe Guy", "availability": "injured", "injury_type": "Knee"},
                             {"player_id": 1, "name": "Star Forward", "availability": "doubtful", "injury_type": "Calf", "expected_return": "2027-01-02"},
                             {"player_id": None, "name": "solid back", "availability": "suspended", "injury_type": "5 yellow cards"},
                             {"player_id": 99, "name": "Unknown Kid", "availability": "injured", "injury_type": ""}], squad)
    assert [r["name"] for r in rows] == ["Star Forward", "solid back", "Fringe Guy", "Unknown Kid"]
    star = rows[0]
    assert star["team_apps"] == 15 and star["minutes_share"] == pytest.approx(1300 / 1350) and star["ga_share"] == pytest.approx(13 / 21) and star["rating_rank"] == 1 and star["regulars"] == 3
    assert tr.describe_absentee(star) == ("Star Forward (doubtful, Calf, back about 2027-01-02): played in 15 of 15 games, 1,300 min (96% of the team's minutes); "
                                          "9 goals + 4 assists (62% of the team's); average match rating 7.60 (1st highest of the 3 regulars)")
    assert "no season stats found" in tr.describe_absentee(rows[-1]) and tr.absentee_rows([{"name": "x"}], []) == []


def test_local_media_country_language_and_guide():
    assert local_media.country_of("England - Premier League") == "england" and local_media.country_of("USA - MLS") == "usa" and local_media.country_of("Atlantis - X") is None
    m = local_media.media_for("Spain - La Liga")
    assert (m["tavily"], m["lang"], m["language"]) == ("spain", "es", "Spanish") and "marca.com" in m["outlets"]
    q = local_media.local_queries("Sevilla", m)
    assert q["local"].startswith("Sevilla bajas lesionados") and "Sevilla team news" in q["english"] and local_media.local_queries("Arsenal", local_media.media_for("England - PL"))["local"] is None
    g = local_media.prompt_guide("Italy - Serie A", "Roma", "Juventus")
    assert "Both clubs are in Italy" in g and "gazzetta.it" in g and "Italian-language" in g and "formazioni probabili" in g and "outlet and date" in g
    assert "its own country's national media" in local_media.prompt_guide("Atlantis - X", "A", "B")
    assert all(v["tavily"] in {"united kingdom", "united states"} or v["tavily"] == k for k, v in local_media.COUNTRIES.items() if k not in ("england", "scotland", "usa"))


@pytest.mark.asyncio
async def test_tavily_country_and_language_boost_force_the_general_topic():
    seen = {}

    def handler(req):
        seen["b"] = json.loads(req.content)
        return httpx.Response(200, json={"results": []})
    c, _ = tavily(handler)
    await c.search("Sevilla bajas", topic="news", time_range="week", country="spain", language="es")
    assert seen["b"]["topic"] == "general" and seen["b"]["country"] == "spain" and seen["b"]["language"] == "es" and "exclude_domains" in seen["b"]
    await c.search("q", include_domains=["marca.com"])
    assert seen["b"]["include_domains"] == ["marca.com"] and "country" not in seen["b"] and "exclude_domains" not in seen["b"]


# ----------------------------------------------------------------------------------------------- the facts text
def research_pack():
    done = tr.finished_before(GAMES, 11, KO)
    comp = tr.compact_incidents(RAW)
    ent = lambda part: [tr.form_entry(g, 11, comp, RATINGS, 1860.0, 1, {40: "League Cup"}) for g in part]
    away_done = [fx(20, "2026-12-14", 53, "Hull", 12, "Away FC", 2, 0)]
    away = [tr.form_entry(g, 12, None, RATINGS, 1800.0, 1, {}) for g in away_done]
    pack = fake_pack()
    pack["context"]["research"] = {"form": {"home": {"overall": ent(done[-5:]), "venue": ent([g for g in done if g["home_team_id"] == 11][-5:])}, "away": {"overall": away, "venue": away}},
                                   "squads": {"home": tr.squad_compact(SQUAD), "away": []}}
    pack["news"]["absences"]["home"] = [{"player_id": 1, "name": "Star Forward", "availability": "doubtful", "injury_type": "Calf", "expected_return": None}]
    return pack


def test_how_each_game_was_decided_and_the_run_counted_up():
    g = lambda m, a=0, k="": {"m": m, "a": a, "p": "x", "k": k}
    def e(score, res, gf, ga, first, **kw):
        d = {"for": gf, "against": ga, "first_goal": first, "reds_own": [], "reds_opp": [], "yellows_own": 0, "yellows_opp": 0, "pens_for": [], "pens_against": [], "missed_own": [], "missed_opp": [], "var": [], **kw}
        return {"date": "2026-12-01", "opponent": "Hull", "home": True, "result": res, "score": score, "competition": "league", "round": None, "opp_rank": 18, "opp_of": 20, "tier": "weaker", "detail": d}
    late = e("2-1", "W", [g(50), g(90, 4)], [g(10)], "against", pens_for=[g(90, 4, "pen")])
    easy = e("3-0", "W", [g(5), g(20), g(70)], [], "for")
    pegged = e("1-1", "D", [g(30)], [g(88)], "for", reds_own=[g(60)])
    lost = e("0-1", "L", [], [g(75)], "against")
    assert tr.how_decided(late) == ["came from behind", "one-goal win, winning goal 90+4'", "a penalty scored"]
    assert tr.how_decided(easy) == ["scored first", "won by 3, winning goal 5'"]
    assert tr.how_decided(pegged) == ["pegged back 88'", "own red card 60'"] and tr.how_decided(lost) == ["conceded first", "one-goal defeat, decisive goal 75'"]
    broken = e("2-0", "W", [g(5)], [], "for")
    assert tr.how_decided(broken) == []                                       # the goal list does not add up to the score: say nothing rather than something wrong
    text = tr.form_pattern([late, easy, pegged, lost, broken])
    for needle in ("3 won, 1 drawn, 1 lost", "goals 8-3", "clean sheets 2", "failed to score in 1", "1 of 3 wins by one goal", "1 of 1 defeat by one goal", "scored first in 2 of 4 games with details",
                   "1 won with a goal in the 80th minute or later", "took something after conceding first in 1", "a red card or penalty in 2"):
        assert needle in text, (needle, text)
    assert tr.game_line(late) == "**Won 2-1** v Hull (home, 2026-12-01) · opponent 18th of 20, weaker team by rating · came from behind; one-goal win, winning goal 90+4'; a penalty scored"
    assert tr.form_pattern([]) == "" and tr.points([late, pegged, lost]) == 4


def test_the_facts_carry_the_detailed_form_and_the_absentee_importance():
    t = match_brief.render_facts(research_pack())
    assert "FORM Liverpool, last 5 in all competitions, oldest first: LDLWW" in t and "HOME FORM Liverpool, last 4 home games" in t and "AWAY FORM Tottenham, last 1 away games" in t
    assert "Star Forward (doubtful, Calf): played in 15 of 15 games" in t and "OUT/DOUBTFUL for Tottenham: nobody listed" in t
    short = match_brief.render_facts(research_pack(), compact=True)
    assert "FORM Liverpool, last 5 in all competitions" in short and "  Won " not in short and "  Won " in t and len(short) < len(t)
    pack = research_pack()
    pack["context"]["research"] = None
    assert "FORM Liverpool: WDLLW" in match_brief.render_facts(pack)             # without per-game research the short form summary stays


def test_the_form_section_lists_every_game_newest_first_and_is_built_by_code():
    t = match_brief.form_section(research_pack())
    assert t.startswith("### Form, game by game") and "not written by the AI" in t
    assert "#### Liverpool: last 5 games, all competitions" in t and "#### Liverpool: last 4 home games" in t and "#### Tottenham: last 1 away games" in t
    first = t.split("#### Liverpool: last 5 games, all competitions")[1].split("\n- ")[1]
    assert first.startswith("**Won 4-2** v Cup Side (home, 2026-12-16, League Cup Quarterfinals)")
    assert match_brief.form_section(fake_pack()) == ""


def test_the_gemini_prompt_asks_for_both_teams_news_form_and_a_verdict():
    pack = research_pack()
    pack["match"] = {**pack["match"], "league": "Spain - La Liga"}
    g = match_brief.gemini_prompt(match_brief.render_facts(pack), match_brief.media_guide(pack))
    for needle in ("Both clubs are in Spain", "Spanish-language national and local media", "marca.com", "TEAM NEWS, as accurate and recent as you can make it", "the last 5 at home for the home side or away for the visitors",
                   "how they won", "helped by a penalty or red card", "HOW KEY each absentee is", "MOTIVATION AND ROTATION", "VERDICT"):
        assert needle in g, needle
    r = match_brief.round_prompt(["a", "b"], "R1")
    assert "own country's national and local media in the local language" in r and "how the last five games were won or lost" in r


def test_the_final_prompt_keeps_the_notes_even_with_long_facts():
    docs = [{"n": 1, "title": "t", "url": "https://x.test/1", "published": "2026-12-18", "content": "c"}]
    out = match_brief.synth_message("F" * 12000, "N" * 5000, docs, [], 14000)
    assert len(out) <= 14000 and "NOTES FROM ARTICLES:\n" + "N" * match_brief.NOTES_CAP in out and "SOURCES:" in out
    out2 = match_brief.synth_message("short facts", "short notes", docs, [], 14000)
    assert "short facts" in out2 and "short notes" in out2


# ----------------------------------------------------------------------------------------------- fetching the research
class Served:
    def __init__(self, fail=()):
        self.calls, self.fail = [], fail

    def handler(self, request):
        path = request.url.path.strip("/").replace("api/v2/", "")
        q = dict(request.url.params)
        self.calls.append(path + ("?" + "&".join(f"{k}={v}" for k, v in sorted(q.items())) if q else ""))
        if any(f in path for f in self.fail):
            return httpx.Response(500, json={"detail": "boom"})
        if path == "events/5":
            return httpx.Response(200, json={"id": 5, "league_id": 1, "season_id": 1058, "home_team_id": 11, "away_team_id": 12})
        if path == "teams/11/fixtures":
            return httpx.Response(200, json={"count": len(GAMES), "results": GAMES})
        if path == "teams/12/fixtures":
            return httpx.Response(200, json={"count": 1, "results": [fx(20, "2026-12-14", 53, "Hull", 12, "Away FC", 2, 0)]})
        if path.startswith("events/") and path.endswith("/incidents"):
            return httpx.Response(200, json=RAW)
        if path == "ratings":
            if q.get("league_id"):
                return httpx.Response(200, json={"results": [{"team": {"id": t}, **v, "rating": 0.1} for t, v in RATINGS.items() if t in (50, 51, 52)] +
                                                              [{"team": {"id": 11}, "rank_in_league": 4, "league_teams": 20, "global_rating": 1860.0}, {"team": {"id": 12}, "rank_in_league": 12, "league_teams": 20, "global_rating": 1800.0}]})
            t = int(q["team_id"])
            return httpx.Response(200, json={"results": [{"team": {"id": t}, **RATINGS[t]}]} if t in RATINGS else {"results": []})
        if path.startswith("teams/") and path.endswith("/player-stats"):
            return httpx.Response(200, json=SQUAD if path.startswith("teams/11") else {"players": []})
        if path.startswith("leagues/"):
            lid = int(path.split("/")[1])
            return httpx.Response(200, json={"id": lid, "name": {7: "Champions League", 40: "League Cup"}.get(lid, "Other")})
        return httpx.Response(404, json={"detail": "?"})


class FakeDB:
    def __init__(self, cached=None):
        self.cached, self.executed = cached or {}, []

    async def fetchrow(self, query, *p):
        return {"event_id": 5, "home_team_id": 11, "away_team_id": 12, "start_time": KO}

    async def fetch(self, query, *p):
        return [{"event_id": e, "data": json.dumps(d)} for e, d in self.cached.items() if e in p[0]]

    async def execute(self, query, *p):
        self.executed.append((" ".join(query.split()), p))


@pytest.fixture
def setup(monkeypatch):
    def build(db=None, fail=()):
        served = Served(fail)
        budget = RequestBudget(5000, 100000, 7500, store=FakeStore())
        client = BsdClient(budget, "tok", "https://bsd.test/api/v2", transport=httpx.MockTransport(served.handler))
        monkeypatch.setattr(bsd_client, "client", client)
        fake = db or FakeDB()
        monkeypatch.setattr(bsd_extra, "db", fake)
        bsd_extra._rating_cache.clear(); bsd_extra._league_rating_at.clear(); bsd_extra._league_names.clear()
        return served, fake
    return build


@pytest.mark.asyncio
async def test_fetch_research_builds_the_form_and_squads_and_caches_incidents(setup):
    served, db = setup()
    out = await bsd_extra.fetch_research(1)
    res = out["research"]
    home = res["form"]["home"]
    assert [e["opponent"] for e in home["overall"]] == ["Strong United", "Mid Rovers", "Euro Giants", "Weak Town", "Cup Side"]       # the last five finished games
    assert [e["opponent"] for e in home["venue"]] == ["Weak Town", "Mid Rovers", "Weak Town", "Cup Side"] and all(e["home"] for e in home["venue"])   # only four home games exist
    away = res["form"]["away"]
    assert [e["opponent"] for e in away["overall"]] == ["Hull"] and [e["opponent"] for e in away["venue"]] == ["Hull"] and away["venue"][0]["home"] is False   # the visitors' one game was away at Hull
    cup = [e for e in home["overall"] if e["opponent"] == "Cup Side"][0]
    assert cup["competition"] == "League Cup" and cup["tier"] == "weaker" and cup["detail"]["first_goal"] in ("for", "against") and cup["opp_rank"] is None
    euro = [e for e in home["overall"] if e["opponent"] == "Euro Giants"][0]
    assert euro["tier"] == "stronger" and euro["opp_rank"] is None and euro["competition"] == "Champions League"
    weak = [e for e in home["overall"] if e["opponent"] == "Weak Town"][0]
    assert (weak["opp_rank"], weak["opp_of"], weak["tier"]) == (19, 20, "weaker")
    assert res["squads"]["home"][0]["name"] == "Star Forward" and res["squads"]["away"] == []
    inserted = sorted(p[0] for q, p in db.executed if q.startswith("insert into bsd_incidents"))
    assert inserted == [1, 2, 3, 4, 5, 6, 20]                                                       # every game that appears in a form list, once
    assert "ratings?league_id=1&limit=100" in served.calls and "ratings?limit=100&team_id=53" in served.calls and "ratings?limit=100&team_id=54" in served.calls
    assert not any("team_id=50" in c or "team_id=51" in c for c in served.calls)                    # same-league opponents come from the one league list
    assert sum(1 for q, _ in db.executed if "insert into bsd_context" in q) == 1
    # second call: the incident lists come from the cache table, so they are not read again
    cached = {p[0]: json.loads(p[1]) for q, p in db.executed if q.startswith("insert into bsd_incidents")}
    served2, db2 = setup(FakeDB(cached))
    await bsd_extra.fetch_research(1)
    assert not any(c.endswith("/incidents") for c in served2.calls)


@pytest.mark.asyncio
async def test_partial_bsd_failures_leave_empty_parts_not_an_error(setup):
    served, db = setup(fail=("player-stats", "/incidents", "teams/12/fixtures"))
    res = (await bsd_extra.fetch_research(1))["research"]
    assert res["squads"] == {"home": [], "away": []} and res["form"]["away"]["overall"] == []
    assert len(res["form"]["home"]["overall"]) == 5 and all(e["detail"] is None for e in res["form"]["home"]["overall"])   # the games are listed even without their incident lists


@pytest.mark.asyncio
async def test_the_event_itself_failing_is_reported(setup):
    served, db = setup(fail=("events/5",))
    with pytest.raises(bsd_client.BsdError):
        await bsd_extra.fetch_research(1)                                    # fetch_context catches this and carries on without research


def test_season_stats_the_tool_never_supplied_are_flagged():
    facts = match_brief.render_facts(research_pack())
    ok = "Star Forward played 1,300 min with an average match rating 7.60 this season."
    assert match_brief.unsupported_stats(ok, facts) == []
    invented = "Unai Egiluz - 2025-26: 1 200 min, 0 goals, rating 6.5. Aymeric Laporte 2 100 min, rating of 7.2."
    assert match_brief.unsupported_stats(invented, facts) == ["1 200 min", "2 100 min", "rating 6.5", "rating 7.2"]
    assert match_brief.unsupported_stats("He has played 15 min of the second half and is 90 min fit.", facts) == []          # short numbers are not season totals


def test_the_final_prompt_says_when_there_are_no_absentee_stats():
    docs = [{"n": 1, "title": "t", "url": "https://x.test/1", "published": "2026-12-18", "content": "c"}]
    plain = match_brief.synth_message(match_brief.render_facts(fake_pack()), "notes", docs, [], 14000)
    assert "contain NO season statistics for any absentee" in plain and "no season stats available" in plain
    rich = match_brief.synth_message(match_brief.render_facts(research_pack()), "notes", docs, [], 14000)
    assert "contain NO season statistics" not in rich and "most important first" in rich
    assert "ONLY be copied from the FACTS lines under OUT/DOUBTFUL" in match_brief.SYNTH_SYSTEM and "unless the FACTS say 'local derby'" in match_brief.SYNTH_SYSTEM


# ----------------------------------------------------------------------------------------------- the verdict
def test_the_verdict_prompt_has_the_requested_structure():
    s = match_brief.SYNTH_SYSTEM
    for needle in ("ONLY three things: team news, performances and form", "NEVER mention odds, prices, probabilities, handicaps or markets, and name the bookie, betting or jackpots ONLY in the part about the bookie", "**Verdict**", "Do not force doubt",
                   "**Why the bookie may see a tough bet: FACTOR**", "nobody outside knows the bookie's reasons", "**Why it is hard to call**", "**What still leaves it open**", "**Team news: HOME TEAM NAME**", "**Team news: AWAY TEAM NAME**", "(confirmed), (reported), (sources disagree) or (BSD list only)",
                   "**How they are playing**", "**Still unknown**", "No pick", "finish every section"):
        assert needle in s, needle
    assert "VERDICT" in match_brief.TASK and "last 5 at home" in match_brief.TASK
