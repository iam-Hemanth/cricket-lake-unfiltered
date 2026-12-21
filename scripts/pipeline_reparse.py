#!/usr/bin/env python3
"""
scripts/pipeline_reparse.py
Rebuild matches from the stored raw payloads, without touching the network.

The raw layer holds the complete evidence of every fetch, so a parser change
can be applied to the whole lake offline. This script finds the matches whose
stored build used a different parser version, rebuilds them through the
shared builder, and publishes the result.

There is no network access here at all. A parser bug is fixed by changing the
code and running this, never by fetching the matches again.

A run is either one process (the original path, used when no chunk or phase
flag is given) or three phases run by ``reparse.yml``:

``--plan``
    Select the targets and split them into a fixed matrix of chunks. The
    catalog snapshot is left in the work directory for the rebuild jobs.

``--chunk-index N --chunk-size S --delta-dir DIR``
    Rebuild one chunk from the shared catalog snapshot and write its built
    pack plus a catalog-row delta. Nothing is uploaded to a release.

``--merge --deltas-dir DIR``
    Apply every chunk's row delta to the catalog once, upload the built packs
    and the catalog (with the optimistic timestamp check), and write the same
    summary the single-process path writes.
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from src import catalog_db, release_store, schedule_only, shard_store  # noqa: E402
from src.builder import (  # noqa: E402
    PARSER_VERSION, SCHEMA_VERSION, References, build_match, build_schedule_only_match,
)
from src.catalog_fields import extract_catalog_metadata  # noqa: E402
from src.commentary import load_raw_match_payloads  # noqa: E402
from src.completeness import failure_maturity  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)
logger = logging.getLogger("reparse")

#: The number of parallel rebuild chunks the plan splits targets into.
CHUNK_COUNT = 20


def load_references(repo_root: Path = REPO_ROOT) -> References:
    """Load the venue-to-country mapping."""
    venue_path = repo_root / "data" / "venue_to_country.json"
    venue_map = {}
    if venue_path.exists():
        venue_map = json.loads(venue_path.read_text(encoding="utf-8"))

    return References(venue_map=venue_map)


def _stamp(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _parse_now(value: Optional[str]) -> datetime:
    """Parse an explicit run timestamp, or use the current UTC time."""
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def chunk_pack_name(stamp: str, chunk_index: int) -> str:
    """The built pack name for one chunk of a parallel reparse."""
    return shard_store.pack_name(
        shard_store.LAYER_BUILT, f"{stamp}-c{int(chunk_index):02d}"
    )


def select_targets(
    connection,
    target_parser_version: str,
    match_ids: Optional[str] = None,
    force: bool = False,
    limit: Optional[int] = None,
) -> List[str]:
    """The matches this run will rebuild."""
    if match_ids:
        ids = [m.strip() for m in match_ids.split(",") if m.strip()]
        return ids[:limit] if limit else ids
    if force:
        ids = catalog_db.select_publishable(connection)
        return ids[:limit] if limit else ids
    return catalog_db.select_stale_parser(connection, target_parser_version, limit=limit)


def q4_schedule_entries(repo: str, workdir: Path) -> Dict[str, tuple]:
    """The latest Q4 series-schedule pack, flattened to match id -> (series id, entry).

    The pack is the evidence for schedule-only records: matches ESPN lists
    without a scorecard. The member directory carries the stats-engine series
    id the existing matches are keyed on (the payload only carries the
    consumer objectId). The latest pack wins; an absent pack means this lake
    predates the Q4 fetch and nothing is imported.
    """
    assets = [
        asset for asset in release_store.list_assets(repo, release_store.RELEASE_RAW)
        if str(asset.get("name") or "").startswith("datawave_q4_pack_")
        and str(asset.get("name") or "").endswith(".tar.gz")
    ]
    if not assets:
        return {}
    latest = sorted(assets, key=lambda asset: str(asset.get("name")))[-1]
    pack = release_store.download_asset(
        repo, release_store.RELEASE_RAW, str(latest["name"]), workdir / "q4",
    )
    entries: Dict[str, tuple] = {}
    with tarfile.open(pack, "r:gz") as tar:
        for member in tar:
            if not member.isfile() or not member.name.endswith("/schedule.json.gz"):
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            try:
                series_id = int(member.name.split("/")[0])
            except ValueError:
                series_id = None
            try:
                data = json.loads(gzip.decompress(handle.read()))
            except (json.JSONDecodeError, OSError):
                continue
            for entry in (data.get("content") or {}).get("matches") or []:
                if not isinstance(entry, dict):
                    continue
                match_id = str(entry.get("objectId") or entry.get("id") or "")
                if match_id and match_id not in entries:
                    entries[match_id] = (series_id, entry)
    return entries


# ---------------------------------------------------------------------------
# Catalog snapshot
# ---------------------------------------------------------------------------

def _open_catalog(
    args: argparse.Namespace,
    workdir: Path,
    want_updated_at: bool = False,
):
    """Load the catalog snapshot for this run.

    Returns the connection and the remote catalog asset's ``updated_at`` as
    read at open time, or None when the catalog was supplied locally. The
    value guards the final catalog upload against another run publishing in
    the meantime.
    """
    catalog_path = Path(args.catalog) if args.catalog else workdir / "lake_catalog.sqlite.gz"
    catalog_updated_at = None
    if catalog_path.exists():
        connection = catalog_db.load_catalog_gz(catalog_path)
        if args.catalog is None and want_updated_at:
            asset = release_store.find_asset(
                args.repo, release_store.RELEASE_CATALOG, "lake_catalog.sqlite.gz"
            )
            catalog_updated_at = asset.get("updated_at") if asset else None
    else:
        asset = release_store.find_asset(
            args.repo, release_store.RELEASE_CATALOG, "lake_catalog.sqlite.gz"
        )
        catalog_updated_at = asset.get("updated_at") if asset else None
        release_store.download_asset(
            args.repo, release_store.RELEASE_CATALOG,
            "lake_catalog.sqlite.gz", workdir,
        )
        connection = catalog_db.load_catalog_gz(catalog_path)
    return connection, catalog_updated_at


def _serialize_fields(fields: Dict[str, Any]) -> Dict[str, Any]:
    """Make the upsert arguments JSON-safe (only now_utc is a datetime)."""
    out = dict(fields)
    now = out.get("now_utc")
    if isinstance(now, datetime):
        out["now_utc"] = now.astimezone(timezone.utc).isoformat()
    return out


def _deserialize_fields(fields: Dict[str, Any]) -> Dict[str, Any]:
    """Restore the upsert arguments read from a delta file."""
    out = dict(fields)
    now = out.get("now_utc")
    if isinstance(now, str):
        out["now_utc"] = datetime.fromisoformat(now)
    return out


# ---------------------------------------------------------------------------
# Plan phase
# ---------------------------------------------------------------------------

def build_plan_payload(
    targets: List[str],
    chunk_count: int,
    now: datetime,
    target_parser_version: str,
    catalog_updated_at: Optional[str],
    match_ids: Optional[str],
    force: bool,
    limit: Optional[int],
    dry_run: bool,
) -> Dict[str, Any]:
    """The plan JSON shared by the rebuild and merge jobs."""
    count = max(1, int(chunk_count))
    chunk_size = max(1, (len(targets) + count - 1) // count) if targets else 1
    chunks = list(range(count))
    stamp = _stamp(now)
    return {
        "targeted": len(targets),
        "target_parser_version": target_parser_version,
        "chunk_count": count,
        "chunk_size": chunk_size,
        "chunks": chunks,
        "matrix": {"chunk": chunks},
        "stamp": stamp,
        "now_utc": now.isoformat(),
        "catalog_updated_at": catalog_updated_at,
        "match_ids": match_ids or "",
        "force": bool(force),
        "limit": limit,
        "dry_run": bool(dry_run),
        # Kept for the old --dry-run summary shape.
        "would_rebuild": len(targets),
        "sample": targets[:20],
    }


def run_plan(args: argparse.Namespace, workdir: Path) -> int:
    connection, catalog_updated_at = _open_catalog(
        args, workdir, want_updated_at=True,
    )
    try:
        targets = select_targets(
            connection, args.target_parser_version,
            args.match_ids, args.force, args.limit,
        )
    finally:
        connection.close()

    now = _parse_now(args.now)
    plan = build_plan_payload(
        targets, args.chunks or CHUNK_COUNT, now,
        args.target_parser_version, catalog_updated_at,
        args.match_ids, args.force, args.limit, args.dry_run,
    )
    plan_path = workdir / "reparse_plan.json"
    plan_path.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    logger.info(
        "Planned %s matches in %s chunks of %s",
        plan["targeted"], plan["chunk_count"], plan["chunk_size"],
    )
    print(json.dumps(plan, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Rebuild phase
# ---------------------------------------------------------------------------

def _rebuild_targets(
    connection,
    targets: List[str],
    workdir: Path,
    repo: str,
    force: bool,
    references: References,
    now: datetime,
    built_pack: str,
    include_q4: bool,
) -> Dict[str, Any]:
    """Materialize the targets' raw payloads and rebuild them.

    Each row that changes the catalog records the exact arguments passed to
    ``upsert_fetch_and_build`` in a delta row, so the merge job can apply it
    to the shared snapshot and get the same result as a single run.
    """
    # The raw payloads come from the release the catalog names. Only the
    # archives the targets actually live in are downloaded.
    archive_dir = workdir / "archives"
    archive_dir.mkdir(parents=True, exist_ok=True)
    targets_by_archive = shard_store.catalog_targets(
        connection, targets, shard_store.LAYER_RAW
    )
    for archive in sorted(targets_by_archive):
        target = archive_dir / archive
        if not target.exists():
            try:
                release_store.download_asset(
                    repo, release_store.RELEASE_RAW, archive, archive_dir
                )
            except Exception as exc:
                logger.warning("Could not download %s: %s", archive, exc)

    materialized = shard_store.materialize_from_catalog(
        connection, targets, archive_dir, workdir / "raw", shard_store.LAYER_RAW
    )
    logger.info(
        "Materialized %s raw bundles (%s missing, %s mismatched)",
        len(materialized["extracted"]), len(materialized["missing"]),
        len(materialized["mismatched"]),
    )

    rebuilt: Dict[str, bytes] = {}
    rows: List[Dict[str, Any]] = []
    failures: List[Dict[str, str]] = []
    updated_rows = 0
    for index, match_id in enumerate(materialized["extracted"], 1):
        existing = catalog_db.get_match(connection, match_id)
        if existing is None:
            failures.append({"match_id": match_id, "error": "Not in catalog"})
            continue
        attempts = int(existing["fetch_attempts"] or 0)
        match_dir = workdir / "raw" / match_id
        details, chunks, error = load_raw_match_payloads(match_dir)
        if error or not details:
            failures.append({"match_id": match_id, "error": f"Payload error: {error}"})
            continue
        result = build_match(
            match_id, details, chunks, references, refresh_attempts=attempts,
        )

        common = {
            "raw_archive": existing["raw_archive"],
            "raw_sha256": existing["raw_sha256"],
            "raw_fetched_at": existing["raw_fetched_at"],
            "parser_version": PARSER_VERSION,
            "schema_version": SCHEMA_VERSION,
            "force_rebuild": force,
            "now_utc": now,
        }
        if not result.ok:
            maturity, next_refresh = failure_maturity(details, attempts, now)
            fields = dict(common)
            fields.update({
                "validation_tier": "failed",
                "completeness_gaps": [],
                "maturity_state": maturity,
                "next_refresh_at": next_refresh,
                "failure_kind": result.failure_kind or "construction_error",
                "error": result.error,
            })
            catalog_db.upsert_fetch_and_build(connection, match_id, **fields)
            error_text = result.error or "Build failed"
            failures.append({"match_id": match_id, "error": error_text})
            rows.append({
                "match_id": match_id,
                "outcome": "failed",
                "built_archive": None,
                "built_sha256": None,
                "fields": _serialize_fields(fields),
                "error": error_text,
            })
            updated_rows += 1
            continue

        payload = json.dumps(result.match, indent=2, ensure_ascii=False).encode("utf-8")
        rebuilt[match_id] = payload
        digest = shard_store.member_digest(payload)
        identity, index_meta = extract_catalog_metadata(result.match)
        fields = dict(common)
        fields.update({
            "built_archive": built_pack,
            "built_sha256": digest,
            "validation_tier": result.tier,
            "completeness_gaps": result.completeness.gaps if result.completeness else [],
            "maturity_state": (
                result.completeness.maturity_state if result.completeness else "settled"
            ),
            "next_refresh_at": (
                result.completeness.next_refresh_at if result.completeness else None
            ),
            "failure_kind": None,
            "error": None,
            "identity": identity,
            "index_meta": index_meta,
        })
        catalog_db.upsert_fetch_and_build(connection, match_id, **fields)
        rows.append({
            "match_id": match_id,
            "outcome": "rebuilt",
            "built_archive": built_pack,
            "built_sha256": digest,
            "fields": _serialize_fields(fields),
            "error": None,
        })
        updated_rows += 1

    # Q4: schedule-only records for matches ESPN lists without a scorecard.
    # Only definite no-play outcomes are admitted (a postponed fixture is not
    # a result), and a match already in the catalog is never overwritten from
    # here: the pack only adds the records the lake is missing. A targeted
    # --match-ids reparse stays offline and does not import the pack.
    q4_added = 0
    if include_q4:
        for match_id, (series_id, entry) in q4_schedule_entries(repo, workdir).items():
            if not schedule_only.is_no_play(entry):
                continue
            if catalog_db.get_match(connection, match_id) is not None:
                continue
            result = build_schedule_only_match(
                match_id, entry, references, source_series_id=series_id)
            if not result.ok:
                failures.append({"match_id": match_id,
                                 "error": result.error or "Schedule-only build failed"})
                continue
            payload = json.dumps(result.match, indent=2, ensure_ascii=False).encode("utf-8")
            rebuilt[match_id] = payload
            digest = shard_store.member_digest(payload)
            identity, index_meta = extract_catalog_metadata(result.match)
            fields = {
                "built_archive": built_pack,
                "built_sha256": digest,
                "parser_version": PARSER_VERSION,
                "schema_version": SCHEMA_VERSION,
                "validation_tier": "abandoned",
                "completeness_gaps": [],
                "maturity_state": "settled",
                "failure_kind": None,
                "error": None,
                "identity": identity,
                "index_meta": index_meta,
                "now_utc": now,
            }
            catalog_db.upsert_fetch_and_build(connection, match_id, **fields)
            rows.append({
                "match_id": match_id,
                "outcome": "schedule_only",
                "built_archive": built_pack,
                "built_sha256": digest,
                "fields": _serialize_fields(fields),
                "error": None,
            })
            q4_added += 1
    logger.info("Imported %s schedule-only Q4 records", q4_added)

    return {
        "rebuilt": rebuilt,
        "rows": rows,
        "failures": failures,
        "updated_rows": updated_rows,
        "q4_added": q4_added,
    }


def _write_built_pack(
    pack_root: Path,
    built_pack: str,
    rebuilt: Dict[str, bytes],
) -> None:
    if not rebuilt:
        return
    shard_store.write_built_pack(pack_root / built_pack, rebuilt)


# ---------------------------------------------------------------------------
# Merge phase
# ---------------------------------------------------------------------------

def apply_deltas(connection, deltas: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Apply every chunk's row delta to one catalog connection.

    Returns the summary counts and the combined failure list. A match that
    appears in two deltas is an error: the chunks must be disjoint.
    """
    failures: List[Dict[str, str]] = []
    packs: List[str] = []
    seen = set()
    rebuilt = 0
    q4_added = 0
    updated_rows = 0
    for delta in deltas:
        failures.extend(delta.get("failures") or [])
        pack = delta.get("built_pack")
        if pack and pack not in packs:
            packs.append(str(pack))
        for row in delta.get("rows") or []:
            match_id = str(row["match_id"])
            if match_id in seen:
                raise ValueError(f"Match {match_id} appears in more than one chunk delta")
            seen.add(match_id)
            fields = _deserialize_fields(row.get("fields") or {})
            catalog_db.upsert_fetch_and_build(connection, match_id, **fields)
            outcome = row.get("outcome")
            if outcome == "rebuilt":
                rebuilt += 1
                updated_rows += 1
            elif outcome == "schedule_only":
                rebuilt += 1
                q4_added += 1
            elif outcome == "failed":
                updated_rows += 1
            else:
                raise ValueError(f"Unknown delta outcome {outcome!r} for {match_id}")
    return {
        "failures": failures,
        "packs": packs,
        "rebuilt": rebuilt,
        "q4_added": q4_added,
        "updated_rows": updated_rows,
    }


def run_merge(args: argparse.Namespace, workdir: Path) -> int:
    plan: Dict[str, Any] = {}
    if args.plan_file:
        plan = json.loads(Path(args.plan_file).read_text(encoding="utf-8"))

    catalog_path = Path(args.catalog) if args.catalog else workdir / "lake_catalog.sqlite.gz"
    catalog_updated_at = plan.get("catalog_updated_at")
    if catalog_path.exists():
        connection = catalog_db.load_catalog_gz(catalog_path)
    else:
        asset = release_store.find_asset(
            args.repo, release_store.RELEASE_CATALOG, "lake_catalog.sqlite.gz"
        )
        if catalog_updated_at is None and asset:
            catalog_updated_at = asset.get("updated_at")
        release_store.download_asset(
            args.repo, release_store.RELEASE_CATALOG,
            "lake_catalog.sqlite.gz", workdir,
        )
        connection = catalog_db.load_catalog_gz(catalog_path)

    deltas_dir = Path(args.deltas_dir) if args.deltas_dir else workdir / "deltas"
    delta_paths = sorted(deltas_dir.glob("delta_*.json"))
    if not delta_paths:
        raise SystemExit(f"No chunk deltas found in {deltas_dir}")
    deltas = [json.loads(path.read_text(encoding="utf-8")) for path in delta_paths]
    deltas.sort(key=lambda delta: int(delta.get("chunk_index") or 0))

    try:
        outcome = apply_deltas(connection, deltas)
    except ValueError as exc:
        connection.close()
        raise SystemExit(str(exc))

    for pack in outcome["packs"]:
        if not (deltas_dir / pack).is_file():
            connection.close()
            raise SystemExit(f"Built pack {pack} is missing from {deltas_dir}")

    connection.commit()
    now = _parse_now(plan.get("now_utc") or args.now)
    stamp = plan.get("stamp") or _stamp(now)
    targeted = plan.get("targeted")
    if targeted is None:
        targeted = sum(int(delta.get("targeted") or 0) for delta in deltas)
    packs = outcome["packs"]
    summary = {
        "targeted": int(targeted),
        "rebuilt": outcome["rebuilt"],
        "q4_added": outcome["q4_added"],
        "failed": len(outcome["failures"]),
        "updated_rows": outcome["updated_rows"],
        "has_changes": bool(outcome["rebuilt"]),
        "built_pack": packs[0] if len(packs) == 1 else None,
        "built_packs": packs,
    }
    catalog_db.record_run(
        connection, f"reparse-{stamp}", "reparse",
        finished_at=now.isoformat(), summary=summary,
    )
    catalog_db.save_catalog_gz(connection, workdir / "lake_catalog.sqlite.gz")

    if args.upload:
        for pack in packs:
            release_store.upload_asset(
                args.repo, release_store.RELEASE_BUILT, deltas_dir / pack
            )
        if outcome["updated_rows"] or outcome["q4_added"]:
            release_store.upload_asset(
                args.repo, release_store.RELEASE_CATALOG,
                workdir / "lake_catalog.sqlite.gz",
                expected_updated_at=catalog_updated_at,
            )

    logger.info("Reparse merge complete: %s", json.dumps(summary))
    print(json.dumps(summary, indent=2))
    if outcome["failures"]:
        (workdir / "reparse_failures.json").write_text(
            json.dumps(outcome["failures"], indent=2), encoding="utf-8"
        )
    connection.close()
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workdir", default="reparse_work")
    parser.add_argument("--repo", default=release_store.DEFAULT_REPO)
    parser.add_argument("--catalog", default=None,
                        help="Path to the catalog (downloaded when omitted)")
    parser.add_argument("--match-ids", default=None,
                        help="Comma-separated match ids to rebuild")
    parser.add_argument("--force", action="store_true",
                        help="Rebuild every published match, not only the stale ones")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--chunk-index", type=int, default=None)
    parser.add_argument("--chunk-size", type=int, default=None)
    parser.add_argument("--target-parser-version", default=PARSER_VERSION)
    parser.add_argument("--now", default=None,
                        help="Run timestamp (ISO-8601) shared by the parallel phases")
    parser.add_argument("--plan", action="store_true",
                        help="List the targets and emit the chunk matrix, then stop")
    parser.add_argument("--chunks", type=int, default=CHUNK_COUNT,
                        help="Number of chunks the plan splits targets into")
    parser.add_argument("--delta-dir", default=None,
                        help="Write this chunk's built pack and catalog delta here instead of uploading")
    parser.add_argument("--merge", action="store_true",
                        help="Apply the chunk deltas, upload the packs and catalog, and summarise")
    parser.add_argument("--deltas-dir", default=None,
                        help="Directory holding the chunk delta files and built packs (for --merge)")
    parser.add_argument("--plan-file", default=None,
                        help="Path to the plan JSON written by --plan (for --merge)")
    parser.add_argument("--upload", action="store_true",
                        help="Upload the rebuilt matches and the catalog")
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would be rebuilt and stop")
    args = parser.parse_args()

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    if args.plan:
        return run_plan(args, workdir)
    if args.merge:
        return run_merge(args, workdir)

    connection, catalog_updated_at = _open_catalog(
        args, workdir,
        want_updated_at=args.upload and not args.dry_run,
    )

    targets = select_targets(
        connection, args.target_parser_version,
        args.match_ids, args.force, args.limit,
    )
    if args.chunk_size:
        lo = (args.chunk_index or 0) * args.chunk_size
        targets = targets[lo:lo + args.chunk_size]

    logger.info("Rebuilding %s matches with parser %s", len(targets), args.target_parser_version)
    if args.dry_run:
        print(json.dumps({
            "would_rebuild": len(targets),
            "target_parser_version": args.target_parser_version,
            "sample": targets[:20],
        }, indent=2))
        connection.close()
        return 0

    references = load_references()
    now = _parse_now(args.now)
    stamp = _stamp(now)
    delta_mode = args.delta_dir is not None
    if delta_mode:
        delta_dir = Path(args.delta_dir)
        delta_dir.mkdir(parents=True, exist_ok=True)
        chunk_index = args.chunk_index if args.chunk_index is not None else 0
        built_pack = chunk_pack_name(stamp, chunk_index)
    else:
        delta_dir = None
        chunk_index = args.chunk_index
        built_pack = shard_store.pack_name(shard_store.LAYER_BUILT, stamp)
    include_q4 = not args.match_ids and (
        not delta_mode or (args.chunk_index or 0) == 0
    )

    outcome = _rebuild_targets(
        connection, targets, workdir, args.repo, args.force,
        references, now, built_pack, include_q4,
    )
    rebuilt = outcome["rebuilt"]
    if rebuilt:
        pack_root = delta_dir if delta_mode else workdir
        _write_built_pack(pack_root, built_pack, rebuilt)
    connection.commit()

    if delta_mode:
        delta = {
            "chunk_index": chunk_index,
            "chunk_size": args.chunk_size,
            "targeted": len(targets),
            "built_pack": built_pack if rebuilt else None,
            "now_utc": now.isoformat(),
            "rows": outcome["rows"],
            "failures": outcome["failures"],
            "rebuilt": len(rebuilt),
            "q4_added": outcome["q4_added"],
            "updated_rows": outcome["updated_rows"],
        }
        delta_path = delta_dir / f"delta_{chunk_index:02d}.json"
        delta_path.write_text(json.dumps(delta, indent=2), encoding="utf-8")
        chunk_summary = {
            "chunk": chunk_index,
            "targeted": len(targets),
            "rebuilt": len(rebuilt),
            "q4_added": outcome["q4_added"],
            "failed": len(outcome["failures"]),
            "updated_rows": outcome["updated_rows"],
            "built_pack": built_pack if rebuilt else None,
        }
        logger.info("Reparse chunk %s complete: %s", chunk_index, json.dumps(chunk_summary))
        print(json.dumps(chunk_summary, indent=2))
        connection.close()
        return 0

    summary = {
        "targeted": len(targets),
        "rebuilt": len(rebuilt),
        "q4_added": outcome["q4_added"],
        "failed": len(outcome["failures"]),
        "updated_rows": outcome["updated_rows"],
        "has_changes": bool(rebuilt),
        "built_pack": built_pack if rebuilt else None,
    }
    catalog_db.record_run(
        connection, f"reparse-{stamp}", "reparse",
        finished_at=now.isoformat(), summary=summary,
    )
    catalog_db.save_catalog_gz(connection, workdir / "lake_catalog.sqlite.gz")

    if args.upload:
        if rebuilt:
            release_store.upload_asset(args.repo, release_store.RELEASE_BUILT, workdir / built_pack)
        if outcome["updated_rows"] or outcome["q4_added"]:
            release_store.upload_asset(
                args.repo, release_store.RELEASE_CATALOG,
                workdir / "lake_catalog.sqlite.gz",
                expected_updated_at=catalog_updated_at,
            )

    logger.info("Reparse complete: %s", json.dumps(summary))
    print(json.dumps(summary, indent=2))
    if outcome["failures"]:
        (workdir / "reparse_failures.json").write_text(
            json.dumps(outcome["failures"], indent=2), encoding="utf-8"
        )
    connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
