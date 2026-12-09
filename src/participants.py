"""Explicit source identities and participation history, independent of XI size."""

EVENT_TYPES = {
    "IMPACT_PLAYER": "impact_player", "CONCUSSION_REPLACEMENT": "concussion_replacement",
    "SUBSTITUTE_FIELDER": "substitute_fielder", "PRE_MATCH_REPLACEMENT": "pre_match_replacement",
    "SUPER_SUB": "historical_supersub", "HISTORICAL_SUPERSUB": "historical_supersub",
    "OTHER_AUTHORIZED_REPLACEMENT": "other_authorized_replacement", "REPLACEMENT": "unknown",
}


def _id(value):
    if type(value) is int and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def _event_sources(details, commentary):
    for index, event in enumerate((details.get("content") or {}).get("participationEvents") or []):
        yield event, None, f"/content/participationEvents/{index}"
    for inn, balls in commentary.items():
        label = _commentary_label(inn)
        for index, ball in enumerate(balls):
            for event_index, event in enumerate(ball.get("events") or []):
                if isinstance(event, dict):
                    yield event, ball, f"/commentary/{label}/{index}/events/{event_index}"


def _commentary_label(innings_key):
    if isinstance(innings_key, tuple):
        return ":".join(str(part) for part in innings_key)
    return str(innings_key)


def _innings_player_sources(innings, prefix):
    for inn_index, inn in enumerate(innings or []):
        for collection, role in (("inningBatsmen", "listed"), ("inningDidNotBats", "listed"), ("inningBowlers", "bowler")):
            team_id = _id((inn.get("team") or {}).get("id")) if collection != "inningBowlers" else None
            for index, entry in enumerate(inn.get(collection) or []):
                ref = f"{prefix}/{inn_index}/{collection}/{index}"
                yield entry.get("player") or {}, team_id, role, ref + "/player"
                for f_index, fielder in enumerate(entry.get("dismissalFielders") or []):
                    if isinstance(fielder, dict):
                        yield fielder.get("player") or {}, None, "fielder", ref + f"/dismissalFielders/{f_index}/player"


def _player_sources(details, commentary):
    content = details.get("content") or {}
    for group_index, group in enumerate((content.get("matchPlayers") or {}).get("teamPlayers") or []):
        team_id = _id((group.get("team") or {}).get("id"))
        for index, entry in enumerate(group.get("players") or []):
            yield entry.get("player") or {}, team_id, "listed", f"/content/matchPlayers/teamPlayers/{group_index}/players/{index}/player"
    # Regulation and Super Over scorecard lines are separate JSON arrays; each
    # keeps its own source-reference prefix so every listed actor is registered.
    yield from _innings_player_sources(content.get("innings"), "/content/innings")
    yield from _innings_player_sources(content.get("superOverInnings"), "/content/superOverInnings")
    for inn, balls in commentary.items():
        label = _commentary_label(inn)
        for index, ball in enumerate(balls):
            over = ball.get("over") or {}
            for collection, role in (("overEndBatsmen", "listed"), ("overEndBowlers", "bowler")):
                for p_index, entry in enumerate(over.get(collection) or []):
                    yield entry.get("player") or {}, None, role, f"/commentary/{label}/{index}/over/{collection}/{p_index}/player"
    for event, ball, ref in _event_sources(details, commentary):
        for key in ("incomingPlayer", "outgoingPlayer", "replacingPlayer", "player", "batsman", "bowler", "fielder"):
            value = event.get(key)
            if isinstance(value, dict):
                value = value.get("player") if isinstance(value.get("player"), dict) else value
                yield value, _id(event.get("teamId")), "fielder" if key == "fielder" else "listed", ref + "/" + key
        for index, entry in enumerate(event.get("fielders") or []):
            if isinstance(entry, dict):
                yield entry.get("player") or entry, _id(event.get("teamId")), "fielder", ref + f"/fielders/{index}"


# ESPN bowling-style codes: code -> (type, arm). Every code seen in lake-raw
# must be here; an unlisted code leaves the type null and records an issue,
# never a guess. The parser test fails until the table covers the code.
# "Slow-medium" is a medium-pace descriptor and counts as pace; "slow" and
# the bare "bowler" codes state no type, so their type stays null (the app
# shows them in its unknown row) while the arm is still recorded.
BOWLING_STYLE_TRAITS = {
    "ob": ("spin", "right"),
    "lb": ("spin", "right"),
    "lbg": ("spin", "right"),
    "sla": ("spin", "left"),
    "slc": ("spin", "left"),
    "lws": ("spin", "left"),
    "rf": ("pace", "right"),
    "rfm": ("pace", "right"),
    "rmf": ("pace", "right"),
    "rm": ("pace", "right"),
    "rsm": ("pace", "right"),
    "lf": ("pace", "left"),
    "lfm": ("pace", "left"),
    "lmf": ("pace", "left"),
    "lm": ("pace", "left"),
    "lsm": ("pace", "left"),
    "rs": (None, "right"),
    "ls": (None, "left"),
    "rab": (None, "right"),
    "lab": (None, "left"),
}

HAND_BY_LONG = {"right-hand bat": "right", "left-hand bat": "left"}


def _text_list(value):
    return [item for item in value or [] if isinstance(item, str) and item]


def _source_traits(source):
    """The player traits ESPN states on the object; None where it states none.

    The style lists are parallel and ordered (primary first), so the first
    entry is the primary style; the full lists stay in the stored source.
    """
    hands = _text_list(source.get("longBattingStyles"))
    codes = _text_list(source.get("bowlingStyles"))
    longs = _text_list(source.get("longBowlingStyles"))
    code = codes[0] if codes else None
    style = longs[0] if longs else None
    bowling_type, arm = BOWLING_STYLE_TRAITS.get(code, (None, None))
    if arm is None and style:
        if "left-arm" in style:
            arm = "left"
        elif "right-arm" in style:
            arm = "right"
    return {
        "batting_hand": HAND_BY_LONG.get(hands[0]) if hands else None,
        "bowling_style": style,
        "bowling_style_code": code,
        "bowling_arm": arm,
        "bowling_type": bowling_type,
    }


def build_participant_registry(raw_details, commentary_chunks_by_inn):
    id_map, players, issues = {}, {}, []
    trait_values, unknown_codes, dob_values = {}, set(), {}
    for source, team_id, role, ref in _player_sources(raw_details, commentary_chunks_by_inn):
        internal, public = _id(source.get("id")), _id(source.get("objectId"))
        if public is None:
            continue
        pid = f"espn_{public}"
        if internal is not None:
            previous = id_map.get(internal)
            if previous is not None and previous != pid:
                issues.append({"reason": "conflicting_object_id", "source_internal_id": internal,
                               "source_refs": [ref], "player_ids": [previous, pid]})
            else:
                id_map[internal] = pid
        if pid not in players:
            players[pid] = {"player_id": pid, "espn_id": public, "source_internal_ids": [],
                            # Q2: the full name wins whenever the source has one.
                            "name": source.get("longName") or source.get("name"),
                            "date_of_birth": None,
                            "batting_hand": None, "bowling_style": None,
                            "bowling_style_code": None, "bowling_arm": None,
                            "bowling_type": None,
                            "team_ids": [], "participant_roles": [], "source_refs": []}
        record = players[pid]
        long_name = source.get("longName")
        if isinstance(long_name, str) and long_name.strip():
            record["name"] = long_name.strip()
        dob = source.get("dateOfBirth")
        if isinstance(dob, dict):
            year, month, day = dob.get("year"), dob.get("month"), dob.get("date")
            if type(year) is int and type(month) is int and type(day) is int:
                dob_values.setdefault(pid, set()).add(
                    f"{year:04d}-{month:02d}-{day:02d}")
        changed = not record["source_refs"]
        for value, key in ((internal, "source_internal_ids"), (team_id, "team_ids"), (role, "participant_roles")):
            if value is not None and value not in record[key]:
                record[key].append(value)
                changed = True
        if changed:
            record["source_refs"].append(ref)
        traits = _source_traits(source)
        code = traits["bowling_style_code"]
        if code is not None and code not in BOWLING_STYLE_TRAITS and (pid, code) not in unknown_codes:
            unknown_codes.add((pid, code))
            issues.append({"reason": "unknown_bowling_style_code", "player_id": pid,
                           "code": code, "source_refs": [ref]})
        for key, value in traits.items():
            if value is not None:
                trait_values.setdefault(pid, {}).setdefault(key, set()).add(value)
    # A trait two objects disagree on stays null: never pick one.
    for pid, values_by_key in trait_values.items():
        for key, values in values_by_key.items():
            if len(values) > 1:
                players[pid][key] = None
                issues.append({"reason": "conflicting_player_traits", "player_id": pid,
                               "trait": key, "values": sorted(values)})
            else:
                players[pid][key] = next(iter(values))
    # X1: a date of birth two sources disagree on stays null, like a trait.
    for pid, values in dob_values.items():
        if len(values) > 1:
            players[pid]["date_of_birth"] = None
            issues.append({"reason": "conflicting_date_of_birth", "player_id": pid,
                           "values": sorted(values)})
        else:
            players[pid]["date_of_birth"] = next(iter(values))
    # Actual commentary actions are separate from merely being listed on a roster.
    for inn, balls in commentary_chunks_by_inn.items():
        for index, ball in enumerate(balls):
            for key, role in (("batsmanPlayerId", "batter"), ("nonStrikerPlayerId", "batter"), ("bowlerPlayerId", "bowler")):
                pid = id_map.get(_id(ball.get(key)))
                if pid in players and role not in players[pid]["participant_roles"]:
                    players[pid]["participant_roles"].append(role)
                    players[pid]["source_refs"].append(f"/commentary/{inn}/{index}/{key}")
    return id_map, players, issues


def extract_participation_events(raw_details, commentary_chunks_by_inn, id_map, players):
    results, seen = [], set()
    for source, ball, ref in _event_sources(raw_details, commentary_chunks_by_inn):
        kind = EVENT_TYPES.get(str(source.get("type") or "").upper())
        upstream_replacement = source.get("type") == "PLAYER_REPLACEMENT"
        if upstream_replacement:
            # Code 8 is evidenced in archived IPL 2023 impact-player events.
            competition = (((raw_details.get("match") or {}).get("series") or {}).get("name"))
            kind = "impact_player" if source.get("playerReplacementType") == 8 and competition == "Indian Premier League" else "unknown"
        if kind is None:
            continue
        identities = {}
        for direction in ("incoming", "outgoing"):
            value = source.get(direction + "Player")
            if upstream_replacement:
                value = source.get("player" if direction == "incoming" else "replacingPlayer")
            if isinstance(value, dict):
                value = value.get("player") if isinstance(value.get("player"), dict) else value
                internal, public = _id(value.get("id")), _id(value.get("objectId"))
                pid = id_map.get(internal) if internal is not None else (f"espn_{public}" if public else None)
            else:
                internal = _id(source.get(direction + "PlayerId"))
                pid = id_map.get(internal)
            if pid is not None and pid not in players:
                raise ValueError(f"Unknown {direction} replacement player at {ref}")
            if internal is not None and pid is None:
                raise ValueError(f"Unresolved {direction} replacement source ID {internal} at {ref}")
            identities[direction + "_player_id"] = pid
        event = {"type": kind, "team_id": _id(source.get("teamId")), **identities,
                 "innings_number": source.get("inningNumber"),
                 "source_ball_id": source.get("sourceBallId"),
                 "restrictions": source.get("restrictions") if isinstance(source.get("restrictions"), dict) else None,
                 "source_refs": [ref]}
        # A ball carrying an explicit event is evidence of timing; first performance alone is not.
        if ball is not None:
            event["innings_number"] = event["innings_number"] or ball.get("inningNumber")
            event["source_ball_id"] = event["source_ball_id"] or ball.get("id")
        key = (kind, event["team_id"], identities["incoming_player_id"], identities["outgoing_player_id"],
               event["innings_number"], event["source_ball_id"])
        if key not in seen:
            results.append(event)
            seen.add(key)
    return results


def confirmed_lineups(raw_details, players, participation_events=None):
    teams = [(entry.get("team") or {}).get("name") for entry in (raw_details.get("match") or {}).get("teams") or []]
    lineups = {team: [] for team in teams if team}
    status = {team: "unconfirmed" for team in lineups}
    for group in (((raw_details.get("content") or {}).get("matchPlayers") or {}).get("teamPlayers") or []):
        if group.get("type") != "PLAYING":
            continue
        team = (group.get("team") or {}).get("name")
        entries = [entry for entry in group.get("players") or []
                   if not entry.get("isImpactPlayer") and not entry.get("isConcussionReplacement")]
        pids = [f"espn_{_id((entry.get('player') or {}).get('objectId'))}" for entry in entries]
        source_pids = set(pids)
        ambiguous = False
        # Reconstruct an original XI only from an explicit incoming/outgoing relation.
        for event in participation_events or []:
            incoming, outgoing = event.get("incoming_player_id"), event.get("outgoing_player_id")
            if (event["type"] == "unknown" and outgoing is not None and incoming in source_pids
                    and event.get("team_id") == _id((group.get("team") or {}).get("id"))):
                ambiguous = True
            if (event["type"] in {"impact_player", "concussion_replacement", "historical_supersub", "other_authorized_replacement"}
                    and event.get("team_id") == _id((group.get("team") or {}).get("id"))
                    and incoming in pids and outgoing in pids):
                pids.remove(incoming)
            elif (event["type"] in {"impact_player", "concussion_replacement", "historical_supersub", "other_authorized_replacement"}
                  and event.get("team_id") == _id((group.get("team") or {}).get("id"))
                  and incoming in source_pids and outgoing not in source_pids):
                ambiguous = True
        if not ambiguous and team and len(pids) == 11 and len(set(pids)) == 11 and all(pid in players for pid in pids):
            lineups[team] = [dict(players[pid]) for pid in pids]
            status[team] = "confirmed"
    return lineups, status
