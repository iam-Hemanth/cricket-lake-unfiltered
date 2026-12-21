"""Source-backed innings, delivery and match event fields (stream E).

All values come straight from the stored ESPN payload. Nothing is inferred:
missing keys stay null, raw codes are preserved, and free-text notes are read
only when they match one of the documented structured prefixes.
"""
from __future__ import annotations

import re

FIELDING_EVENT_TYPES = {
    "DROPPED_CATCH": "dropped_catch",
    "RUN_OUT_CHANCE": "run_out_chance",
    "STUMPING_CHANCE": "stumping_chance",
}

SESSION_EVENT_TYPES = (
    ("Innings Break", "innings_break"),
    ("Strategic Timeout", "strategic_timeout"),
    ("End Of Day", "end_of_day"),
    ("Bad Light", "bad_light"),
    ("Drinks", "drinks"),
    ("Lunch", "lunch"),
    ("Tea", "tea"),
    ("Dinner", "dinner"),
    ("Stumps", "stumps"),
    ("Rain", "rain"),
)

_HEADER_RE = re.compile(r"^(?P<team>.+?)(?: (?P<ord>1st|2nd|3rd|4th))? innings:?$")
_OVER_RE = re.compile(r"\b(?:in|at)\s+(\d+(?:\.\d+)?)\s+overs?\b", re.I)
_NEW_BALL_OVER_RE = re.compile(r"\b(?:at|after)\s+(\d+(?:\.\d+)?)\s+overs?\b", re.I)
_NEW_BALL_ORDINAL_RE = re.compile(r"\bafter\s+(\d+)(?:st|nd|rd|th)\s+over\b", re.I)
_NEW_BALL_RE = re.compile(r"^new ball taken\b", re.I)


def _id(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def _text(value):
    return value if type(value) is str and value else None


def _int_or_none(value):
    return value if type(value) is int else None


def _number_or_none(value):
    return value if type(value) in (int, float) else None


def _bool_or_none(value):
    return value if type(value) is bool else None


def _player_name(source_player):
    if not isinstance(source_player, dict):
        return None
    return _text(source_player.get("name")) or _text(source_player.get("longName"))


def _resolve_player(source_player, id_map, players):
    player = source_player if isinstance(source_player, dict) else {}
    internal = _id(player.get("id"))
    pid = id_map.get(internal) if internal is not None else None
    if pid is None:
        public = _id(player.get("objectId"))
        candidate = f"espn_{public}" if public is not None else None
        if candidate in players:
            pid = candidate
    return pid if pid in players else None


def _fielding_events(ball, inn_num, id_map, players, identity_issues):
    events = []
    for event in ball.get("events") or []:
        if not isinstance(event, dict):
            continue
        event_type = FIELDING_EVENT_TYPES.get(event.get("type"))
        if not event_type:
            continue
        fielders = []
        for entry in event.get("fielders") or []:
            if not isinstance(entry, dict):
                continue
            fielder = entry.get("player") if isinstance(entry.get("player"), dict) else entry
            pid = _resolve_player(fielder, id_map, players)
            internal = _id(fielder.get("id"))
            public = _id(fielder.get("objectId"))
            if pid is None and (internal is not None or public is not None):
                identity_issues.append({
                    "reason": "missing_object_id",
                    "field": "fielder",
                    "source_internal_id": internal,
                    "source_object_id": public,
                    "source_ball_id": ball.get("id"),
                    "innings_number": inn_num,
                })
            fielders.append({"name": _player_name(fielder), "player_id": pid})
        events.append({"type": event_type, "fielders": fielders})
    return events or None


def _source_timestamp(ball):
    value = ball.get("timestamp")
    return value if type(value) is str and value.strip() else None


def _fielding_stats(inn):
    raw = {
        "catches_dropped": inn.get("catchesDropped"),
        "catches": inn.get("catches"),
        "runs_saved": inn.get("runsSaved"),
    }
    if all(value is None for value in raw.values()):
        return None
    return {
        key: value if type(value) is int and value >= 0 else None
        for key, value in raw.items()
    }


def _drs_reviews(inn, id_map, players, team_name_by_id):
    raw_reviews = inn.get("inningDRSReviews") or []
    if not isinstance(raw_reviews, list):
        return None
    reviews = []
    for entry in raw_reviews:
        if not isinstance(entry, dict):
            continue
        team = entry.get("reviewTeam") if isinstance(entry.get("reviewTeam"), dict) else {}
        team_id = _id(team.get("id"))
        review_team = team_name_by_id.get(team_id) if team_id is not None else None
        if review_team is None:
            review_team = _text(team.get("longName")) or _text(team.get("name"))
        umpire = entry.get("umpire") if isinstance(entry.get("umpire"), dict) else {}
        reviews.append({
            "overs_actual": _number_or_none(entry.get("oversActual")),
            "balls_actual": _number_or_none(entry.get("ballsActual")),
            "review_team": review_team,
            "review_side": _text(entry.get("reviewSide")),
            "umpire_name": _player_name(umpire),
            "umpire_espn_id": _id(umpire.get("objectId")),
            "batsman_id": _resolve_player(entry.get("batsman"), id_map, players),
            "bowler_id": _resolve_player(entry.get("bowler"), id_map, players),
            "decision_challenge_type": _int_or_none(entry.get("decisionChallengeType")),
            "decision_challenge_sub_type": _int_or_none(entry.get("decisionChallengeSubType")),
            "is_umpire_call": _bool_or_none(entry.get("isUmpireCall")),
            "result_type": _text(entry.get("resultType")),
            "original_decision": _text(entry.get("originalDecision")),
            "drs_decision": _text(entry.get("drsDecision")),
            "remaining_count": _int_or_none(entry.get("remainingCount")),
        })
    return reviews or None


def _phase_groups(inn):
    raw_groups = inn.get("inningOverGroups") or []
    if not isinstance(raw_groups, list):
        return None
    groups = []
    for entry in raw_groups:
        if not isinstance(entry, dict):
            continue
        groups.append({
            "type": _text(entry.get("type")),
            "start_over": _int_or_none(entry.get("startOverNumber")),
            "end_over": _int_or_none(entry.get("endOverNumber")),
            "overs_runs": _int_or_none(entry.get("oversRuns")),
            "overs_wickets": _int_or_none(entry.get("oversWickets")),
            "total_runs": _int_or_none(entry.get("totalRuns")),
            "total_wickets": _int_or_none(entry.get("totalWickets")),
            "is_complete": _bool_or_none(entry.get("isComplete")),
        })
    return groups or None


def _session_over(text):
    match = _OVER_RE.search(text)
    return float(match.group(1)) if match else None


def _new_ball_over(text):
    match = _NEW_BALL_OVER_RE.search(text)
    if not match:
        match = _NEW_BALL_ORDINAL_RE.search(text)
    return float(match.group(1)) if match else None


def _innings_entries(numbered_innings):
    entries = []
    for item in numbered_innings or []:
        source = item.get("source") or {}
        team = source.get("team") if isinstance(source.get("team"), dict) else {}
        aliases = {
            team.get(key) for key in ("name", "longName", "abbreviation", "unofficialName")
            if type(team.get(key)) is str and team.get(key)
        }
        entries.append({"number": item["number"], "aliases": aliases})
    return entries


def _parse_notes(content, numbered_innings):
    entries = _innings_entries(numbered_innings)
    session_events = {}
    new_ball_events = {}
    default_number = numbered_innings[0]["number"] if numbered_innings else None
    current_number = None
    used_numbers = set()
    groups = (content.get("notes") or {}).get("groups") or []
    if not isinstance(groups, list):
        return session_events, new_ball_events
    for group in groups:
        if not isinstance(group, dict):
            continue
        day = group.get("day") if type(group.get("day")) is int else None
        for note in group.get("notes") or []:
            if type(note) is not str:
                continue
            header = _HEADER_RE.fullmatch(note)
            if header:
                team = header.group("team")
                candidates = [entry["number"] for entry in entries if team in entry["aliases"]]
                if candidates:
                    if header.group("ord"):
                        index = int(header.group("ord")[0]) - 1
                        current_number = candidates[index] if index < len(candidates) else None
                    else:
                        unused = [number for number in candidates if number not in used_numbers]
                        current_number = unused[0] if unused else candidates[0]
                    if current_number is not None:
                        used_numbers.add(current_number)
                    continue
            matched_type = next(
                (event_type for prefix, event_type in SESSION_EVENT_TYPES
                 if note.startswith(prefix + ":")),
                None,
            )
            if matched_type:
                target = current_number if current_number is not None else default_number
                if target is not None:
                    session_events.setdefault(target, []).append({
                        "type": matched_type,
                        "day": day,
                        "innings_number": current_number,
                        "over": _session_over(note),
                        "text": note,
                    })
                continue
            if _NEW_BALL_RE.match(note):
                target = current_number if current_number is not None else default_number
                if target is not None:
                    new_ball_events.setdefault(target, []).append({
                        "innings_number": current_number,
                        "over": _new_ball_over(note),
                        "text": note,
                    })
    return session_events, new_ball_events


def _close_of_play(content, id_map, players):
    raw = content.get("closeOfPlay")
    if not isinstance(raw, dict):
        return None
    stats = raw.get("stats")
    if not isinstance(stats, list):
        return None
    entries = []
    for entry in stats:
        if not isinstance(entry, dict):
            continue
        player1 = entry.get("player1") if isinstance(entry.get("player1"), dict) else {}
        player2 = entry.get("player2") if isinstance(entry.get("player2"), dict) else {}
        team = entry.get("team") if isinstance(entry.get("team"), dict) else {}
        event = entry.get("event")
        entries.append({
            "day_number": _int_or_none(entry.get("dayNumber")),
            "date": _text(entry.get("date")),
            "innings_number": _int_or_none(entry.get("inningsNumber")),
            "team": _text(team.get("name")),
            "player1_id": _resolve_player(player1, id_map, players),
            "player1_name": _player_name(player1),
            "player2_id": _resolve_player(player2, id_map, players),
            "player2_name": _player_name(player2),
            "player1_runs": _int_or_none(entry.get("player1Runs")),
            "player2_runs": _int_or_none(entry.get("player2Runs")),
            "overs": _number_or_none(entry.get("overs")),
            "runs": _int_or_none(entry.get("runs")),
            "wickets": _int_or_none(entry.get("wickets")),
            "event": event if type(event) in (int, str) else None,
        })
    return entries or None


def delivery_fields(ball, inn_num, id_map, players, identity_issues):
    """X items 6-7: delivery fielding events and the raw source timestamp."""
    return {
        "fielding_events": _fielding_events(ball, inn_num, id_map, players, identity_issues),
        "source_timestamp": _source_timestamp(ball),
    }


def match_fields(raw_details, numbered_innings, id_map, players, team_name_by_id):
    """X items 6, 8-10, 12: innings extras and meta.close_of_play.

    Returns (innings_extras, close_of_play). Innings extras are keyed by the
    identity of the source innings dict the constructor walks.
    """
    content = raw_details.get("content") or {}
    session_events, new_ball_events = _parse_notes(content, numbered_innings)
    innings_extras = {}
    for item in numbered_innings or []:
        inn = item["source"]
        inn_num = item["number"]
        innings_extras[id(inn)] = {
            "fielding_stats": _fielding_stats(inn),
            "session_events": session_events.get(inn_num) or None,
            "new_ball_events": new_ball_events.get(inn_num) or None,
            "drs_reviews": _drs_reviews(inn, id_map, players, team_name_by_id),
            "phase_groups": _phase_groups(inn),
        }
    return innings_extras, _close_of_play(content, id_map, players)


def collect(raw_details, commentary_chunks_by_inn, numbered_innings, id_map, players,
            identity_issues, team_name_by_id):
    """Single constructor entry point for stream E fields.

    Returns (delivery_extras, innings_extras, close_of_play). Delivery extras
    are keyed by the identity of the raw ball dict the constructor walks;
    innings extras are keyed by the identity of the source innings dict.
    """
    number_by_commentary_key = {
        item["commentary_key"]: item["number"] for item in numbered_innings or []
    }
    delivery_extras = {}
    for key, balls in (commentary_chunks_by_inn or {}).items():
        inn_num = number_by_commentary_key.get(key)
        for ball in balls or []:
            if not isinstance(ball, dict):
                continue
            delivery_extras[id(ball)] = delivery_fields(
                ball, inn_num, id_map, players, identity_issues
            )
    innings_extras, close_of_play = match_fields(
        raw_details, numbered_innings, id_map, players, team_name_by_id
    )
    return delivery_extras, innings_extras, close_of_play
