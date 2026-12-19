"""Team news from BSD: players who are out (squad availability) and the lineups. Pure parsing."""
from __future__ import annotations

import zlib
from datetime import date, datetime, timedelta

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
        return [{"id": r.get("id"), "name": r.get("name") or r.get("short_name") or "?", "status": r.get("status") or "", "reason": r.get("reason") or ""} for r in rows or []]

    return {"status": resp.get("lineup_status") or "unavailable", "updated_at": resp.get("updated_at"),
            "home": _side(lineups.get("home")), "away": _side(lineups.get("away")),
            "unavailable": {"home": absent(un.get("home")), "away": absent(un.get("away"))}}


def merge_absences(squad: list[dict], lineup_unavailable: list[dict]) -> list[dict]:
    """One side's list of players who are out: the squad's availability (has expected return dates) plus the
    lineups endpoint's per-match unavailable list (which can name players the squad list shows differently, with
    the reason BSD gives, e.g. a coach's decision). Keyed by player id; the squad entry wins when both have one."""
    out = {a["player_id"]: a for a in squad}
    for u in lineup_unavailable or []:
        pid = u.get("id")
        if pid is None:
            pid = -(zlib.crc32((u.get("name") or "?").lower().encode()) or 1)        # no id given: a stable negative stand-in
        if pid in out:
            continue
        status = str(u.get("status") or "injured").lower()
        out[pid] = {"player_id": int(pid), "name": u.get("name") or "?", "position": "", "availability": status if status in ABSENT else "injured",
                    "injury_type": u.get("reason") or "", "expected_return": None}
    return list(out.values())


BASELINE_WINDOW = timedelta(minutes=5)     # absences first seen this soon after the first check were already there
GROUP_WINDOW = timedelta(minutes=10)       # absences noticed within this of each other are one event


def absence_events(rows: list[dict], first_check: datetime | None = None) -> list[dict]:
    """Group a match's stored absences into events for the chart: per side, the absences already listed at the
    first check ("baseline"), those that appeared later ("out") and those that left the list ("back"). Times are
    when THIS TOOL noticed the change (the check interval is hours near kickoff), not when it happened. A player
    who leaves the list and returns is not shown as going out again: only the first sighting is kept.
    rows: [{"side", "name", "availability", "injury_type", "first_seen", "gone_at"}] (datetimes); first_check is when
    the match's news was first read."""
    if not rows:
        return []
    first = first_check or min(r["first_seen"] for r in rows)       # without a recorded first check, the earliest sighting stands in

    def person(r):
        return {"name": r["name"], "availability": r["availability"], "injury_type": r.get("injury_type") or ""}

    def group(items, kind):
        out = []
        for side in ("home", "away"):
            cur = None
            for t, r in sorted(((t, r) for t, r in items if r["side"] == side), key=lambda x: x[0]):
                if cur is not None and t - cur["_end"] <= GROUP_WINDOW:
                    cur["players"].append(person(r))
                    cur["_end"] = t
                else:
                    cur = {"time": t, "side": side, "kind": kind, "players": [person(r)], "_end": t}
                    out.append(cur)
        return out

    base = [(first, r) for r in rows if r["first_seen"] - first <= BASELINE_WINDOW]
    out = [(r["first_seen"], r) for r in rows if r["first_seen"] - first > BASELINE_WINDOW]
    back = [(r["gone_at"], r) for r in rows if r["gone_at"] is not None]
    events = group(base, "baseline") + group(out, "out") + group(back, "back")
    for e in events:
        e.pop("_end")
        e["time"] = e["time"].isoformat()
    return sorted(events, key=lambda e: (e["time"], e["side"]))
