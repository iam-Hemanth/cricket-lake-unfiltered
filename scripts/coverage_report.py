#!/usr/bin/env python3
"""
scripts/coverage_report.py
Offline coverage report for the batched data-wave parser change (W3).

Builds a sample of stored raw bundles through the shared builder and reports,
per item, the share of matches/deliveries/players that carry the new value:
Q1 boundary, Q2 full name, Q3 pool/qualifier stage, X1 date of birth, X3
captain and keeper. It also builds the Q4 schedule-only records from a pack
when one is given. Read-only: nothing is uploaded or written outside --out.

Usage:
  python scripts/coverage_report.py \
      --catalog ~/cricstats-work/datawave-20261210/lake_catalog.sqlite \
      --shards ~/cricstats-work/datawave-20261210/shards \
      --years 2001-2011,2026 \
      --q4-pack /tmp/q4inspect/datawave_q4_pack_20261209T175518Z.tar.gz \
      --out docs/coverage/datawave_w3.md
"""
from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
import tarfile
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from src import schedule_only  # noqa: E402
from src.builder import (  # noqa: E402
    PARSER_VERSION, References, build_match, build_schedule_only_match,
)
from src.commentary import load_raw_match_payloads  # noqa: E402

_YEAR_TOKEN = None


def parse_years(value: str) -> set[int]:
    years: set[int] = set()
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            years.update(range(int(lo), int(hi) + 1))
        else:
            years.add(int(part))
    return years


def catalog_targets(path: Path, years: set[int]) -> dict[str, str]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    rows = {
        str(mid): date
        for mid, date in connection.execute(
            "SELECT match_id, match_date FROM matches WHERE gender='male'")
        if date and int(date[:4]) in years
    }
    connection.close()
    return rows


def catalog_all_ids(path: Path) -> set[str]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    ids = {str(mid) for (mid,) in connection.execute("SELECT match_id FROM matches")}
    connection.close()
    return ids


def _member_blob(tar: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    handle = tar.extractfile(member)
    return handle.read() if handle else b""


def build_q4(pack: Path, known_ids: set[str]) -> dict:
    counts = Counter()
    with tarfile.open(pack, "r:gz") as tar:
        for member in tar:
            if not member.isfile() or not member.name.endswith("/schedule.json.gz"):
                continue
            try:
                data = json.loads(gzip.decompress(_member_blob(tar, member)))
            except (json.JSONDecodeError, OSError):
                continue
            for entry in (data.get("content") or {}).get("matches") or []:
                if not isinstance(entry, dict):
                    continue
                counts["listed"] += 1
                match_id = str(entry.get("objectId") or entry.get("id") or "")
                if match_id in known_ids:
                    counts["already_in_lake"] += 1
                    continue
                if not schedule_only.is_no_play(entry):
                    counts["not_a_result"] += 1
                    continue
                counts["candidates"] += 1
                result = build_schedule_only_match(match_id, entry, References())
                if result.ok:
                    counts["records"] += 1
                    counts[f"result:{result.match['outcome']['result']}"] += 1
                else:
                    counts["failed"] += 1
    return dict(counts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--shards", required=True)
    parser.add_argument("--years", default="2001-2011,2026")
    parser.add_argument("--q4-pack", default=None)
    parser.add_argument("--out", required=True)
    parser.add_argument("--max-matches", type=int, default=0)
    args = parser.parse_args()

    years = parse_years(args.years)
    targets = catalog_targets(Path(args.catalog), years)
    print(f"targets in years {sorted(years)}: {len(targets)}", file=sys.stderr)

    references = References()
    totals = Counter()
    per_year = defaultdict(Counter)
    seen: set[str] = set()

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        stop = False
        for shard in sorted(Path(args.shards).glob("raw_shard_*.tar.gz")):
            staged: set[str] = set()
            with tarfile.open(shard, "r:gz") as tar:
                for member in tar:
                    if not member.isfile() or "/" not in member.name:
                        continue
                    mid, name = member.name.split("/", 1)
                    if mid not in targets or mid in seen or "/" in name:
                        continue
                    if not name.endswith(".json.gz"):
                        continue
                    blob = _member_blob(tar, member)
                    if blob[:2] != b"\x1f\x8b":
                        blob = gzip.compress(blob)
                    target = work / mid / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(blob)
                    staged.add(mid)
            for mid in sorted(staged):
                if args.max_matches and totals["built"] >= args.max_matches:
                    stop = True
                    break
                seen.add(mid)
                details, chunks, error = load_raw_match_payloads(work / mid)
                if error or not details:
                    totals["payload_error"] += 1
                    continue
                result = build_match(mid, details, chunks, references)
                year = targets[mid][:4]
                if not result.ok:
                    totals["failed"] += 1
                    per_year[year]["failed"] += 1
                    continue
                match = result.match
                totals["built"] += 1
                per_year[year]["built"] += 1
                deliveries = [d for inn in match.get("innings") or []
                              for ov in inn.get("overs") or []
                              for d in ov.get("deliveries") or []]
                totals["deliveries"] += len(deliveries)
                per_year[year]["deliveries"] += len(deliveries)
                for delivery in deliveries:
                    if delivery.get("boundary") == "four":
                        totals["four"] += 1
                        per_year[year]["four"] += 1
                    elif delivery.get("boundary") == "six":
                        totals["six"] += 1
                        per_year[year]["six"] += 1
                conflicts = sum(
                    1 for note in (match.get("meta") or {}).get("normalization_notes") or []
                    if note.get("rule_id") == "conflicting_boundary_flags")
                totals["boundary_conflicts"] += conflicts
                players = match.get("players") or {}
                totals["players"] += len(players)
                totals["players_named"] += sum(1 for p in players.values() if p.get("name"))
                totals["players_dob"] += sum(1 for p in players.values() if p.get("date_of_birth"))
                roles = match.get("team_roles") or {}
                if roles and all(
                        team.get("captain_id") and team.get("keeper_id")
                        for team in roles.values()):
                    totals["captain_and_keeper"] += 1
                    per_year[year]["captain_and_keeper"] += 1
                if ((match.get("meta") or {}).get("match_group") or "").startswith("Pool"):
                    totals["pool_group"] += 1
                stage = (match.get("meta") or {}).get("match_stage") or ""
                if stage.startswith("Qualifier"):
                    totals["qualifier_stage"] += 1
            if stop:
                break

    q4 = build_q4(Path(args.q4_pack), catalog_all_ids(Path(args.catalog))) if args.q4_pack else None

    def pct(part, whole):
        return f"{100.0 * part / whole:.2f}%" if whole else "—"

    lines = [
        "# Data-wave W3 coverage report (offline)",
        "",
        f"Parser `{PARSER_VERSION}`. Built {totals['built']} stored matches for "
        f"years {sorted(years)}; {totals['failed']} failed to build, "
        f"{totals['payload_error']} payload errors.",
        "",
        "| Item | Coverage |",
        "| --- | --- |",
        f"| Q1 boundary (four) | {totals['four']} deliveries "
        f"({pct(totals['four'], totals['deliveries'])} of {totals['deliveries']}) |",
        f"| Q1 boundary (six) | {totals['six']} deliveries "
        f"({pct(totals['six'], totals['deliveries'])}) |",
        f"| Q1 conflicting flags | {totals['boundary_conflicts']} deliveries |",
        f"| Q2 full name | {totals['players_named']}/{totals['players']} players named "
        f"({pct(totals['players_named'], totals['players'])}) |",
        f"| X1 date of birth | {totals['players_dob']}/{totals['players']} players "
        f"({pct(totals['players_dob'], totals['players'])}) |",
        f"| X3 captain+keeper | {totals['captain_and_keeper']}/{totals['built']} matches "
        f"({pct(totals['captain_and_keeper'], totals['built'])}) |",
        f"| Q3 pool groups | {totals['pool_group']} matches |",
        f"| Q3 qualifier stages | {totals['qualifier_stage']} matches |",
        "",
    ]
    if q4 is not None:
        lines += [
            "## Q4 schedule-only records",
            "",
            f"- listed matches: {q4.get('listed', 0)} "
            f"({q4.get('already_in_lake', 0)} already in the lake, "
            f"{q4.get('not_a_result', 0)} not a no-play result)",
            f"- candidates: {q4.get('candidates', 0)}",
            f"- records built: {q4.get('records', 0)} "
            f"(no result {q4.get('result:no result', 0)}, "
            f"walkover {q4.get('result:walkover', 0)}, "
            f"cancelled {q4.get('result:cancelled', 0)})",
            f"- failed: {q4.get('failed', 0)}",
            "",
        ]
    lines += ["## Per year", "",
              "| Year | Built | Failed | Deliveries | Fours | Sixes | Captain+keeper |",
              "| ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for year in sorted(per_year):
        row = per_year[year]
        lines.append(f"| {year} | {row['built']} | {row['failed']} | "
                     f"{row['deliveries']} | {row['four']} | {row['six']} | "
                     f"{row['captain_and_keeper']} |")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"totals": dict(totals), "q4": q4, "out": str(out)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
