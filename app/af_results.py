"""Turning API-Football results into stored scores without ever overwriting a typed score."""
from __future__ import annotations


def decide_score_update(db_home, db_away, score_source, api_home, api_away) -> str:
    """What to do with an API result for a match:

    'set'          no score stored yet, or the stored one came from the API earlier: write it
    'same'         the stored score already equals the API's
    'conflict'     a typed score (or one that predates source tracking) differs from the API's:
                   keep the typed one and report it
    'skip'         the API has no usable result
    """
    if api_home is None or api_away is None:
        return "skip"
    have = db_home is not None and db_away is not None
    if not have:
        return "set"
    if (db_home, db_away) == (api_home, api_away):
        return "same"
    if score_source == "api":
        return "set"
    return "conflict"
