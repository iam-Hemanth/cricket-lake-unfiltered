"""Source-backed match metadata and player traits (stream X, items 1-5, 11, 13).

All fields are optional in the schema. A value the source does not state stays
null; raw codes are preserved without guessing labels. The only existing field
whose value changes is ``meta.day_night``, which now reads ``match.floodlit``
(the stored payload never carries ``match.dayNight``).
"""
from __future__ import annotations

DAY_NIGHT_BY_FLOODLIT = {
    "day": "day",
    "night": "day/night",
    "daynight": "day/night",
}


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


def _int(value):
    return value if type(value) is int else None


def _bool(value):
    return value if type(value) is bool else None


def _name(player):
    return _text(player.get("longName")) or _text(player.get("name"))


def day_night_fields(source):
    """Map the raw ``floodlit`` state to the app's day_night value and raw copy.

    ``day`` stays ``day``; ``night`` and ``daynight`` become ``day/night``.
    Any absent or unrecognised value yields null for both fields.
    """
    source = source if isinstance(source, dict) else {}
    raw = _text(source.get("floodlit"))
    return DAY_NIGHT_BY_FLOODLIT.get(raw), raw


OFFICIAL_LISTS = (
    ("umpires", "umpire"),
    ("tvUmpires", "tv_umpire"),
    ("matchReferees", "match_referee"),
    ("reserveUmpires", "reserve_umpire"),
)


def build_officials(match_info):
    """Every source official entry with role, name and identifiers, or null."""
    present = any(isinstance(match_info.get(key), list) for key, _ in OFFICIAL_LISTS)
    if not present:
        return None
    officials = []
    for key, role in OFFICIAL_LISTS:
        entries = match_info.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            player = entry.get("player")
            if not isinstance(player, dict) or not player:
                continue
            team = entry.get("team") if isinstance(entry.get("team"), dict) else {}
            officials.append({
                "role": role,
                "name": _name(player),
                "espn_id": _id(player.get("objectId")),
                "source_internal_id": _id(player.get("id")),
                "country_id": _id(team.get("objectId")) or _id(team.get("id")),
            })
    return officials


def _resolve_player_id(player, id_map, players):
    internal = _id(player.get("id"))
    pid = id_map.get(internal) if internal is not None else None
    if pid is None:
        public = _id(player.get("objectId"))
        candidate = f"espn_{public}" if public is not None else None
        if candidate in players:
            pid = candidate
    return pid if pid in players else None


def build_debut_players(match_info, id_map, players):
    """Debut entries resolved to registered players, or null when absent."""
    raw_entries = match_info.get("debutPlayers")
    if not isinstance(raw_entries, list):
        return None
    debut_players = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        player = entry.get("player") if isinstance(entry.get("player"), dict) else {}
        team = entry.get("team") if isinstance(entry.get("team"), dict) else {}
        debut_players.append({
            "player_id": _resolve_player_id(player, id_map, players),
            "espn_id": _id(player.get("objectId")),
            "name": _name(player),
            "team": _text(team.get("name")),
            "class_id": _int(entry.get("classId")),
        })
    return debut_players


def build_series_context(content):
    """Series match number, series size and raw series result codes."""
    support = content.get("supportInfo") if isinstance(content.get("supportInfo"), dict) else {}
    raw = support.get("matchSeriesResult")
    if not isinstance(raw, dict):
        return None, None, None
    match_number = raw.get("matchNumber")
    match_number = match_number if type(match_number) is int and match_number > 0 else None
    total_matches = raw.get("totalNumberOfMatches")
    total_matches = total_matches if type(total_matches) is int and total_matches > 0 else None
    lead_team = raw.get("leadTeam") if isinstance(raw.get("leadTeam"), dict) else {}
    abandoned = raw.get("abondonedNumberOfMatches")
    if abandoned is None:
        abandoned = raw.get("abandonedNumberOfMatches")
    series_result = {
        "lead_team_id": _id(lead_team.get("id")) or _id(lead_team.get("objectId")),
        "lead_team_name": _text(lead_team.get("name")) or _text(lead_team.get("longName")),
        "lead_type": _int(raw.get("leadType")),
        "lead_how_won": _int(raw.get("leadHowWon")),
        "result_type": _int(raw.get("resultType")),
        "matches_won_by_lead_team": _int(raw.get("matchesWonByLeadTeam")),
        "matches_won_by_loser_team": _int(raw.get("matchesWonByLoserTeam")),
        "abandoned_matches": _int(abandoned),
        "cancelled_matches": _int(raw.get("cancelledNumberOfMatches")),
        "is_lead_abandoned": _bool(raw.get("isLeadAbandoned")),
        "is_lead_cancelled": _bool(raw.get("isLeadCancelled")),
        "group_title": _text(raw.get("groupTitle")),
    }
    return match_number, total_matches, series_result


def build_result_margin(match_info):
    """Structured win-by-balls and raw rain-rule code from statusTextLangData."""
    status = match_info.get("statusData") if isinstance(match_info.get("statusData"), dict) else {}
    lang = status.get("statusTextLangData")
    lang = lang if isinstance(lang, dict) else {}
    won_by_balls = lang.get("wonByBalls")
    win_by_balls = won_by_balls if type(won_by_balls) is int and won_by_balls > 0 else None
    rain_rule_type = _int(lang.get("rainRuleType"))
    return win_by_balls, rain_rule_type


def _apply_player_traits(content, id_map, players, issues):
    """Fill players[].role and players[].is_overseas from matchPlayers entries.

    Two source entries that disagree on a stated value leave it null and record
    an identity issue; a missing value is never inferred.
    """
    role_values, overseas_values = {}, {}
    groups = (content.get("matchPlayers") or {}).get("teamPlayers") or []
    for group in groups:
        if not isinstance(group, dict):
            continue
        for entry in group.get("players") or []:
            if not isinstance(entry, dict):
                continue
            player = entry.get("player") if isinstance(entry.get("player"), dict) else {}
            pid = _resolve_player_id(player, id_map, players)
            if pid is None:
                continue
            raw_roles = player.get("playingRoles")
            if isinstance(raw_roles, list):
                for role in raw_roles:
                    text = _text(role)
                    if text:
                        role_values.setdefault(pid, set()).add(text)
            overseas = entry.get("isOverseas")
            if type(overseas) is bool:
                overseas_values.setdefault(pid, set()).add(overseas)

    for pid, record in players.items():
        record["role"] = None
        record["is_overseas"] = None
    for pid, values in role_values.items():
        if len(values) > 1:
            issues.append({"reason": "conflicting_player_traits", "player_id": pid,
                           "trait": "role", "values": sorted(values)})
        else:
            players[pid]["role"] = next(iter(values))
    for pid, values in overseas_values.items():
        if len(values) > 1:
            issues.append({"reason": "conflicting_player_traits", "player_id": pid,
                           "trait": "is_overseas", "values": sorted(values)})
        else:
            players[pid]["is_overseas"] = next(iter(values))


def apply_match_meta(match_v3, match_info, content, id_map, players):
    """Apply all stream M fields to a constructed match in one call."""
    meta = match_v3["meta"]
    day_night, floodlit = day_night_fields(match_info)
    meta["day_night"] = day_night
    meta["floodlit"] = floodlit
    meta["officials"] = build_officials(match_info)
    meta["debut_players"] = build_debut_players(match_info, id_map, players)
    match_number, total_matches, series_result = build_series_context(content)
    meta["series_match_number"] = match_number
    meta["series_total_matches"] = total_matches
    meta["series_result"] = series_result
    win_by_balls, rain_rule_type = build_result_margin(match_info)
    match_v3["outcome"]["win_by_balls"] = win_by_balls
    meta["rain_rule_type"] = rain_rule_type
    _apply_player_traits(content, id_map, players, meta["identity_issues"])
    return match_v3
