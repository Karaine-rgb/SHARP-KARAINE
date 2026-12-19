import httpx
import pytest
from fastapi import HTTPException

from app import af_api, af_client, af_service, api
from app.af_budget import BudgetExceeded, RequestBudget
from app.af_client import AFError, AFNotConfigured, ApiFootballClient
from tests.test_af_budget import FakeStore


def install_client(monkeypatch, key="k", mock=False):
    budget = RequestBudget(90, 6, 100, store=FakeStore())
    client = ApiFootballClient(budget, key, "https://x.test", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})), mock=mock)
    monkeypatch.setattr(af_client, "client", client)
    return client


@pytest.mark.asyncio
async def test_status_reports_the_budget_and_whether_a_key_is_set(monkeypatch):
    install_client(monkeypatch, key="")
    s = await af_api.status()
    assert s["configured"] is False and s["daily_cap"] == 90 and s["remaining"] == 90 and s["paused"] is False
    install_client(monkeypatch, key="abc")
    assert (await af_api.status())["configured"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("exc,code", [
    (AFNotConfigured("no key"), 503),
    (BudgetExceeded("used up"), 429),
    (LookupError("no such match"), 404),
    (AFError("HTTP 500"), 502),
])
async def test_errors_map_to_sensible_http_codes(monkeypatch, exc, code):
    async def boom(*a, **k):
        raise exc

    monkeypatch.setattr(af_service, "auto_link", boom)
    monkeypatch.setattr(af_service, "fetch_results", boom)
    monkeypatch.setattr(af_service, "candidates_for", boom)
    monkeypatch.setattr(af_service, "manual_link", boom)
    for call in (
        lambda: af_api.link_auto(af_api.RoundBody(round_label="R")),
        lambda: af_api.results_fetch(af_api.ResultsBody(round_label="R")),
        lambda: af_api.link_candidates(1),
        lambda: af_api.link_manual(af_api.LinkBody(matchup_id=1, fixture_id=2)),
    ):
        with pytest.raises(HTTPException) as e:
            await call()
        assert e.value.status_code == code


@pytest.mark.asyncio
async def test_unlink_deletes_the_link(monkeypatch):
    seen = []

    async def unlink(mid):
        seen.append(mid)

    monkeypatch.setattr(af_service, "unlink", unlink)
    assert await af_api.link_remove(7) == {"ok": True} and seen == [7]


@pytest.mark.asyncio
async def test_typing_a_score_marks_it_as_manual_and_clearing_removes_the_source(monkeypatch):
    seen = []

    async def execute(query, *params):
        seen.append((" ".join(query.split()), params))

    monkeypatch.setattr(api.db, "execute", execute)
    await api.update_match_result(5, api.MatchResult(home_score=2, away_score=1))
    q, params = seen[0]
    assert "score_source = case when $1::integer is null and $2::integer is null then null else 'manual' end" in q
    assert params == (2, 1, 5)


@pytest.mark.asyncio
async def test_summary_rows_carry_the_link_and_score_source(monkeypatch):
    queries = []

    async def fetch(query, *params):
        queries.append(query)
        if "from matchups m" in query:
            return [{"id": 1, "pinnacle_matchup_id": 9, "home_team": "H", "away_team": "A", "league_name": "L", "start_time": None,
                     "mjp_round_label": "R", "is_monitored": False, "home_score": 1, "away_score": 0, "score_source": "api",
                     "af_fixture_id": 555, "af_status": "FT", "af_link_source": "auto"}]
        return []

    monkeypatch.setattr(api.db, "fetch", fetch)
    rows = await api.matches_summary(round_label="R")
    assert rows[0]["af_fixture_id"] == 555 and rows[0]["score_source"] == "api"
    assert "left join af_fixture_links" in queries[0]


@pytest.mark.asyncio
async def test_status_shows_a_suspension_and_resume_clears_it(monkeypatch):
    client = install_client(monkeypatch)
    client.budget.note_api_error({"access": "Your account is suspended"})
    assert (await af_api.status())["suspended"] is True
    assert await af_api.resume() == {"ok": True}
    assert (await af_api.status())["suspended"] is False
