from decimal import Decimal, InvalidOperation
import re

"""Keep scorecard-only facts apart from ball-level attribution."""

# Confirmed by the all-shard scan (scripts/q5_q6_scan.py, 21 Dec 2026):
#   1 = all_out, 2 = declared, 3 = target_reached, 5 = overs_complete.
# Code 4 (10 abandoned/empty FC innings) and every missing/null/unknown code
# stay unknown rather than guessed.
END_EVENT_CODES = {
    1: "all_out",
    2: "declared",
    3: "target_reached",
    5: "overs_complete",
}

#: The four limited-overs buckets the Q6 phase rule covers.
LIMITED_OVERS_BUCKETS = frozenset({"T20", "T20I", "IPL", "ODI"})
T20_BUCKETS = frozenset({"T20", "T20I", "IPL"})

#: Format fallback powerplay length in legal balls, used only when the
#: innings has no usable Powerplay 1 note.
FORMAT_POWERPLAY_BALLS = {"T20": 36, "T20I": 36, "IPL": 36, "ODI": 60}

#: Full-innings legal-ball quota for the death-phase split when the innings
#: reports no totalBalls allocation.
FORMAT_FULL_QUOTA = {"T20": 120, "T20I": 120, "IPL": 120, "ODI": 300}

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


def dismissal_text(entry):
    text=entry.get('dismissalText') or ''
    return str(text.get('short') or '' if isinstance(text,dict) else text).strip().lower()


def scorecard_snapshot(source):
    extras=source.get('extras') if isinstance(source.get('extras'),dict) else {}
    snap={k:source.get(k) for k in ('runs','wickets','balls','penalties')}
    snap.update({k:source.get(k,extras.get(k)) for k in ('wides','noballs','byes','legbyes')})
    snap['timed_out']=sum(dismissal_text(p)=='timed out' for p in source.get('inningBatsmen') or [])
    return snap


def innings_penalty(deliveries,source):
    """An explicit unallocated penalty needs complete source totals/ball coverage."""
    declared=source.get('penalties')
    covered=sum(d['extras'].get('penalty',0) for d in deliveries)
    amount=0;status='not_reported'
    if declared is not None and (type(declared) is not int or declared<0):
        return {'innings_penalty_runs':0,'penalty_adjustment_status':'needs_review'}
    if declared is not None:
        status='none'
        remaining=declared-covered
        if remaining<0:
            status='needs_review'
        elif remaining:
            legal=sum(d['is_legal'] for d in deliveries)
            runs=sum(d['runs']['total'] for d in deliveries)
            if source.get('balls')==legal and source.get('runs')==runs+remaining:
                amount=remaining;status='source_backed'
            else:status='needs_review'
    return {'innings_penalty_runs':amount,'penalty_adjustment_status':status}


def canonical_marker(source_actual, over_number, ball_number, unique_marker):
    try:
        source=Decimal(source_actual)
        if (source.is_finite() and source==source.to_integral_value() and source>=0
                and type(over_number) is int and over_number==int(source)+1
                and ball_number==1 and Decimal(str(unique_marker))==source+Decimal('0.01')):
            return f'{int(source)}.1'
    except (InvalidOperation,ValueError,TypeError):
        pass
    return source_actual


def source_only_timed_out(deliveries,scorecard):
    reported=scorecard.get('timed_out') or 0
    recorded=sum(str(w.get('kind') or '').strip().lower()=='timed out'
                 for d in deliveries for w in d.get('wickets') or [])
    return max(0,reported-recorded)


def end_event(source):
    """Map the raw innings ``event`` code through the confirmed scan table."""
    code = source.get("event")
    if type(code) is int:
        return END_EVENT_CODES.get(code, "unknown")
    return "unknown"


def positive_integer(value):
    return value if type(value) is int and value > 0 else None


def allocated_legal_balls(source):
    """The raw innings ``totalBalls`` when it is a positive integer."""
    return positive_integer(source.get("totalBalls"))


def allocation_source(source):
    return "scorecard.totalBalls" if allocated_legal_balls(source) is not None else "unknown"


def batter_boundaries(source):
    """Per-batter raw card fours/sixes for batters who batted.

    Missing raw values stay null, never zero.
    """
    result = []
    for entry in source.get("inningBatsmen") or []:
        if not isinstance(entry, dict) or entry.get("battedType") != "yes":
            continue
        player = entry.get("player") if isinstance(entry.get("player"), dict) else {}
        public = player.get("objectId")
        public = public if type(public) is int and public > 0 else None
        fours = entry.get("fours")
        sixes = entry.get("sixes")
        result.append({
            "player_id": f"espn_{public}" if public is not None else None,
            "fours": fours if type(fours) is int and fours >= 0 else None,
            "sixes": sixes if type(sixes) is int and sixes >= 0 else None,
        })
    return result


def _norm_text(value):
    text = _TAG_RE.sub(" ", str(value or "")).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return _SPACE_RE.sub(" ", text).strip()


def _team_identifiers(team):
    if not isinstance(team, dict):
        return set()
    values = set()
    for key in ("name", "longName", "abbreviation", "unofficialName"):
        token = _norm_text(team.get(key))
        if len(token) >= 2:
            values.add(token)
    slug = team.get("slug")
    if isinstance(slug, str) and slug.strip():
        token = _norm_text(slug.replace("-", " "))
        if len(token) >= 2:
            values.add(token)
    return values


def _mentions_token(text, token):
    if not token:
        return False
    return re.search(r"(?:^| )" + re.escape(token) + r"(?: |$)", text) is not None


def _header_innings_index(note_text, tokens):
    """Return the innings index a short innings-header note names, or None."""
    text = note_text.strip(" :")
    if not text:
        return None
    team_part = None
    match = re.fullmatch(r"(?:the )?innings of (.+)", text)
    if match:
        team_part = match.group(1)
    else:
        match = re.fullmatch(r"(.+?)\s+(?:1st|2nd|3rd|4th|first|second|third|fourth)?\s*innings", text)
        if match:
            team_part = match.group(1)
            team_part = re.sub(r"\s+(?:1st|2nd|3rd|4th|first|second|third|fourth)$", "", team_part)
    if not team_part:
        return None
    matches = [
        index for index, values in enumerate(tokens)
        if any(_mentions_token(team_part, value) for value in values)
    ]
    return matches


def parse_powerplay_end(note, balls_per_over=6):
    """Parse the legal-ball end of a Powerplay 1 note, or None.

    Handles the stored "Powerplay [1]: Overs a.b - c.d" forms (plus the
    integer-overs, balls and bare-range variants found by the scan). Second
    and third powerplay notes and batting/bowling/fielding powerplays are
    rejected: this field is only the first (mandatory) powerplay.
    """
    if not isinstance(note, str):
        return None
    text = _SPACE_RE.sub(" ", _TAG_RE.sub(" ", note).lower()).strip()
    if "powerplay" not in text:
        return None
    if re.search(r"\b(?:batting|bowling|fielding)\s+powerplay\b", text):
        return None
    if (re.search(r"powerplay\s*[23](?!\d)", text)
            or re.search(r"powerplay\s*(?:2nd|3rd|second|third)\b", text)
            or re.search(r"\b(?:2nd|3rd|second|third)\s+powerplay\b", text)):
        return None

    # Overs a.b - c.d (or - c), including "over 0.1 until 6.0".
    match = re.search(
        r"(?:overs?\s*)?(\d+)\.(\d+)\s*(?:-|to|until)\s*(?:overs?\s*)?(\d+)(?:\.(\d+))?",
        text,
    )
    if match:
        a, b, c, d = match.groups()
        a, b, c = int(a), int(b), int(c)
        d = int(d) if d is not None else 0
        if (a, b) in ((0, 1), (1, 0)) and 0 <= d <= balls_per_over:
            end = c * balls_per_over + d
            if end > 0:
                return end

    # Integer overs range: "Overs 1 - 6", "overs 1 to 6".
    match = re.search(r"overs?\s*(\d+)\s*(?:-|to|until)\s*(\d+)", text)
    if match:
        a, c = int(match.group(1)), int(match.group(2))
        if a in (0, 1) and c > 0:
            return c * balls_per_over

    # Legal-ball range: "Balls 1 - 25".
    match = re.search(r"balls?\s*(\d+)\s*(?:-|to|until)\s*(\d+)", text)
    if match:
        a, c = int(match.group(1)), int(match.group(2))
        if a == 1 and c > 0:
            return c

    # Bare range: "Powerplay1 - 0.1 - 5.6 overs" or "Powerplay 1-6 overs".
    match = re.search(
        r"(?:^|\s)(\d+)\.(\d+)\s*(?:-|to|until)\s*(?:overs?\s*)?(\d+)(?:\.(\d+))?",
        text,
    )
    if match:
        a, b, c, d = match.groups()
        a, b, c = int(a), int(b), int(c)
        d = int(d) if d is not None else 0
        if (a, b) in ((0, 1), (1, 0)) and 0 <= d <= balls_per_over:
            end = c * balls_per_over + d
            if end > 0:
                return end
    match = re.search(r"(\d+)\s*-\s*(\d+)\s*overs\b", text)
    if match:
        a, c = int(match.group(1)), int(match.group(2))
        if a == 1 and c > 0:
            return c * balls_per_over
    return None


def powerplay_note_ends(innings, notes, balls_per_over=6):
    """Map each regulation innings index to its Powerplay 1 legal-ball end.

    Notes live at ``content.notes.groups[].notes[]``. The groups are not one
    per innings (they can be per day, per innings, or hold pre-match/super
    over blocks), so the note stream is walked in order: short innings
    headers switch the current innings, and a new first-powerplay note
    advances to the next unassigned innings when a group carries both
    innings' notes together.
    """
    result = {}
    if not isinstance(innings, list) or not innings:
        return result
    groups = notes.get("groups") if isinstance(notes, dict) else None
    if not isinstance(groups, list):
        return result
    tokens = [_team_identifiers((inn or {}).get("team") or {}) for inn in innings]
    current = 0
    assigned_text = {}

    def next_unassigned(index):
        while index < len(innings) and index in result:
            index += 1
        return index if index < len(innings) else None

    for group in groups:
        if not isinstance(group, dict):
            continue
        for note in group.get("notes") or []:
            if not isinstance(note, str):
                continue
            text = _norm_text(note)
            if not text:
                continue
            if text.startswith("super over"):
                current = None
                continue
            if "innings" in text:
                matches = _header_innings_index(text, tokens)
                if matches:
                    if current is None:
                        current = next_unassigned(matches[0])
                    elif current not in matches:
                        later = [index for index in matches if index > current]
                        if later:
                            current = next_unassigned(later[0])
                    continue
            end = parse_powerplay_end(note, balls_per_over)
            if end is None:
                continue
            if current is None:
                current = next_unassigned(0)
            if current is None:
                continue
            if current not in result:
                result[current] = end
                assigned_text[current] = text
                continue
            if assigned_text.get(current) == text:
                continue
            nxt = next_unassigned(current + 1)
            if nxt is not None:
                current = nxt
                result[current] = end
                assigned_text[current] = text
    return result


def phase_context(format_bucket, playing_format, allocated_balls, powerplay_balls):
    """The legal-ball clock context for non-Hundred delivery phases."""
    if playing_format == "multi_day":
        return {"mode": "neutral"}
    # Outside the four Q6 limited-overs buckets keep the old fixed-overs
    # fallback value (`neutral`); only their metadata stays unknown.
    if format_bucket not in LIMITED_OVERS_BUCKETS:
        return {"mode": "neutral"}
    if powerplay_balls is None:
        return {"mode": "unknown"}
    allocation = allocated_balls if allocated_balls else FORMAT_FULL_QUOTA[format_bucket]
    # Keep the current full-innings split: T20 death starts after 15 of 20
    # overs (last quarter); ODI death starts after 40 of 50 overs (last fifth).
    if format_bucket in T20_BUCKETS:
        death_start = allocation - allocation // 4
    else:
        death_start = allocation - allocation // 5
    return {"mode": "clock", "powerplay_balls": powerplay_balls,
            "death_start": death_start}


def delivery_phase(legal_before, context):
    mode = context.get("mode")
    if mode == "neutral":
        return "neutral"
    if mode == "clock":
        if legal_before < context["powerplay_balls"]:
            return "powerplay"
        if legal_before >= context["death_start"]:
            return "death"
        return "middle"
    return "unknown"
