import pytest

from app import api, pinnacle_leagues as pl
from app.pinnacle_client import ArcadiaClient


def test_the_built_in_list_is_clean_and_has_the_leagues_already_in_use():
    ids = [i for i, _ in pl.SOCCER_LEAGUES]
    assert len(ids) == len(set(ids)) == 73 and all(isinstance(i, int) and i > 0 for i in ids)
    names = dict(pl.SOCCER_LEAGUES)
    assert (names[1980], names[2196], names[1842], names[2436], names[2036]) == (
        "England - Premier League", "Spain - La Liga", "Germany - Bundesliga", "Italy - Serie A", "France - Ligue 1")
    assert names[2627] == "UEFA - Champions League" and all(pl.is_real_league(n) for n in names.values())


def test_special_market_entries_are_not_leagues():
    for n in ("Brazil - Paulista Corners", "Slovakia - Super Liga Bookings", "England - Premier League Cards", "Spain - La Liga Specials"):
        assert not pl.is_real_league(n), n
    for n in ("England - Premier League", "Argentina - Primera B Nacional", "Women - Cardiff Cup", "Italy - Serie A"):
        assert pl.is_real_league(n), n


class FakeDB:
    def __init__(self, saved=(), settings=None):
        self.saved, self.settings, self.inserted = set(saved), settings if settings is not None else {}, []

    async def fetch(self, query, *p):
        return [{"league_id": i} for i in sorted(self.saved)]

    async def executemany(self, query, rows):
        assert "on conflict (league_id) do nothing" in query
        self.inserted.extend(rows)
        self.saved.update(i for i, _ in rows)


@pytest.fixture
def fake(monkeypatch):
    db = FakeDB(saved=[1980])
    monkeypatch.setattr(pl, "db", db)

    async def get(key, default=None):
        return db.settings.get(key, default)

    async def put(key, value):
        db.settings[key] = value
    monkeypatch.setattr(pl.settings_store, "get_setting", get)
    monkeypatch.setattr(pl.settings_store, "set_setting", put)
    return db


@pytest.mark.asyncio
async def test_only_leagues_not_already_saved_are_added(fake):
    out = await pl.add_missing([(1980, "England - Premier League"), (1977, "England - Championship"), (5, "Brazil - Paulista Corners"), (2196, "Spain - La Liga")])
    assert [r["league_id"] for r in out["added"]] == [1977, 2196] and out["already_saved"] == 1 and out["skipped_special"] == 1
    assert fake.inserted == [(1977, "England - Championship"), (2196, "Spain - La Liga")]          # the existing league is neither re-inserted nor renamed
    again = await pl.add_missing([(1977, "England - Championship")])
    assert again["added"] == [] and again["already_saved"] == 1 and len(fake.inserted) == 2


@pytest.mark.asyncio
async def test_the_built_in_list_is_saved_once_and_deleted_leagues_stay_deleted(fake):
    await pl.seed_once()
    assert len(fake.saved) == 73 and fake.settings[pl.SEED_FLAG] == "1" and len(fake.inserted) == 72      # 1980 was already there
    fake.saved.discard(1977)                                                                               # the user removes a league ...
    await pl.seed_once()                                                                                   # ... and the next start does not bring it back
    assert 1977 not in fake.saved and len(fake.inserted) == 72


@pytest.mark.asyncio
async def test_a_failing_seed_never_stops_the_app(monkeypatch):
    class Broken:
        async def fetch(self, *a):
            raise RuntimeError("no such table: saved_leagues")
    monkeypatch.setattr(pl, "db", Broken())

    async def get(key, default=None):
        return None
    monkeypatch.setattr(pl.settings_store, "get_setting", get)
    await pl.seed_once()                                                                                    # logged, not raised


@pytest.mark.asyncio
async def test_the_client_returns_only_usable_league_rows(monkeypatch):
    client = ArcadiaClient(api_key="t")
    seen = {}

    async def fake_get(path, params=None, max_retries=4):
        seen["call"] = (path, params)
        return [{"id": 1980, "name": "England - Premier League", "matchupCount": 22}, {"id": None, "name": "x"}, {"id": 5, "name": ""}, {"id": 7, "name": "Spain - La Liga"}]
    monkeypatch.setattr(client, "_get", fake_get)
    out = await client.get_soccer_leagues()
    await client.aclose()
    assert seen["call"] == ("/sports/29/leagues", {"all": "false"}) and [x["id"] for x in out] == [1980, 7]


@pytest.mark.asyncio
async def test_the_import_endpoint_saves_what_is_missing(monkeypatch, fake):
    class FakeClient:
        def __init__(self, api_key=None):
            pass

        async def get_soccer_leagues(self):
            return [{"id": 1980, "name": "England - Premier League"}, {"id": 1977, "name": "England - Championship"}, {"id": 9, "name": "Slovakia - Super Liga Bookings"}]

        async def aclose(self):
            pass

    async def key():
        return "k"
    monkeypatch.setattr(api, "ArcadiaClient", FakeClient)
    monkeypatch.setattr(api, "get_arcadia_api_key", key)
    out = await api.import_pinnacle_leagues()
    assert out["fetched"] == 3 and [r["league_id"] for r in out["added"]] == [1977] and out["already_saved"] == 1 and out["skipped_special"] == 1

    class Failing(FakeClient):
        async def get_soccer_leagues(self):
            raise api.ArcadiaError("blocked")
    monkeypatch.setattr(api, "ArcadiaClient", Failing)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        await api.import_pinnacle_leagues()
    assert e.value.status_code == 502
