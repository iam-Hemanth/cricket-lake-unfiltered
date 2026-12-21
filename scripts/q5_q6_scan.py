#!/usr/bin/env python3
"""
scripts/q5_q6_scan.py
Read-only scan of the stored raw scorecards for the Q5/Q6 parser fields.

It verifies every catalogued raw bundle against the SHA-256 the catalog
recorded, then reports:

- ``content.innings[*].event``: distinct codes, counts, formats, innings
  numbers, raw ``isDeclared``/``isFollowOn`` presence and the evidence for
  each candidate meaning.
- ``content.innings[*].totalBalls``: innings with a positive integer value.
- The exact raw key and shape of the "Powerplay N: Overs a - b" notes.
- ``match.hasFollowon``: true matches and the repeat innings.

The scan never writes to the lake. Archives are read from ``--raw-dir`` (or
downloaded there when ``--download`` is given) and nothing is uploaded.

Examples:
    python scripts/q5_q6_scan.py --catalog lake_catalog.sqlite --raw-dir raw
    python scripts/q5_q6_scan.py --catalog lake_catalog.sqlite --raw-dir raw \\
        --download --jobs 4 --json-out scan.json
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import json
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import release_store, shard_store, source_facts

POWERPLAY_RE = re.compile(r"Powerplay[^\n]*Overs\s+(\d+)\.(\d+)\s*-\s*(\d+)\.(\d+)", re.IGNORECASE)
POWERPLAY_ANY_RE = re.compile(r"Powerplay", re.IGNORECASE)
OVERS_RANGE_RE = re.compile(r"Overs\s+(\d+)\.(\d+)\s*-\s*(\d+)\.(\d+)", re.IGNORECASE)
BALLS_PER_OVER = {
    "T20": 6, "T20I": 6, "IPL": 6, "OtherT20": 6,
    "ODI": 6, "ListA": 6, "OtherODM": 6,
}
FORMAT_QUOTA_BALLS = {
    "T20": 120, "T20I": 120, "IPL": 120, "OtherT20": 120,
    "ODI": 300, "ListA": 300, "OtherODM": 300,
}


def _payload_bytes(member: bytes) -> bytes:
    if member[:2] == b"\x1f\x8b":
        return gzip.decompress(member)
    return member


def _team_id(inn: dict):
    team = inn.get("team") or {}
    return team.get("id"), team.get("name")


def _event_key(inn: dict) -> str:
    if "event" not in inn:
        return "missing"
    value = inn.get("event")
    if value is None:
        return "null"
    return f"{type(value).__name__}:{value}"


def _dismissal_short(entry: dict) -> str:
    text = entry.get("dismissalText")
    if isinstance(text, dict):
        text = text.get("short")
    return str(text or "").strip().lower()


def _powerplay_strings(node, path=""):
    """Yield (path, string) for every string mentioning Powerplay."""
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}" if path else str(key)
            yield from _powerplay_strings(value, child)
    elif isinstance(node, list):
        for value in node:
            yield from _powerplay_strings(value, f"{path}[]")
    elif isinstance(node, str) and POWERPLAY_ANY_RE.search(node):
        yield path, node


def _shape_path(path: str) -> str:
    # Collapse numeric list indices in paths so the key shape is readable.
    return re.sub(r"\[\d+\]", "[]", path)


def _empty_event_stats():
    return {
        "count": 0,
        "matches": 0,
        "types": Counter(),
        "formats": Counter(),
        "raw_formats": Counter(),
        "innings_numbers": Counter(),
        "has_isDeclared_key": 0,
        "isDeclared_true": 0,
        "has_isFollowOn_key": 0,
        "isFollowOn_true": 0,
        "isSuperOver_true": 0,
        "wickets": Counter(),
        "wickets_eq_10": 0,
        "wickets_lt_10": 0,
        "target_present": 0,
        "runs_ge_target": 0,
        "totalBalls_positive": 0,
        "balls_eq_totalBalls": 0,
        "balls_eq_format_quota": 0,
        "later_same_team_bats": 0,
        "last_innings": 0,
        "bat_yes_all_out": 0,
        "bat_yes_with_notout": 0,
        "absent_hurt": 0,
        "retired_hurt": 0,
        "cond_all_out": 0,
        "cond_declared": 0,
        "cond_target_reached": 0,
        "cond_overs_complete": 0,
        "examples": [],
        "failures": defaultdict(list),
    }


def _innings_evidence(mid, row, inn, index, innings, match_info):
    event_key = _event_key(inn)
    fmt = row["format_bucket"] or "Unknown"
    raw_fmt = match_info.get("format")
    team_id, team_name = _team_id(inn)
    later_same_team = any(
        _team_id(other)[0] == team_id and team_id is not None
        for other in innings[index + 1:]
        if not other.get("isSuperOver")
    )
    runs = inn.get("runs")
    wickets = inn.get("wickets")
    balls = inn.get("balls")
    total_balls = inn.get("totalBalls")
    target = inn.get("target")
    batters = inn.get("inningBatsmen") or []
    bat_yes = [b for b in batters if b.get("battedType") == "yes"]
    bat_yes_out = [b for b in bat_yes if b.get("isOut") is True]
    bat_yes_notout = [b for b in bat_yes if b.get("isOut") is not True]
    absent = sum("absent" in _dismissal_short(b) for b in batters)
    retired = sum("retired" in _dismissal_short(b) for b in batters)
    quota = FORMAT_QUOTA_BALLS.get(fmt)
    total_balls_positive = type(total_balls) is int and total_balls > 0
    target_present = type(target) is int and target > 0
    runs_ge_target = target_present and type(runs) is int and runs >= target
    balls_eq_total = total_balls_positive and type(balls) is int and balls == total_balls
    balls_eq_quota = quota is not None and type(balls) is int and balls == quota
    # "All available batters out": either ten wickets, or the side has no
    # second batter left because of retired/absent hurt. The latter is
    # reviewed from the raw card fields recorded in the evidence examples.
    all_available_out = (
        wickets == 10
        or (type(wickets) is int and wickets < 10
            and len(bat_yes) > 0 and not bat_yes_notout
            and absent + retired > 0)
        or (type(wickets) is int and wickets + absent + retired >= 10)
    )
    overs_complete = (
        type(wickets) is int and wickets < 10
        and not runs_ge_target
        and (balls_eq_total or balls_eq_quota)
    )
    declared_cond = (
        later_same_team
        and not all_available_out
        and not overs_complete
    )
    evidence = {
        "match_id": mid,
        "format": fmt,
        "raw_format": raw_fmt,
        "innings_number": inn.get("inningNumber"),
        "index": index,
        "team_id": team_id,
        "team": team_name,
        "event": inn.get("event", "<missing>"),
        "runs": runs,
        "wickets": wickets,
        "balls": balls,
        "totalBalls": total_balls,
        "target": target,
        "isDeclared": inn.get("isDeclared", "<missing>"),
        "isFollowOn": inn.get("isFollowOn", "<missing>"),
        "isSuperOver": inn.get("isSuperOver"),
        "later_same_team_bats": later_same_team,
        "target_present": target_present,
        "runs_ge_target": runs_ge_target,
        "balls_eq_totalBalls": balls_eq_total,
        "balls_eq_format_quota": balls_eq_quota,
        "bat_yes": len(bat_yes),
        "bat_yes_out": len(bat_yes_out),
        "bat_yes_notout": len(bat_yes_notout),
        "absent_hurt": absent,
        "retired_hurt": retired,
        "all_available_out": all_available_out,
        "cond_all_out": all_available_out,
        "cond_declared": declared_cond,
        "cond_target_reached": runs_ge_target,
        "cond_overs_complete": overs_complete,
    }
    return event_key, evidence


def _powerplay_note_stats(details, row, mid, innings):
    content = details.get("content") or {}
    stats = {
        "notes_present": False,
        "notes_types": Counter(),
        "paths": Counter(),
        "groups_count": 0,
        "innings_count": len(innings),
        "notes": [],
    }
    notes = content.get("notes")
    if notes is None:
        return stats
    stats["notes_present"] = True
    stats["notes_types"][type(notes).__name__] += 1
    if isinstance(notes, dict):
        groups = notes.get("groups")
        if isinstance(groups, list):
            stats["groups_count"] = len(groups)
            for gi, group in enumerate(groups):
                if not isinstance(group, dict):
                    continue
                group_notes = group.get("notes")
                if not isinstance(group_notes, list):
                    continue
                for note in group_notes:
                    if isinstance(note, str) and POWERPLAY_ANY_RE.search(note):
                        stats["notes"].append({
                            "match_id": mid,
                            "format": row["format_bucket"] or "Unknown",
                            "raw_format": details.get("match", {}).get("format"),
                            "group_index": gi,
                            "group_type": group.get("type"),
                            "group_first_note": group_notes[0] if group_notes else None,
                            "note": note,
                            "innings_count": len(innings),
                            "groups_count": len(groups),
                        })
    # Also locate any Powerplay text anywhere else in the card, so the key
    # shape is reported from the data rather than assumed.
    for path, text in _powerplay_strings(content):
        stats["paths"][_shape_path(path)] += 1
    return stats


def _followon_evidence(mid, row, match_info, innings):
    teams = [t.get("team") or {} for t in (match_info.get("teams") or []) if isinstance(t, dict)]
    team_order = [t.get("name") for t in teams]
    regulation = [i for i in innings if not i.get("isSuperOver")]
    ordered = sorted(
        enumerate(regulation),
        key=lambda pair: (
            pair[1].get("inningNumber")
            if type(pair[1].get("inningNumber")) is int and pair[1].get("inningNumber") > 0
            else pair[0] + 1,
            pair[0],
        ),
    )
    ordered_innings = [pair[1] for pair in ordered]
    second_team = _team_id(ordered_innings[1])[0] if len(ordered_innings) > 1 else None
    second_team_name = _team_id(ordered_innings[1])[1] if len(ordered_innings) > 1 else None
    repeat = []
    for pos, inn in enumerate(ordered_innings[2:], 3):
        team_id, team_name = _team_id(inn)
        if team_id is not None and team_id == second_team:
            repeat.append({
                "position": pos,
                "innings_number": inn.get("inningNumber"),
                "team": team_name,
                "runs": inn.get("runs"),
                "wickets": inn.get("wickets"),
                "event": inn.get("event"),
            })
    return {
        "match_id": mid,
        "format": row["format_bucket"] or "Unknown",
        "raw_format": match_info.get("format"),
        "hasFollowon": match_info.get("hasFollowon"),
        "team_order": team_order,
        "second_team": second_team_name,
        "innings": [
            {
                "innings_number": inn.get("inningNumber"),
                "team": _team_id(inn)[1],
                "isSuperOver": inn.get("isSuperOver"),
                "runs": inn.get("runs"),
                "wickets": inn.get("wickets"),
                "event": inn.get("event"),
                "isFollowOn": inn.get("isFollowOn", "<missing>"),
            }
            for inn in innings
        ],
        "repeat_innings": repeat,
    }


def _scan_archive(job):
    archive_name, archive_path, rows = job
    result = {
        "archive": archive_name,
        "matched": 0,
        "mismatched": [],
        "missing": [],
        "errors": [],
        "events": defaultdict(_empty_event_stats),
        "event_matches": defaultdict(set),
        "total_balls": {
            "regular_positive": 0,
            "regular_total": 0,
            "regular_by_format": Counter(),
            "super_positive": 0,
            "super_total": 0,
        },
        "powerplay": {
            "notes_present_matches": 0,
            "notes_missing_matches": 0,
            "notes_types": Counter(),
            "groups_count": Counter(),
            "paths": Counter(),
            "notes": [],
            "first_note_innings": 0,
            "first_note_innings_by_format": Counter(),
            "innings_total_by_format": Counter(),
            "first_note_missing_innings_by_format": Counter(),
            "mapping_examples": [],
        },
        "followon": {
            "values": Counter(),
            "types": Counter(),
            "true_count": 0,
            "true_examples": [],
            "anomalies": [],
        },
        "matches_scanned": 0,
    }
    try:
        members = shard_store.read_pack(archive_path)
    except Exception as exc:
        result["errors"].append(f"archive unreadable: {exc}")
        return result
    grouped = shard_store.members_by_match(shard_store.LAYER_RAW, members)
    for row in rows:
        mid = str(row["match_id"])
        digest = row["raw_sha256"]
        group = grouped.get(mid) or {}
        if f"{mid}/scorecard.json.gz" not in group:
            result["missing"].append(mid)
            continue
        if digest and shard_store.member_digest_for(
            shard_store.LAYER_RAW, mid, group
        ) != digest:
            result["mismatched"].append(mid)
            continue
        result["matched"] += 1
        try:
            details = json.loads(_payload_bytes(group[f"{mid}/scorecard.json.gz"]))
        except Exception as exc:
            result["errors"].append(f"{mid}: scorecard unreadable: {exc}")
            continue
        result["matches_scanned"] += 1
        match_info = details.get("match") or {}
        content = details.get("content") or {}
        innings = content.get("innings") or []
        super_innings = content.get("superOverInnings") or []
        result["total_balls"]["regular_total"] += len(innings)
        result["total_balls"]["super_total"] += len(super_innings)
        for inn in innings:
            total = inn.get("totalBalls")
            if type(total) is int and total > 0:
                result["total_balls"]["regular_positive"] += 1
                result["total_balls"]["regular_by_format"][row["format_bucket"] or "Unknown"] += 1
        for inn in super_innings:
            total = inn.get("totalBalls")
            if type(total) is int and total > 0:
                result["total_balls"]["super_positive"] += 1
        for index, inn in enumerate(innings):
            event_key, evidence = _innings_evidence(
                mid, row, inn, index, innings, match_info
            )
            stats = result["events"][event_key]
            stats["count"] += 1
            result["event_matches"][event_key].add(mid)
            stats["types"][type(inn.get("event")).__name__] += 1
            stats["formats"][row["format_bucket"] or "Unknown"] += 1
            stats["raw_formats"][str(match_info.get("format"))] += 1
            stats["innings_numbers"][str(inn.get("inningNumber"))] += 1
            if "isDeclared" in inn:
                stats["has_isDeclared_key"] += 1
            if inn.get("isDeclared") is True:
                stats["isDeclared_true"] += 1
            if "isFollowOn" in inn:
                stats["has_isFollowOn_key"] += 1
            if inn.get("isFollowOn") is True:
                stats["isFollowOn_true"] += 1
            if inn.get("isSuperOver") is True:
                stats["isSuperOver_true"] += 1
            stats["wickets"][str(inn.get("wickets"))] += 1
            if inn.get("wickets") == 10:
                stats["wickets_eq_10"] += 1
            if type(inn.get("wickets")) is int and inn.get("wickets") < 10:
                stats["wickets_lt_10"] += 1
            if evidence["target_present"]:
                stats["target_present"] += 1
            if evidence["runs_ge_target"]:
                stats["runs_ge_target"] += 1
            if type(inn.get("totalBalls")) is int and inn.get("totalBalls") > 0:
                stats["totalBalls_positive"] += 1
            if evidence["balls_eq_totalBalls"]:
                stats["balls_eq_totalBalls"] += 1
            if evidence["balls_eq_format_quota"]:
                stats["balls_eq_format_quota"] += 1
            if evidence["later_same_team_bats"]:
                stats["later_same_team_bats"] += 1
            if index == len(innings) - 1:
                stats["last_innings"] += 1
            if evidence["bat_yes"] and evidence["bat_yes_notout"] == 0:
                stats["bat_yes_all_out"] += 1
            if evidence["bat_yes_notout"]:
                stats["bat_yes_with_notout"] += 1
            stats["absent_hurt"] += evidence["absent_hurt"]
            stats["retired_hurt"] += evidence["retired_hurt"]
            stats["cond_all_out"] += int(evidence["cond_all_out"])
            stats["cond_declared"] += int(evidence["cond_declared"])
            stats["cond_target_reached"] += int(evidence["cond_target_reached"])
            stats["cond_overs_complete"] += int(evidence["cond_overs_complete"])
            if len(stats["examples"]) < 5:
                stats["examples"].append(evidence)
            for condition in (
                "cond_all_out", "cond_declared",
                "cond_target_reached", "cond_overs_complete",
            ):
                if not evidence[condition] and len(stats["failures"][condition]) < 8:
                    stats["failures"][condition].append(evidence)
        powerplay = _powerplay_note_stats(details, row, mid, innings)
        if powerplay["notes_present"]:
            result["powerplay"]["notes_present_matches"] += 1
        else:
            result["powerplay"]["notes_missing_matches"] += 1
        result["powerplay"]["notes_types"].update(powerplay["notes_types"])
        result["powerplay"]["groups_count"][str(powerplay["groups_count"])] += 1
        result["powerplay"]["paths"].update(powerplay["paths"])
        result["powerplay"]["notes"].extend(powerplay["notes"])
        fmt = row["format_bucket"] or "Unknown"
        if fmt in source_facts.LIMITED_OVERS_BUCKETS:
            mapped = source_facts.powerplay_note_ends(innings, content.get("notes"))
            result["powerplay"]["first_note_innings"] += len(mapped)
            result["powerplay"]["first_note_innings_by_format"][fmt] += len(mapped)
            result["powerplay"]["innings_total_by_format"][fmt] += len(innings)
            result["powerplay"]["first_note_missing_innings_by_format"][fmt] += max(
                0, len(innings) - len(mapped))
            if mapped and len(result["powerplay"]["mapping_examples"]) < 12:
                result["powerplay"]["mapping_examples"].append({
                    "match_id": mid,
                    "format": fmt,
                    "innings_count": len(innings),
                    "note_ends": {str(k): v for k, v in sorted(mapped.items())},
                    "allocated": [i.get("totalBalls") for i in innings],
                    "events": [i.get("event") for i in innings],
                })
        # Follow-on evidence is collected for every match so the missing/null
        # distribution is known, not only the true cases.
        follow = _followon_evidence(mid, row, match_info, innings)
        value = match_info.get("hasFollowon", "<missing>")
        result["followon"]["values"][str(value)] += 1
        result["followon"]["types"][type(match_info.get("hasFollowon")).__name__] += 1
        if value is True:
            result["followon"]["true_count"] += 1
            if len(result["followon"]["true_examples"]) < 10:
                result["followon"]["true_examples"].append(follow)
            if len(follow["repeat_innings"]) != 1 or follow["repeat_innings"][0]["innings_number"] != 3:
                if len(result["followon"]["anomalies"]) < 30:
                    result["followon"]["anomalies"].append(follow)
    return result


def _merge(target, part):
    target["matched"] += part["matched"]
    target["mismatched"].extend(part["mismatched"])
    target["missing"].extend(part["missing"])
    target["errors"].extend(part["errors"])
    target["matches_scanned"] += part["matches_scanned"]
    for key, stats in part["events"].items():
        dst = target["events"].setdefault(key, _empty_event_stats())
        target["event_matches"].setdefault(key, set()).update(part["event_matches"].get(key, set()))
        dst["count"] += stats["count"]
        dst["matches"] = len(target["event_matches"][key])
        for field in (
            "types", "formats", "raw_formats", "innings_numbers", "wickets",
        ):
            dst[field].update(stats[field])
        for field in (
            "has_isDeclared_key", "isDeclared_true", "has_isFollowOn_key",
            "isFollowOn_true", "isSuperOver_true", "wickets_eq_10",
            "wickets_lt_10", "target_present", "runs_ge_target",
            "totalBalls_positive", "balls_eq_totalBalls",
            "balls_eq_format_quota", "later_same_team_bats", "last_innings",
            "bat_yes_all_out", "bat_yes_with_notout", "absent_hurt",
            "retired_hurt", "cond_all_out", "cond_declared",
            "cond_target_reached", "cond_overs_complete",
        ):
            dst[field] += stats[field]
        if len(dst["examples"]) < 8:
            dst["examples"].extend(stats["examples"][:8 - len(dst["examples"])])
        for condition, items in stats["failures"].items():
            room = 12 - len(dst["failures"][condition])
            if room > 0:
                dst["failures"][condition].extend(items[:room])
    target["total_balls"]["regular_positive"] += part["total_balls"]["regular_positive"]
    target["total_balls"]["regular_total"] += part["total_balls"]["regular_total"]
    target["total_balls"]["super_positive"] += part["total_balls"]["super_positive"]
    target["total_balls"]["super_total"] += part["total_balls"]["super_total"]
    target["total_balls"]["regular_by_format"].update(part["total_balls"]["regular_by_format"])
    target["powerplay"]["notes_present_matches"] += part["powerplay"]["notes_present_matches"]
    target["powerplay"]["notes_missing_matches"] += part["powerplay"]["notes_missing_matches"]
    target["powerplay"]["first_note_innings"] += part["powerplay"]["first_note_innings"]
    for field in ("notes_types", "groups_count", "paths", "first_note_innings_by_format",
                  "innings_total_by_format", "first_note_missing_innings_by_format"):
        target["powerplay"][field].update(part["powerplay"][field])
    target["powerplay"]["notes"].extend(part["powerplay"]["notes"])
    if len(target["powerplay"]["mapping_examples"]) < 12:
        room = 12 - len(target["powerplay"]["mapping_examples"])
        target["powerplay"]["mapping_examples"].extend(part["powerplay"]["mapping_examples"][:room])
    target["followon"]["values"].update(part["followon"]["values"])
    target["followon"]["types"].update(part["followon"]["types"])
    target["followon"]["true_count"] += part["followon"]["true_count"]
    if len(target["followon"]["true_examples"]) < 10:
        room = 10 - len(target["followon"]["true_examples"])
        target["followon"]["true_examples"].extend(part["followon"]["true_examples"][:room])
    if len(target["followon"]["anomalies"]) < 30:
        room = 30 - len(target["followon"]["anomalies"])
        target["followon"]["anomalies"].extend(part["followon"]["anomalies"][:room])


def _notes_summary(notes):
    labels = Counter()
    shapes = Counter()
    range_counts = Counter()
    by_format = Counter()
    ranges_by_format = defaultdict(Counter)
    by_format_has_pp1 = Counter()
    by_format_total = Counter()
    multi_range = []
    examples = {}
    for item in notes:
        text = item["note"]
        fmt = item["format"]
        by_format[fmt] += 1
        by_format_total[fmt] += 1
        label = text.split(":", 1)[0].strip()
        labels[label] += 1
        ranges = OVERS_RANGE_RE.findall(text)
        range_counts[str(len(ranges))] += 1
        bpo = BALLS_PER_OVER.get(fmt, 6)
        if len(ranges) == 1:
            a, b, c, d = (int(v) for v in ranges[0])
            end_legal = c * bpo + d
            ranges_by_format[fmt][f"{a}.{b}-{c}.{d}->{end_legal}"] += 1
            if re.search(r"Powerplay\s+1\b", text, re.IGNORECASE) or re.fullmatch(
                r"Powerplay:\s*Overs.*", text.strip(), re.IGNORECASE
            ):
                by_format_has_pp1[fmt] += 1
        elif len(ranges) > 1:
            by_format_has_pp1[fmt] += 1
            multi_range.append({"match_id": item["match_id"], "format": fmt,
                                "group_index": item["group_index"], "note": text})
        shape = re.sub(r"\d+", "N", text)
        shapes[shape] += 1
        examples.setdefault(shape, {
            "match_id": item["match_id"], "format": fmt,
            "group_index": item["group_index"],
            "group_first_note": item["group_first_note"],
            "note": text,
        })
    return {
        "total_notes": len(notes),
        "labels": dict(labels.most_common()),
        "range_counts": dict(range_counts),
        "by_format": dict(by_format),
        "by_format_powerplay1": dict(by_format_has_pp1),
        "ranges_by_format": {k: dict(v.most_common(20)) for k, v in ranges_by_format.items()},
        "shapes": dict(shapes.most_common(20)),
        "multi_range_notes": multi_range[:20],
        "examples": examples,
        "samples": notes[:40],
    }


def _jsonable(result):
    def convert(value):
        if isinstance(value, Counter):
            return dict(value)
        if isinstance(value, defaultdict):
            return {k: convert(v) for k, v in value.items()}
        if isinstance(value, dict):
            return {str(k): convert(v) for k, v in value.items()}
        if isinstance(value, set):
            return sorted(value)
        if isinstance(value, list):
            return [convert(v) for v in value]
        return value
    converted = convert(result)
    converted["powerplay"]["summary"] = _notes_summary(result["powerplay"]["notes"])
    return converted


def _write_markdown(result, path: Path, catalog_path: str):
    events = result["events"]
    lines = []
    lines.append("# Stream P Q5/Q6 raw scan receipt")
    lines.append("")
    lines.append(f"Catalog: `{catalog_path}`")
    lines.append(
        f"Archives opened: {result['archives_opened']} "
        f"(catalogued raw archives: {result['archives_catalogued']})"
    )
    lines.append(
        f"Catalogued raw matches: {result['catalogued_matches']}; "
        f"verified and scanned: {result['matches_scanned']}; "
        f"digest mismatches: {len(result['mismatched'])}; "
        f"missing: {len(result['missing'])}; errors: {len(result['errors'])}"
    )
    if result["mismatched"]:
        lines.append(f"- mismatched match ids: {', '.join(result['mismatched'][:50])}")
    if result["missing"]:
        lines.append(f"- missing match ids: {', '.join(result['missing'][:50])}")
    if result["errors"]:
        lines.append(f"- errors: {', '.join(result['errors'][:20])}")
    lines.append("")
    lines.append("## `content.innings[*].event`")
    lines.append("")
    lines.append(
        "| Code | Innings | Matches | Formats | Wickets=10 | Wickets<10 | "
        "Target reached | Balls=totalBalls | Balls=quota | Same team bats later | "
        "all_out condition | declared condition | target_reached condition | "
        "overs_complete condition | isDeclared true | isFollowOn true |"
    )
    lines.append("| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for code in sorted(events, key=lambda k: (k == "missing", k == "null", k)):
        stats = events[code]
        formats = ", ".join(f"{k}:{v}" for k, v in stats["formats"].most_common())
        lines.append(
            f"| `{code}` | {stats['count']} | {stats['matches']} | {formats} | "
            f"{stats['wickets_eq_10']} | {stats['wickets_lt_10']} | "
            f"{stats['runs_ge_target']} | {stats['balls_eq_totalBalls']} | "
            f"{stats['balls_eq_format_quota']} | {stats['later_same_team_bats']} | "
            f"{stats['cond_all_out']} | {stats['cond_declared']} | "
            f"{stats['cond_target_reached']} | {stats['cond_overs_complete']} | "
            f"{stats['isDeclared_true']} | {stats['isFollowOn_true']} |"
        )
    lines.append("")
    lines.append("### Per-code detail and counterexamples")
    lines.append("")
    for code in sorted(events, key=lambda k: (k == "missing", k == "null", k)):
        stats = events[code]
        lines.append(f"#### `{code}`")
        lines.append("")
        lines.append(
            f"- types: {dict(stats['types'])}; formats: {dict(stats['formats'])}; "
            f"raw formats: {dict(stats['raw_formats'])}"
        )
        lines.append(
            f"- innings numbers: {dict(stats['innings_numbers'])}; "
            f"isSuperOver true: {stats['isSuperOver_true']}; last innings: {stats['last_innings']}"
        )
        lines.append(
            f"- raw keys present: isDeclared={stats['has_isDeclared_key']} "
            f"(true {stats['isDeclared_true']}), isFollowOn={stats['has_isFollowOn_key']} "
            f"(true {stats['isFollowOn_true']})"
        )
        lines.append(
            f"- wickets: {dict(stats['wickets'])}; target present: {stats['target_present']}; "
            f"runs>=target: {stats['runs_ge_target']}"
        )
        lines.append(
            f"- totalBalls positive: {stats['totalBalls_positive']}; "
            f"balls=totalBalls: {stats['balls_eq_totalBalls']}; "
            f"balls=quota: {stats['balls_eq_format_quota']}; "
            f"same team bats later: {stats['later_same_team_bats']}"
        )
        lines.append(
            f"- batters: all bat_yes out={stats['bat_yes_all_out']}, "
            f"has not-out={stats['bat_yes_with_notout']}, "
            f"absent hurt={stats['absent_hurt']}, retired hurt={stats['retired_hurt']}"
        )
        for condition, items in stats["failures"].items():
            if not items:
                continue
            lines.append(f"- fails `{condition}` ({len(items)} recorded):")
            for item in items[:5]:
                lines.append(
                    "  - "
                    f"{item['match_id']} {item['format']} inn {item['innings_number']} "
                    f"{item['team']}: {item['runs']}/{item['wickets']} in {item['balls']} balls, "
                    f"totalBalls={item['totalBalls']}, target={item['target']}, "
                    f"later={item['later_same_team_bats']}, bat_yes={item['bat_yes']}, "
                    f"out={item['bat_yes_out']}, notout={item['bat_yes_notout']}, "
                    f"absent={item['absent_hurt']}, retired={item['retired_hurt']}"
                )
        if stats["examples"]:
            lines.append("- examples:")
            for item in stats["examples"][:3]:
                lines.append(
                    "  - "
                    f"{item['match_id']} {item['format']} inn {item['innings_number']} "
                    f"{item['team']}: {item['runs']}/{item['wickets']} in {item['balls']} balls, "
                    f"totalBalls={item['totalBalls']}, target={item['target']}, "
                    f"later={item['later_same_team_bats']}"
                )
        lines.append("")
    tb = result["total_balls"]
    lines.append("## `content.innings[*].totalBalls`")
    lines.append("")
    lines.append(
        f"- Regular innings total: {tb['regular_total']}; positive integer "
        f"`totalBalls`: {tb['regular_positive']}"
    )
    lines.append(f"- By format: {dict(tb['regular_by_format'])}")
    lines.append(
        f"- Super Over innings total: {tb['super_total']}; positive integer "
        f"`totalBalls`: {tb['super_positive']}"
    )
    lines.append("")
    pp = result["powerplay"]
    summary = pp.get("summary") or _notes_summary(pp["notes"])
    lines.append("## Powerplay notes")
    lines.append("")
    lines.append(
        f"- Matches with `content.notes`: {pp['notes_present_matches']}; "
        f"without: {pp['notes_missing_matches']}"
    )
    lines.append(f"- `content.notes` top-level types: {dict(pp['notes_types'])}")
    lines.append(f"- Notes group counts per match: {dict(pp['groups_count'])}")
    lines.append(f"- Powerplay string paths: {dict(pp['paths'])}")
    lines.append(f"- Powerplay notes found: {summary['total_notes']}")
    lines.append(f"- Labels: {summary['labels']}")
    lines.append(f"- Ranges per note: {summary['range_counts']}")
    lines.append(f"- Notes by format: {summary['by_format']}")
    lines.append(f"- Notes with Powerplay 1 (or unnumbered Powerplay) by format: {summary['by_format_powerplay1']}")
    lines.append(f"- Notes with more than one overs range: {len(summary['multi_range_notes'])}")
    for item in summary["multi_range_notes"][:10]:
        lines.append(f"  - {item['match_id']} {item['format']} group {item['group_index']}: `{item['note']}`")
    lines.append(f"- Ranges by format (end converted with 6-ball over): {summary['ranges_by_format']}")
    lines.append(
        f"- Powerplay 1 note matched to a regulation innings (source_facts.powerplay_note_ends): "
        f"{pp['first_note_innings']} innings"
    )
    lines.append(f"- Matched by format: {dict(pp['first_note_innings_by_format'])}")
    lines.append(f"- Limited-overs innings total by format: {dict(pp['innings_total_by_format'])}")
    lines.append(
        f"- Limited-overs innings with no matched Powerplay 1 note (format fallback): "
        f"{dict(pp['first_note_missing_innings_by_format'])}"
    )
    lines.append("")
    lines.append("### Normalised note shapes")
    lines.append("")
    for shape, count in summary["shapes"].items():
        example = summary["examples"][shape]
        lines.append(
            f"- `{count}x` `{shape}` "
            f"(e.g. {example['match_id']} {example['format']} group {example['group_index']}: "
            f"`{example['note']}`)"
        )
    lines.append("")
    lines.append("### Sample notes")
    lines.append("")
    for item in summary["samples"][:20]:
        lines.append(
            f"- {item['match_id']} {item['format']} group {item['group_index']} "
            f"of {item['groups_count']} (innings {item['innings_count']}): "
            f"`{item['note']}`"
        )
    lines.append("")
    fo = result["followon"]
    lines.append("## `match.hasFollowon`")
    lines.append("")
    lines.append(f"- Values: {dict(fo['values'])}; types: {dict(fo['types'])}")
    lines.append(f"- True matches: {fo['true_count']}")
    lines.append("- True examples:")
    for item in fo["true_examples"]:
        repeat = ", ".join(
            f"inn {r['innings_number']} {r['team']} ({r['runs']}/{r['wickets']}, event {r['event']})"
            for r in item["repeat_innings"]
        ) or "none"
        lines.append(
            f"  - {item['match_id']} {item['format']} teams={item['team_order']} "
            f"second={item['second_team']} repeat={repeat}"
        )
    lines.append(f"- Anomalies (repeat innings not exactly innings 3): {len(fo['anomalies'])}")
    for item in fo["anomalies"][:20]:
        lines.append(
            f"  - {item['match_id']} {item['format']} teams={item['team_order']} "
            f"second={item['second_team']} innings={item['innings']} "
            f"repeat={item['repeat_innings']}"
        )
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--catalog", default="lake_catalog.sqlite",
                        help="Catalog SQLite file (uncompressed)")
    parser.add_argument("--raw-dir", default="raw",
                        help="Directory holding raw_shard_NN.tar.gz / raw_pack_*.tar.gz")
    parser.add_argument("--download", action="store_true",
                        help="Download any catalogued archive missing from --raw-dir")
    parser.add_argument("--repo", default=release_store.DEFAULT_REPO)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--json-out", default=None)
    parser.add_argument("--markdown-out", default=None)
    args = parser.parse_args()

    catalog_path = Path(args.catalog)
    if not catalog_path.exists():
        raise SystemExit(f"Catalog not found: {catalog_path}")
    connection = sqlite3.connect(f"file:{catalog_path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        "SELECT match_id, raw_archive, raw_sha256, format_bucket, format "
        "FROM matches WHERE raw_available = 1 AND raw_archive IS NOT NULL "
        "ORDER BY raw_archive, match_id"
    ).fetchall()
    connection.close()

    by_archive = defaultdict(list)
    for row in rows:
        by_archive[row["raw_archive"]].append(dict(row))
    raw_dir = Path(args.raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    jobs = []
    for archive_name, archive_rows in sorted(by_archive.items()):
        path = raw_dir / archive_name
        if not path.exists():
            if args.download:
                print(f"Downloading {archive_name}", file=sys.stderr)
                release_store.download_asset(args.repo, release_store.RELEASE_RAW,
                                             archive_name, raw_dir)
            else:
                print(f"Missing archive: {archive_name}", file=sys.stderr)
                continue
        jobs.append((archive_name, str(path), archive_rows))

    result = {
        "archives_opened": 0,
        "archives_catalogued": len(by_archive),
        "catalogued_matches": len(rows),
        "matched": 0,
        "matches_scanned": 0,
        "mismatched": [],
        "missing": [],
        "errors": [],
        "events": {},
        "event_matches": {},
        "total_balls": {
            "regular_positive": 0,
            "regular_total": 0,
            "regular_by_format": Counter(),
            "super_positive": 0,
            "super_total": 0,
        },
        "powerplay": {
            "notes_present_matches": 0,
            "notes_missing_matches": 0,
            "notes_types": Counter(),
            "groups_count": Counter(),
            "paths": Counter(),
            "notes": [],
            "first_note_innings": 0,
            "first_note_innings_by_format": Counter(),
            "innings_total_by_format": Counter(),
            "first_note_missing_innings_by_format": Counter(),
            "mapping_examples": [],
        },
        "followon": {
            "values": Counter(),
            "types": Counter(),
            "true_count": 0,
            "true_examples": [],
            "anomalies": [],
        },
    }
    if args.jobs > 1 and len(jobs) > 1:
        with concurrent.futures.ProcessPoolExecutor(max_workers=args.jobs) as pool:
            for part in pool.map(_scan_archive, jobs):
                result["archives_opened"] += 1
                _merge(result, part)
    else:
        for job in jobs:
            result["archives_opened"] += 1
            _merge(result, _scan_archive(job))

    jsonable = _jsonable(result)
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(jsonable, indent=2, ensure_ascii=False, sort_keys=False),
            encoding="utf-8",
        )
    if args.markdown_out:
        _write_markdown(result, Path(args.markdown_out), str(catalog_path))
    print(
        f"Scanned {result['matches_scanned']} verified matches from "
        f"{result['archives_opened']} archives "
        f"(catalogued {result['catalogued_matches']} across "
        f"{result['archives_catalogued']} archives). "
        f"Mismatched {len(result['mismatched'])}, missing {len(result['missing'])}, "
        f"errors {len(result['errors'])}."
    )
    for code in sorted(result["events"]):
        stats = result["events"][code]
        print(
            f"event {code}: {stats['count']} innings, "
            f"cond_all_out={stats['cond_all_out']}, "
            f"cond_declared={stats['cond_declared']}, "
            f"cond_target_reached={stats['cond_target_reached']}, "
            f"cond_overs_complete={stats['cond_overs_complete']}"
        )
    print(
        f"totalBalls positive: {result['total_balls']['regular_positive']} "
        f"of {result['total_balls']['regular_total']} regular innings"
    )
    print(f"Powerplay notes: {len(result['powerplay']['notes'])}")
    print(f"hasFollowon true: {result['followon']['true_count']}")
    return 0 if not (result["mismatched"] or result["missing"] or result["errors"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
