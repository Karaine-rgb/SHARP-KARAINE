import httpx
import pytest
from fastapi import HTTPException

from app import api, bsd_api, bsd_client, bsd_service
from app.bsd_budget import BudgetExceeded, RequestBudget
from app.bsd_client import BsdClient, BsdError, BsdNotConfigured, BsdPlanError
from tests.test_bsd_budget import FakeStore


def install(monkeypatch, token="t"):
    budget = RequestBudget(5000, 300, 7500, store=FakeStore())
    client = BsdClient(budget, token, "https://x.test", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    monkeypatch.setattr(bsd_client, "client", client)
    return client


@pytest.mark.asyncio
async def test_status_reports_the_budget_and_whether_a_token_is_set(monkeypatch):
    install(monkeypatch, token="")
    s = await bsd_api.status()
    assert s["configured"] is False and s["daily_cap"] == 5000 and s["remaining"] == 5000 and s["paused"] is False and s["suspended"] is False
    install(monkeypatch)
    assert (await bsd_api.status())["configured"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("exc,code", [
    (BsdNotConfigured("no token"), 503), (BudgetExceeded("used up"), 429), (BsdPlanError("needs add-on"), 402),
    (LookupError("no such match"), 404), (BsdError("HTTP 500"), 502)])
async def test_errors_map_to_sensible_http_codes(monkeypatch, exc, code):
    async def boom(*a, **k):
        raise exc

    for name in ("auto_link", "fetch_results", "candidates_for", "manual_link", "refresh_news", "fetch_odds", "refresh_news_round", "fetch_odds_round"):
        monkeypatch.setattr(bsd_service, name, boom)
    for call in (
        lambda: bsd_api.link_auto(bsd_api.RoundBody(round_label="R")), lambda: bsd_api.results_fetch(bsd_api.ResultsBody(round_label="R")),
        lambda: bsd_api.link_candidates(1), lambda: bsd_api.link_manual(bsd_api.LinkBody(matchup_id=1, event_id=2)),
        lambda: bsd_api.news_refresh(bsd_api.MatchBody(matchup_id=1)), lambda: bsd_api.odds_fetch(bsd_api.MatchBody(matchup_id=1)),
        lambda: bsd_api.refresh_round(bsd_api.RoundBody(round_label="R"))):
        with pytest.raises(HTTPException) as e:
            await call()
        assert e.value.status_code == code


@pytest.mark.asyncio
async def test_a_suspension_is_shown_and_resume_clears_it(monkeypatch):
    client = install(monkeypatch)
    client.budget.note_error(403, "Your account has been suspended")
    assert (await bsd_api.status())["suspended"] is True
    assert await bsd_api.resume() == {"ok": True} and (await bsd_api.status())["suspended"] is False


@pytest.mark.asyncio
async def test_unlink_deletes_the_link(monkeypatch):
    seen = []

    async def unlink(mid):
        seen.append(mid)

    monkeypatch.setattr(bsd_service, "unlink", unlink)
    assert await bsd_api.link_remove(7) == {"ok": True} and seen == [7]


@pytest.mark.asyncio
async def test_typing_a_score_marks_it_as_manual(monkeypatch):
    seen = []

    async def execute(query, *params):
        seen.append((" ".join(query.split()), params))

    monkeypatch.setattr(api.db, "execute", execute)
    await api.update_match_result(5, api.MatchResult(home_score=2, away_score=1))
    q, params = seen[0]
    assert "score_source = case when $1::integer is null and $2::integer is null then null else 'manual' end" in q and params == (2, 1, 5)


@pytest.mark.asyncio
async def test_summary_rows_carry_the_bsd_link_and_score_source(monkeypatch):
    queries = []

    async def fetch(query, *params):
        queries.append(query)
        if "from matchups m" in query:
            return [{"id": 1, "pinnacle_matchup_id": 9, "home_team": "H", "away_team": "A", "league_name": "L", "start_time": None, "mjp_round_label": "R",
                     "is_monitored": False, "home_score": 1, "away_score": 0, "score_source": "api", "bsd_event_id": 555, "bsd_status": "finished", "bsd_link_source": "auto"}]
        return []

    monkeypatch.setattr(api.db, "fetch", fetch)
    rows = await api.matches_summary(round_label="R")
    assert rows[0]["bsd_event_id"] == 555 and rows[0]["score_source"] == "api" and "left join bsd_event_links" in queries[0]
