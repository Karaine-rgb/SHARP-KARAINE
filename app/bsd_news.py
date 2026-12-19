"""Team news from BSD: players who are out (squad availability) and the lineups. Pure parsing."""
from __future__ import annotations

from datetime import date, datetime

ABSENT = ("injured", "doubtful", "suspended")


def _date(value) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return None


def parse_squad_absences(resp: dict) -> list[dict]:
    """Players of a squad who are injured, doubtful or suspended (BSD refreshes this several times a day)."""
    out = []
    for p in (resp or {}).get("players") or []:
        status = str(p.get("availability") or "").lower()
        if status not in ABSENT or p.get("id") is None:
            continue
        out.append({"player_id": int(p["id"]), "name": p.get("name") or p.get("short_name") or "?", "position": p.get("position") or "",
                    "availability": status, "injury_type": p.get("injury_type") or "", "expected_return": _date(p.get("injury_expected_return"))})
    return out


def _side(block: dict | None) -> dict | None:
    if not block:
        return None

    def name(p):
        label = p.get("name") or p.get("short_name") or "?"
        num = p.get("jersey_number") if p.get("jersey_number") is not None else p.get("number")
        return {"name": label, "position": p.get("position") or "", "number": num}

    return {"formation": block.get("formation") or "", "confidence": block.get("confidence"),
            "starters": [name(p) for p in block.get("players") or []], "substitutes": [name(p) for p in block.get("substitutes") or []]}


def parse_lineups(resp: dict) -> dict:
    """{"status": confirmed|predicted|unavailable, "updated_at", "home", "away", "unavailable": {"home": [...], "away": [...]}}"""
    resp = resp or {}
    lineups = resp.get("lineups") or {}
    un = resp.get("unavailable_players") or {}

    def absent(rows):
        return [{"name": r.get("name") or r.get("short_name") or "?", "status": r.get("status") or "", "reason": r.get("reason") or ""} for r in rows or []]

    return {"status": resp.get("lineup_status") or "unavailable", "updated_at": resp.get("updated_at"),
            "home": _side(lineups.get("home")), "away": _side(lineups.get("away")),
            "unavailable": {"home": absent(un.get("home")), "away": absent(un.get("away"))}}
