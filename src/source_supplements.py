"""Reviewed per-match source supplements (H6).

The lake's data comes from ESPN only, with one narrow exception approved by
the owner on 21 December 2026: a missing ball may be filled from a third-party
source (ICC or Cricbuzz) through a reviewed per-match supplement in
``src/source_supplements/<match_id>.json``.  The rules live in AGENTS.md and
H6(a) of the held-matches fix plan.

Every failure raises.  A supplement is never skipped silently:

* only the allow-listed match ids may have a supplement file;
* only ``1449663`` may use ``replace_innings_commentary``; every other file is
  fill-only and may not overwrite or duplicate an ESPN delivery position;
* every source name and every delivery actor must resolve to one ESPN player
  in the stored scorecard;
* the evidence must carry the cited source, URL, read date, source id, quoted
  text, extract hash and the stored ESPN scorecard snapshot/hash;
* after the merge the innings totals, extras, legal balls, wickets, fall of
  wickets and every batter and bowler figure must equal the raw ESPN
  scorecard exactly.  The few documented residuals approved with H6(b) must
  be declared explicitly in the supplement and match the actual difference
  exactly; any undeclared mismatch raises.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src import hundred, source_facts

SUPPLEMENTS_DIR = Path(__file__).resolve().parent / "source_supplements"

ALLOWED_MATCH_IDS = frozenset({
    "1162727", "1321305", "1539736", "1449663", "1212541",
    "1174238", "66357", "65252", "238194", "256615", "223335",
})
REPLACE_ALLOWED_MATCH_IDS = frozenset({"1449663"})

MODES = ("fill_missing_deliveries", "replace_innings_commentary")

REQUIRED_EVIDENCE_FIELDS = (
    "source_name", "source_url", "read_date", "quoted_text",
    "extract", "extract_sha256", "espn_scorecard_snapshot",
    "espn_scorecard_sha256",
)
REQUIRED_SOURCE_FIELDS = (
    "source_name", "source_url", "read_date", "quoted_text",
    "extract", "extract_sha256",
)
REQUIRED_DELIVERY_FIELDS = (
    "overNumber", "ballNumber", "oversActual", "oversUnique",
    "bowlerPlayerId", "nonStrikerPlayerId", "batsmanRuns", "totalRuns",
    "wides", "noballs", "byes", "legbyes", "penalties",
    "isFour", "isSix", "isWicket", "dismissalType", "outPlayerId",
)

DISMISSAL_KIND_MAP = {
    1: "caught", 2: "bowled", 3: "lbw", 4: "run out", 5: "stumped",
    6: "hit wicket", 7: "handled the ball", 8: "obstructing the field",
    9: "hit the ball twice", 10: "timed out", 11: "retired out",
    13: "retired hurt",
}
NON_DISMISSAL_KINDS = {"retired hurt", "retired not out"}
BOWLER_DISMISSAL_KINDS = {
    "caught", "caught and bowled", "bowled", "lbw", "stumped", "hit wicket",
}


class SourceSupplementError(ValueError):
    """A reviewed source supplement failed validation or reconciliation."""


@dataclass
class SupplementApplication:
    deliveries: List[dict]
    provenance: Optional[dict] = None


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha256_hex(value: Any) -> str:
    if isinstance(value, bytes):
        payload = value
    else:
        payload = canonical_json(value)
    return hashlib.sha256(payload).hexdigest()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SourceSupplementError(message)


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_number(value: Any) -> bool:
    return type(value) in (int, float)


def _non_empty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _validate_quoted_text(value: Any, where: str) -> None:
    if isinstance(value, str):
        _require(bool(value.strip()), f"{where}: quoted_text is empty")
        return
    _require(isinstance(value, dict) and value, f"{where}: quoted_text must be a non-empty object or string")
    _require(
        any(_non_empty_text(item) for item in value.values()),
        f"{where}: quoted_text has no quoted text",
    )


def _validate_source_evidence(evidence: dict, where: str, require_scorecard: bool) -> List[dict]:
    """Validate one source block and return its provenance records."""
    required = REQUIRED_EVIDENCE_FIELDS if require_scorecard else REQUIRED_SOURCE_FIELDS
    for field in required:
        _require(field in evidence, f"{where}: missing evidence field {field!r}")
    _require(_non_empty_text(evidence.get("source_name")), f"{where}: source_name is missing")
    url = evidence.get("source_url")
    _require(_non_empty_text(url) and str(url).startswith(("http://", "https://")),
             f"{where}: source_url is missing or not a URL")
    read_date = evidence.get("read_date")
    _require(isinstance(read_date, str), f"{where}: read_date is missing")
    try:
        date.fromisoformat(read_date)
    except ValueError as exc:
        raise SourceSupplementError(f"{where}: read_date is not an ISO date: {read_date!r}") from exc

    icc_id = evidence.get("icc_game_id")
    cricbuzz_id = evidence.get("cricbuzz_match_id")
    _require(
        (_is_int(icc_id) and icc_id > 0) or (_is_int(cricbuzz_id) and cricbuzz_id > 0),
        f"{where}: evidence needs icc_game_id and/or cricbuzz_match_id",
    )
    _validate_quoted_text(evidence.get("quoted_text"), where)

    extract = evidence.get("extract")
    _require(extract not in (None, "", {}, []), f"{where}: extract is missing")
    extract_hash = evidence.get("extract_sha256")
    _require(isinstance(extract_hash, str) and len(extract_hash) == 64,
             f"{where}: extract_sha256 is missing or malformed")
    actual_hash = sha256_hex(extract)
    _require(
        actual_hash == extract_hash,
        f"{where}: extract_sha256 mismatch: recorded {extract_hash}, actual {actual_hash}",
    )

    if require_scorecard:
        snapshot = evidence.get("espn_scorecard_snapshot")
        _require(isinstance(snapshot, dict) and snapshot,
                 f"{where}: espn_scorecard_snapshot is missing")
        scorecard_hash = evidence.get("espn_scorecard_sha256")
        _require(isinstance(scorecard_hash, str) and len(scorecard_hash) == 64,
                 f"{where}: espn_scorecard_sha256 is missing or malformed")

    return [{
        "source_name": evidence["source_name"],
        "source_url": evidence["source_url"],
        "read_date": read_date,
        "icc_game_id": icc_id if _is_int(icc_id) else None,
        "cricbuzz_match_id": cricbuzz_id if _is_int(cricbuzz_id) else None,
    }]


def _validate_evidence(supplement: dict, raw_details: dict, scorecard_innings: dict,
                       match_id: str) -> List[dict]:
    evidence = supplement.get("evidence")
    _require(isinstance(evidence, dict), f"supplement {match_id}: evidence is missing")
    sources = _validate_source_evidence(evidence, f"supplement {match_id} evidence", True)

    expected_snapshot = source_facts.scorecard_snapshot(scorecard_innings)
    _require(
        evidence.get("espn_scorecard_snapshot") == expected_snapshot,
        f"supplement {match_id}: espn_scorecard_snapshot does not match the stored ESPN scorecard",
    )
    expected_scorecard_hash = sha256_hex(raw_details)
    _require(
        evidence.get("espn_scorecard_sha256") == expected_scorecard_hash,
        f"supplement {match_id}: espn_scorecard_sha256 does not match the stored ESPN scorecard",
    )

    additional = evidence.get("additional_sources")
    if additional is not None:
        _require(isinstance(additional, list), f"supplement {match_id}: additional_sources must be a list")
        for index, extra in enumerate(additional):
            _require(isinstance(extra, dict), f"supplement {match_id}: additional_sources[{index}] must be an object")
            sources.extend(_validate_source_evidence(
                extra, f"supplement {match_id} additional_sources[{index}]", False
            ))
    return sources


def _scorecard_players(raw_details: dict) -> Tuple[Dict[int, set], Dict[int, set], Dict[str, set]]:
    """Index the stored ESPN scorecard's players by internal id and name."""
    by_id: Dict[int, set] = {}
    object_ids: Dict[int, set] = {}
    by_name: Dict[str, set] = {}

    def add(player: Any) -> None:
        if not isinstance(player, dict):
            return
        internal = player.get("id")
        if not _is_int(internal):
            return
        object_id = player.get("objectId")
        by_id.setdefault(internal, set())
        if _is_int(object_id):
            by_id[internal].add(object_id)
            object_ids.setdefault(internal, set()).add(object_id)
        else:
            object_ids.setdefault(internal, set())
        for key in ("name", "longName", "mobileName", "indexName", "battingName", "fieldingName"):
            name = player.get(key)
            if _non_empty_text(name):
                by_name.setdefault(name.strip().casefold(), set()).add(internal)

    content = (raw_details or {}).get("content") or {}
    for group in (content.get("matchPlayers") or {}).get("teamPlayers") or []:
        for entry in group.get("players") or []:
            add(entry.get("player") if isinstance(entry, dict) else None)
    for inn in list(content.get("innings") or []) + list(content.get("superOverInnings") or []):
        for entry in inn.get("inningBatsmen") or []:
            add((entry or {}).get("player"))
            for fielder in (entry or {}).get("dismissalFielders") or []:
                add((fielder or {}).get("player"))
        for entry in inn.get("inningBowlers") or []:
            add((entry or {}).get("player"))
        for entry in inn.get("inningFallOfWickets") or []:
            add((entry or {}).get("dismissalBatsman"))
    return by_id, object_ids, by_name


def _validate_player_map(supplement: dict, raw_details: dict, match_id: str) -> None:
    by_id, object_ids, by_name = _scorecard_players(raw_details)
    player_map = supplement.get("player_map")
    _require(isinstance(player_map, dict), f"supplement {match_id}: player_map must be an object")

    for source_name, mapped_id in player_map.items():
        _require(_non_empty_text(source_name), f"supplement {match_id}: player_map has an empty name")
        _require(_is_int(mapped_id), f"supplement {match_id}: player_map[{source_name!r}] is not an ESPN player id")
        _require(
            mapped_id in by_id,
            f"supplement {match_id}: player_map[{source_name!r}] -> {mapped_id} is not in the stored ESPN scorecard",
        )
        _require(
            len(object_ids.get(mapped_id) or set()) == 1,
            f"supplement {match_id}: player_map[{source_name!r}] -> {mapped_id} is ambiguous in the stored ESPN scorecard",
        )

    for index, delivery in enumerate(supplement.get("deliveries") or []):
        where = f"supplement {match_id} delivery {index + 1}"
        for id_key, name_key in (
            ("batterPlayerId", "source_batter"),
            ("bowlerPlayerId", "source_bowler"),
            ("nonStrikerPlayerId", "source_non_striker"),
            ("outPlayerId", "source_out_batter"),
        ):
            source_name = delivery.get(name_key)
            if source_name is None:
                continue
            _require(_non_empty_text(source_name), f"{where}: {name_key} is empty")
            _require(
                source_name in player_map,
                f"{where}: source name {source_name!r} has no reviewed player_map entry",
            )
            _require(
                player_map[source_name] == delivery.get(id_key),
                f"{where}: player_map[{source_name!r}] = {player_map[source_name]} "
                f"does not match {id_key} = {delivery.get(id_key)}",
            )

        for id_key in ("batterPlayerId", "bowlerPlayerId"):
            value = delivery.get(id_key)
            _require(_is_int(value), f"{where}: {id_key} must be an ESPN player id")
            _require(
                value in by_id and len(object_ids.get(value) or set()) == 1,
                f"{where}: {id_key} {value!r} does not resolve to one stored ESPN scorecard player",
            )
        non_striker = delivery.get("nonStrikerPlayerId")
        if non_striker is not None:
            _require(_is_int(non_striker), f"{where}: nonStrikerPlayerId must be an ESPN player id or null")
            _require(
                non_striker in by_id and len(object_ids.get(non_striker) or set()) == 1,
                f"{where}: nonStrikerPlayerId {non_striker!r} does not resolve to one stored ESPN scorecard player",
            )
        out_player = delivery.get("outPlayerId")
        if out_player is not None:
            _require(_is_int(out_player), f"{where}: outPlayerId must be an ESPN player id or null")
            _require(
                out_player in by_id and len(object_ids.get(out_player) or set()) == 1,
                f"{where}: outPlayerId {out_player!r} does not resolve to one stored ESPN scorecard player",
            )


def _validate_deliveries(supplement: dict, match_id: str) -> List[dict]:
    deliveries = supplement.get("deliveries")
    _require(isinstance(deliveries, list) and deliveries,
             f"supplement {match_id}: deliveries must be a non-empty list")
    normalized = []
    seen_ids = set()
    for index, delivery in enumerate(deliveries):
        where = f"supplement {match_id} delivery {index + 1}"
        _require(isinstance(delivery, dict), f"{where}: must be an object")
        _require(
            "batterPlayerId" in delivery or "batsmanPlayerId" in delivery,
            f"{where}: missing delivery field 'batterPlayerId'",
        )
        for field in REQUIRED_DELIVERY_FIELDS:
            _require(field in delivery, f"{where}: missing delivery field {field!r}")
        _require(_is_int(delivery["overNumber"]) and delivery["overNumber"] >= 1,
                 f"{where}: invalid overNumber")
        _require(_is_int(delivery["ballNumber"]) and delivery["ballNumber"] >= 1,
                 f"{where}: invalid ballNumber")
        _require(_is_number(delivery["oversActual"]) and delivery["oversActual"] >= 0,
                 f"{where}: invalid oversActual")
        _require(_is_number(delivery["oversUnique"]) and delivery["oversUnique"] >= 0,
                 f"{where}: invalid oversUnique")
        for field in ("batsmanRuns", "totalRuns", "wides", "noballs", "byes", "legbyes", "penalties"):
            _require(_is_int(delivery[field]) and delivery[field] >= 0,
                     f"{where}: invalid {field}")
        for field in ("isFour", "isSix", "isWicket"):
            _require(isinstance(delivery[field], bool), f"{where}: {field} must be boolean")
        if delivery["isWicket"]:
            _require(_is_int(delivery["dismissalType"]), f"{where}: wicket needs dismissalType")
            _require(_is_int(delivery["outPlayerId"]), f"{where}: wicket needs outPlayerId")
        else:
            _require(delivery["dismissalType"] is None, f"{where}: non-wicket has dismissalType")
            _require(delivery["outPlayerId"] is None, f"{where}: non-wicket has outPlayerId")
        ball_id = delivery.get("id")
        _require(ball_id not in (None, ""), f"{where}: missing id")
        _require(ball_id not in seen_ids, f"{where}: duplicate delivery id {ball_id!r}")
        seen_ids.add(ball_id)

        ball = dict(delivery)
        if "batterPlayerId" in ball:
            ball["batsmanPlayerId"] = ball.pop("batterPlayerId")
        normalized.append(ball)
    return normalized


def _position(ball: dict) -> Tuple[Any, Any, bool, bool]:
    return (
        ball.get("overNumber"),
        str(ball.get("oversActual")),
        bool(ball.get("wides")),
        bool(ball.get("noballs")),
    )


def _sort_key(ball: dict) -> Any:
    return (
        ball.get("oversUnique") if ball.get("oversUnique") is not None else (
            ball.get("ballNumber") if ball.get("ballNumber") is not None else (
                ball.get("oversActual") or 0
            )
        )
    )


def _merge(supplement: dict, match_id: str, raw_balls: List[dict], supplement_balls: List[dict]) -> List[dict]:
    mode = supplement["mode"]
    if mode == "replace_innings_commentary":
        _require(match_id in REPLACE_ALLOWED_MATCH_IDS,
                 f"supplement {match_id}: replace_innings_commentary is only allowed for {sorted(REPLACE_ALLOWED_MATCH_IDS)}")
        merged = [dict(ball) for ball in supplement_balls]
    else:
        existing_positions = {}
        for ball in raw_balls:
            position = _position(ball)
            existing_positions[position] = ball
        supplement_positions = set()
        for ball in supplement_balls:
            position = _position(ball)
            _require(position not in supplement_positions,
                     f"supplement {match_id}: duplicate supplement delivery position {position}")
            supplement_positions.add(position)
            _require(position not in existing_positions,
                     f"supplement {match_id}: fill_missing_deliveries would overwrite or duplicate "
                     f"existing ESPN delivery position {position}")
            existing_ids = {b.get("id") for b in raw_balls}
            _require(ball.get("id") not in existing_ids,
                     f"supplement {match_id}: duplicate existing ESPN delivery id {ball.get('id')!r}")
        merged = [dict(ball) for ball in raw_balls] + [dict(ball) for ball in supplement_balls]

    merged.sort(key=_sort_key)

    # Fill cumulative running totals on supplemented deliveries from the merged
    # sequence so the constructor's advisory counter follows the real innings.
    supplement_ids = {ball.get("id") for ball in supplement_balls}
    running = 0
    for ball in merged:
        running += int(ball.get("totalRuns") or 0)
        if ball.get("id") in supplement_ids:
            ball["totalInningRuns"] = running
    return merged


def _normalize_runs(ball: dict, match_meta: dict) -> Tuple[int, Dict[str, int], int]:
    def quantity(key: str) -> int:
        value = ball.get(key)
        value = 0 if value is None else value
        if not _is_int(value) or value < 0:
            raise SourceSupplementError(f"Invalid run component {key}: {value!r}")
        return value

    batter = quantity("batsmanRuns")
    extras = {
        "wides": quantity("wides"),
        "noballs": quantity("noballs"),
        "byes": quantity("byes"),
        "legbyes": quantity("legbyes"),
        "penalty": quantity("penalties"),
    }
    component_total = batter + sum(extras.values())
    total = ball.get("totalRuns")
    if total is None:
        total = component_total
    if not _is_int(total) or total < 0:
        raise SourceSupplementError(f"Invalid total run component: {total!r}")
    dates = match_meta.get("dates") or []
    other_extras = sum(value for name, value in extras.items() if name != "noballs")
    rule_pack = hundred.ruleset(match_meta.get("season"), dates[0] if dates else None, match_meta.get("competition"))
    if (total != component_total and extras["noballs"] == 1
            and rule_pack and rule_pack["no_ball_penalty_runs"] == 2
            and total - batter - other_extras == 2):
        extras["noballs"] = 2
        component_total += 1
    if total != component_total:
        raise SourceSupplementError(
            f"Run component mismatch at {ball.get('oversActual')}: "
            f"source total {total} != components {component_total}"
        )
    return batter, extras, total


def _derive_innings(balls: List[dict], match_meta: dict, balls_per_over: int) -> dict:
    derived = {
        "runs": 0, "balls": 0, "wickets": 0,
        "wides": 0, "noballs": 0, "byes": 0, "legbyes": 0, "penalties": 0,
        "batters": {}, "bowlers": {}, "fow": [],
        "over_bowler": {},
    }
    seen_dismissed = set()
    running_runs = 0
    for ball in balls:
        batter_runs, extras, total = _normalize_runs(ball, match_meta)
        batter_id = ball.get("batsmanPlayerId")
        bowler_id = ball.get("bowlerPlayerId")
        if batter_id is None or bowler_id is None:
            raise SourceSupplementError(f"Supplement delivery missing batter or bowler at {ball.get('oversActual')}")
        derived["runs"] += total
        running_runs += total
        is_legal = not (extras["wides"] or extras["noballs"])
        derived["balls"] += int(is_legal)
        for key in ("wides", "noballs", "byes", "legbyes", "penalty"):
            target = "penalties" if key == "penalty" else key
            derived[target] += extras[key]

        batter = derived["batters"].setdefault(batter_id, {"runs": 0, "balls": 0, "fours": 0, "sixes": 0})
        batter["runs"] += batter_runs
        if not extras["wides"]:
            batter["balls"] += 1
        if ball.get("isFour") is True:
            batter["fours"] += 1
        if ball.get("isSix") is True:
            batter["sixes"] += 1

        bowler = derived["bowlers"].setdefault(
            bowler_id, {"balls": 0, "conceded": 0, "wickets": 0, "wides": 0, "noballs": 0, "maidens": 0}
        )
        bowler["balls"] += int(is_legal)
        bowler["conceded"] += batter_runs + extras["wides"] + extras["noballs"]
        bowler["wides"] += int(extras["wides"] > 0)
        bowler["noballs"] += int(extras["noballs"] > 0)

        over = ball.get("overNumber")
        over_entry = derived["over_bowler"].setdefault(
            over, {"bowler_id": bowler_id, "legal": 0, "conceded": 0, "mixed": False}
        )
        if over_entry["bowler_id"] != bowler_id:
            over_entry["mixed"] = True
        over_entry["legal"] += int(is_legal)
        over_entry["conceded"] += batter_runs + extras["wides"] + extras["noballs"]

        if ball.get("isWicket"):
            out_id = ball.get("outPlayerId") or batter_id
            kind = DISMISSAL_KIND_MAP.get(ball.get("dismissalType"), "unknown")
            if out_id in seen_dismissed and kind not in NON_DISMISSAL_KINDS:
                continue
            if out_id and kind not in NON_DISMISSAL_KINDS:
                seen_dismissed.add(out_id)
            if kind in NON_DISMISSAL_KINDS:
                continue
            derived["wickets"] += 1
            if kind in BOWLER_DISMISSAL_KINDS:
                bowler["wickets"] += 1
            derived["fow"].append({
                "wicket_number": derived["wickets"],
                "runs": running_runs,
                "overs": float(ball.get("oversActual")),
                "batter_id": out_id,
            })

    for entry in derived["over_bowler"].values():
        if not entry["mixed"] and entry["legal"] == balls_per_over and entry["conceded"] == 0:
            derived["bowlers"][entry["bowler_id"]]["maidens"] += 1
    return derived


def _compare(card: Any, derived: Any, key: str, mismatches: Dict[str, Tuple[Any, Any]]) -> None:
    if card is None:
        return
    if _is_number(card) and _is_number(derived):
        equal = abs(float(card) - float(derived)) < 1e-9
    else:
        equal = card == derived
    if not equal:
        mismatches[key] = (card, derived)


def _reconcile(merged: List[dict], scorecard_innings: dict, match_meta: dict,
               match_id: str, disclosed_residuals: List[dict]) -> None:
    balls_per_over = scorecard_innings.get("ballsPerOver") or 6
    derived = _derive_innings(merged, match_meta, balls_per_over)
    snapshot = source_facts.scorecard_snapshot(scorecard_innings)
    mismatches: Dict[str, Tuple[Any, Any]] = {}

    for field in ("runs", "wickets", "balls", "wides", "noballs", "byes", "legbyes", "penalties"):
        _compare(snapshot.get(field), derived[field], f"innings.{field}", mismatches)

    card_fow = [
        entry for entry in (scorecard_innings.get("inningFallOfWickets") or [])
        if entry.get("fowType") in (None, 1)
    ]
    if len(card_fow) != len(derived["fow"]):
        mismatches["fow.count"] = (len(card_fow), len(derived["fow"]))
    for index, (card_entry, got) in enumerate(zip(card_fow, derived["fow"]), 1):
        _compare(card_entry.get("fowWicketNum"), got["wicket_number"], f"fow.{index}.wicket_number", mismatches)
        _compare(card_entry.get("fowRuns"), got["runs"], f"fow.{index}.runs", mismatches)
        _compare(card_entry.get("fowOvers"), got["overs"], f"fow.{index}.overs", mismatches)
        _compare((card_entry.get("dismissalBatsman") or {}).get("id"), got["batter_id"],
                 f"fow.{index}.batter_id", mismatches)

    for entry in scorecard_innings.get("inningBatsmen") or []:
        player_id = (entry.get("player") or {}).get("id")
        if not _is_int(player_id):
            continue
        card_figures = {k: entry.get(k) for k in ("runs", "balls", "fours", "sixes")}
        if all(value is None for value in card_figures.values()):
            continue
        got = derived["batters"].get(player_id, {"runs": 0, "balls": 0, "fours": 0, "sixes": 0})
        for field in ("runs", "balls", "fours", "sixes"):
            _compare(card_figures[field], got[field], f"batter.{player_id}.{field}", mismatches)

    for entry in scorecard_innings.get("inningBowlers") or []:
        player_id = (entry.get("player") or {}).get("id")
        if not _is_int(player_id):
            continue
        card_figures = {k: entry.get(k) for k in ("balls", "conceded", "wickets", "wides", "noballs", "maidens")}
        got = derived["bowlers"].get(
            player_id, {"balls": 0, "conceded": 0, "wickets": 0, "wides": 0, "noballs": 0, "maidens": 0}
        )
        for field in ("balls", "conceded", "wickets", "wides", "noballs", "maidens"):
            _compare(card_figures[field], got[field], f"bowler.{player_id}.{field}", mismatches)

    declared: Dict[str, Tuple[Any, Any]] = {}
    for index, residual in enumerate(disclosed_residuals or []):
        where = f"supplement {match_id} disclosed_residuals[{index}]"
        _require(isinstance(residual, dict), f"{where}: must be an object")
        key = residual.get("key")
        _require(_non_empty_text(key), f"{where}: missing key")
        _require("card" in residual and "derived" in residual, f"{where}: needs card and derived values")
        _require(_non_empty_text(residual.get("reason")), f"{where}: needs a reason")
        _require(key not in declared, f"{where}: duplicate residual key {key!r}")
        declared[key] = (residual["card"], residual["derived"])

    undeclared = []
    for key, (card_value, derived_value) in sorted(mismatches.items()):
        if key in declared:
            expected_card, expected_derived = declared[key]
            if (card_value == expected_card and derived_value == expected_derived):
                continue
            undeclared.append(
                f"{key}: card {card_value} != derived {derived_value} "
                f"(declared residual expected card {expected_card}, derived {expected_derived})"
            )
        else:
            undeclared.append(f"{key}: card {card_value} != derived {derived_value}")
    for key, (expected_card, expected_derived) in declared.items():
        if key not in mismatches:
            undeclared.append(f"{key}: declared residual does not match any actual difference")
    if undeclared:
        raise SourceSupplementError(
            f"supplement {match_id}: reconciliation mismatch against the raw ESPN scorecard: "
            + "; ".join(undeclared)
        )


def load_supplement(match_id: str, directory: Optional[Path] = None) -> Optional[dict]:
    """Load and structurally validate a supplement file for one match."""
    match_id = str(match_id)
    base = Path(directory) if directory is not None else SUPPLEMENTS_DIR
    path = base / f"{match_id}.json"
    if not path.exists():
        if match_id in ALLOWED_MATCH_IDS:
            raise SourceSupplementError(f"supplement {match_id}: expected file {path} is missing")
        return None
    if match_id not in ALLOWED_MATCH_IDS:
        raise SourceSupplementError(
            f"supplement {match_id}: match id is not in the reviewed allow-list"
        )
    raw_bytes = path.read_bytes()
    try:
        supplement = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SourceSupplementError(f"supplement {match_id}: invalid JSON: {exc}") from exc
    _require(isinstance(supplement, dict), f"supplement {match_id}: root must be an object")
    _require(supplement.get("match_id") == match_id,
             f"supplement {match_id}: file match_id does not match {match_id!r}")
    _require(_is_int(supplement.get("innings")) and supplement["innings"] >= 1,
             f"supplement {match_id}: innings must be a positive integer")
    mode = supplement.get("mode")
    _require(mode in MODES, f"supplement {match_id}: invalid mode {mode!r}")
    if mode == "replace_innings_commentary":
        _require(match_id in REPLACE_ALLOWED_MATCH_IDS,
                 f"supplement {match_id}: replace_innings_commentary is only allowed for {sorted(REPLACE_ALLOWED_MATCH_IDS)}")
    _require(isinstance(supplement.get("player_map"), dict),
             f"supplement {match_id}: player_map is missing")
    residuals = supplement.get("disclosed_residuals", [])
    _require(isinstance(residuals, list), f"supplement {match_id}: disclosed_residuals must be a list")
    supplement["_supplement_sha256"] = hashlib.sha256(raw_bytes).hexdigest()
    return supplement


def apply_supplement(
    match_id: str,
    innings_number: int,
    raw_balls: List[dict],
    scorecard_innings: dict,
    raw_details: dict,
    match_meta: Optional[dict] = None,
    directory: Optional[Path] = None,
) -> SupplementApplication:
    """Apply a reviewed supplement to one innings, or return it unchanged.

    The function is called once per innings, after raw-commentary dedupe/sort
    and before the over loop.  Any validation or reconciliation failure raises.
    """
    match_id = str(match_id)
    supplement = load_supplement(match_id, directory=directory)
    if supplement is None:
        return SupplementApplication(deliveries=raw_balls, provenance=None)
    if supplement["innings"] != int(innings_number):
        return SupplementApplication(deliveries=raw_balls, provenance=None)

    match_meta = match_meta or {}
    _require(supplement.get("match_id") == match_id,
             f"supplement {match_id}: match_id mismatch")
    sources = _validate_evidence(supplement, raw_details, scorecard_innings, match_id)
    _validate_player_map(supplement, raw_details, match_id)
    supplement_balls = _validate_deliveries(supplement, match_id)
    merged = _merge(supplement, match_id, raw_balls, supplement_balls)
    _reconcile(merged, scorecard_innings, match_meta, match_id,
               supplement.get("disclosed_residuals") or [])

    mode = supplement["mode"]
    provenance = {
        "mode": mode,
        "supplement_sha256": supplement["_supplement_sha256"],
        "sources": sources,
        "deliveries": len(supplement_balls),
    }
    return SupplementApplication(deliveries=merged, provenance=provenance)
