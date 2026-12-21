"""Schedule-only match records (Q4).

A series schedule entry can list a match ESPN never gave a scorecard:
abandoned without a ball, a walkover, or a cancelled fixture. The lake
stores such a match as a record with no innings, no players and a disclosed
status. It never fabricates balls or scores. Only entries that reached a
definite no-play outcome are admitted; a merely scheduled or postponed
fixture is not a result and is left out.
"""
from __future__ import annotations

from typing import Optional

from src import classification, match_meta
from src.stage import derive_stage


def _id(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def _text(value):
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def _iso_date(value) -> Optional[str]:
    text = _text(value)
    if text and len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    return None


def is_no_play(entry: dict) -> bool:
    """Whether the schedule entry records a definite no-play outcome.

    A postponed fixture is not a result: it carries no table points and must
    not become a match record. Abandoned, no-result, walkover and cancelled
    entries are.
    """
    status = str((entry or {}).get("statusText") or "").lower()
    english = str((entry or {}).get("statusEng") or "").lower()
    if "postpon" in status or "postpon" in english:
        return False
    tokens = ("abandon", "no result", "walkover", "cancel")
    return any(token in status for token in tokens) or any(
        token in english for token in tokens)


def build_schedule_only_match(match_id: str, entry: dict, venue_map: dict,
                              parser_version: str, schema_version: str,
                              source_series_id: int | None = None) -> dict:
    """One Match JSON for a schedule entry with no scorecard."""
    entry = entry if isinstance(entry, dict) else {}
    teams = []
    teams_by_id = {}
    for row in entry.get("teams") or []:
        team = (row or {}).get("team") or {}
        name = _text(team.get("name")) or _text(team.get("longName"))
        team_id = _id(team.get("objectId")) or _id(team.get("id"))
        if name:
            teams.append(name)
            if team_id is not None:
                teams_by_id[team_id] = name

    series = entry.get("series") if isinstance(entry.get("series"), dict) else {}
    match_info = {
        "format": entry.get("format"),
        "generalClassId": entry.get("generalClassId"),
        "internationalClassId": entry.get("internationalClassId"),
        "series": series,
        # The Q4 plan enumerates male series only; the schedule payload does
        # not carry a per-match gender.
        "gender": "male",
    }
    class_meta = classification.classify(match_info, [])

    date = _iso_date(entry.get("startDate"))
    ground = entry.get("ground") if isinstance(entry.get("ground"), dict) else {}
    venue = _text(ground.get("name")) or _text(ground.get("smallName"))
    town = ground.get("town")
    city = _text(town.get("name")) if isinstance(town, dict) else _text(town)
    stage = derive_stage(entry)

    status_text = _text(entry.get("statusText"))
    status_english = _text(entry.get("statusEng"))
    lowered = (status_text or status_english or "").lower()
    winner = teams_by_id.get(_id(entry.get("winnerTeamId")))
    if "walkover" in lowered:
        result = "walkover"
    elif "cancel" in lowered:
        result = "cancelled"
    else:
        result = "no result"
        winner = None if "abandon" in lowered or "no result" in lowered else winner

    toss_winner = teams_by_id.get(_id(entry.get("tossWinnerTeamId")))
    toss_choice = entry.get("tossWinnerChoice")
    toss_decision = "field" if toss_choice == 2 else ("bat" if toss_choice == 1 else None)

    balls_per_over = entry.get("ballsPerOver")
    if type(balls_per_over) is not int or balls_per_over <= 0:
        balls_per_over = 5 if class_meta["playing_format"] == "hundred_ball" else 6

    day_night, floodlit = match_meta.day_night_fields(entry)
    return {
        "match_id": str(match_id),
        "meta": {
            "schema_version": schema_version,
            "parser_version": parser_version,
            "competition": _text(series.get("name")),
            "season": str(series.get("season") or entry.get("season") or "") or None,
            "dates": [date] if date else [],
            "venue": venue,
            "venue_country": venue_map.get(venue) if venue else None,
            "city": city,
            "teams": teams,
            "day_night": day_night,
            "floodlit": floodlit,
            **stage,
            # The lake keys series on the stats-engine series id that the
            # existing matches carry, not the consumer objectId; the
            # caller passes it from the Q4 pack member name.
            "source_series_id": (source_series_id if source_series_id is not None
                                 else _id(series.get("objectId"))),
            "balls_per_over": balls_per_over,
            "tactical_coverage": 0.0,
            "normalization_notes": [],
            "identity_issues": [],
            "playing_xi_status": {},
            "missing_non_striker_deliveries": 0,
            "is_super_over": False,
            "status_text": status_text or status_english,
            "validation_status": "abandoned",
            "source_coverage": "schedule_only",
            **class_meta,
        },
        "outcome": {
            "winner": winner,
            "win_by_runs": None,
            "win_by_wickets": None,
            "win_by_innings": None,
            "result": result,
            "eliminator": None,
            "method": None,
            "decider_method": None,
        },
        "toss": {"winner": toss_winner, "decision": toss_decision},
        "playing_xi": {},
        "team_roles": {},
        "players": {},
        "participation_events": [],
        "innings": [],
    }
