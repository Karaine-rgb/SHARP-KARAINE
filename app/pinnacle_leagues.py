"""Pinnacle's soccer leagues, as ids the tool can poll.

Pinnacle's league ids are not shown anywhere in its website; this list is what its guest API returned (GET /sports/29/leagues?all=false: the leagues
that had matches posted) on 2026-12-22. It is saved into `saved_leagues` once, at the first start after this was added (leagues you delete afterwards stay
deleted), and the Discovery panel's "Add all Pinnacle leagues" button reads the current list from Pinnacle and saves whatever is missing.
Special-market "leagues" (Corners, Bookings, ...) are never added."""
from __future__ import annotations

import logging
import re

from app import db, settings_store

logger = logging.getLogger("pinnacle_leagues")

SEED_FLAG = "saved_leagues_seeded_v1"
SPECIAL_MARKET = re.compile(r"\b(corners|bookings|cards|specials?|offsides?|throw[- ]?ins?|fouls?)\b\s*$", re.I)

SOCCER_LEAGUES: list[tuple[int, str]] = [
    (8667, 'Algeria - Ligue 1'),
    (280697, 'Algeria - U20 League'),
    (1766, 'Australia - A League'),
    (10030, 'Australia - A League Women'),
    (1792, 'Austria - Bundesliga'),
    (7167, 'Azerbaijan - Premier League'),
    (1817, 'Belgium - Pro League'),
    (9885, 'Egypt - Premier League'),
    (1977, 'England - Championship'),
    (1982, 'England - EFL Cup'),
    (197559, 'England - EFL Trophy'),
    (1979, 'England - FA Cup'),
    (202288, 'England - Isthmian Cup'),
    (191445, 'England - Isthmian Division 1 North'),
    (1957, 'England - League 1'),
    (1958, 'England - League 2'),
    (1978, 'England - National League'),
    (1980, 'England - Premier League'),
    (200047, 'England - Premier League Cup U21'),
    (198316, 'England - Professional Development League U21'),
    (201331, 'England - Southern League Division 1'),
    (283292, 'England - Southern Premier League South'),
    (242385, 'Ethiopia - Higher League'),
    (2036, 'France - Ligue 1'),
    (2037, 'France - Ligue 2'),
    (1842, 'Germany - Bundesliga'),
    (2080, 'Greece - Cup'),
    (2081, 'Greece - Super League'),
    (216397, 'India - Delhi Premier League'),
    (283709, 'India - Guwahati Premier League'),
    (233892, 'India - League Women'),
    (10083, 'India - Super League'),
    (199211, 'Indonesia - Super League'),
    (280564, 'Iraq - Premier Division'),
    (2436, 'Italy - Serie A'),
    (2438, 'Italy - Serie B'),
    (2153, 'Italy - Super Cup'),
    (2160, 'Japan - Cup'),
    (222242, 'Jordan - Pro League Women'),
    (218013, 'Mauritania - Ligue 1'),
    (201165, 'Mexico - Liga MX Women'),
    (2253, 'Morocco - Botola Pro'),
    (1928, 'Netherlands - Eredivisie'),
    (2259, 'Northern Ireland - Premiership'),
    (280748, 'Northern Ireland - Reserve League'),
    (210715, 'Oman - Pro League'),
    (2387, 'Portugal - Liga 2'),
    (2386, 'Portugal - Primeira Liga'),
    (202276, 'Portugal - U23 Championship'),
    (10600, 'Saudi Arabia - Division 1'),
    (230502, 'Saudi Arabia - Elite League U21'),
    (218128, 'Saudi Arabia - Super Cup'),
    (2417, 'Scotland - Championship'),
    (2418, 'Scotland - League One'),
    (2419, 'Scotland - League Two'),
    (283715, 'Scotland - Lowland League'),
    (2421, 'Scotland - Premiership'),
    (2196, 'Spain - La Liga'),
    (2432, 'Spain - Segunda Division'),
    (6419, 'Thailand - League 1'),
    (10355, 'Tunisia - League 1'),
    (201236, 'Tunisia - League 2'),
    (2586, 'Turkey - Cup'),
    (8126, 'UAE - Pro League'),
    (2627, 'UEFA - Champions League'),
    (214101, 'UEFA - Conference League'),
    (5264, 'UEFA - EURO'),
    (2630, 'UEFA - Europa League'),
    (302451, 'UEFA - Nations League'),
    (200719, 'UEFA - Nations League A'),
    (211166, 'Uganda - Premier League'),
    (9154, 'Vietnam - V League'),
    (2678, 'Wales - Premier League'),
]


def is_real_league(name: str) -> bool:
    """False for Pinnacle's special-market entries such as 'Brazil - Paulista Corners'."""
    return not SPECIAL_MARKET.search(name or "")


async def add_missing(leagues: list[tuple[int, str]]) -> dict:
    """Save every league not already saved (an existing name is kept as it is). Returns what was added."""
    existing = {r["league_id"] for r in await db.fetch("select league_id from saved_leagues")}
    new = [(i, n) for i, n in leagues if i not in existing and is_real_league(n)]
    if new:
        await db.executemany("insert into saved_leagues (league_id, league_name) values ($1, $2) on conflict (league_id) do nothing", new)
    return {"added": [{"league_id": i, "league_name": n} for i, n in new], "already_saved": sum(1 for i, _ in leagues if i in existing),
            "skipped_special": sum(1 for _, n in leagues if not is_real_league(n))}


async def seed_once() -> None:
    """First start after this was added: save the built-in list. A flag in app_settings stops it from re-adding leagues you remove later."""
    try:
        if await settings_store.get_setting(SEED_FLAG):
            return
        out = await add_missing(SOCCER_LEAGUES)
        await settings_store.set_setting(SEED_FLAG, "1")
        logger.info("saved %d Pinnacle leagues (%d were already saved)", len(out["added"]), out["already_saved"])
    except Exception:           # tables missing on a database that never ran schema.sql, or a hiccup: the app still starts
        logger.exception("could not seed the saved leagues")
