#!/usr/bin/env python3
"""
scripts/datawave_fetch.py
Data-wave fetches that are *not* match bundles and never touch the catalog.

The 9 Dec 2026 data wave found that X1 (date of birth) and X3 (captain and
wicketkeeper roles) are already present in the raw scorecards the lake
stores, so those items are parser work, not fetches. The one remaining
fetch is Q4: the series schedule endpoint lists every match of a past
series, including matches abandoned without a ball, which the lake cannot
hold today (it only stores matches with a scorecard).

Modes, run in sequence by ``datawave.yml``:

``--plan --item q4``
    Download the published master snapshot, enumerate the male series of
    IPL, SA20, The Hundred, MLC and ICC events, split them into four chunks
    and write the plan (with the catalog's known match ids) as an artifact.

``--worker --item q4 --chunk N``
    Fetch each series schedule into ``workdir/raw/<series_id>/`` and upload
    a per-chunk pack plus a ``done`` marker to the ``lake-raw`` release.
    The marker is the resumable checkpoint: a re-run skips finished chunks.

``--commit --item q4``
    Download every finished chunk pack, build the series manifest (listed
    matches vs matches already in the lake) and upload the consolidated
    pack, manifest and receipt.

Every fetch is polite: one request per second per job, at most four jobs,
retries with backoff, and a shared stop flag on repeated 403/429.
"""
from __future__ import annotations

import argparse
import gzip
import io
import json
import logging
import re
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from src import catalog_db, release_store  # noqa: E402
from src.auth import generate_url_token  # noqa: E402
from src.client import CircuitBreakerTripped, CricinfoClient  # noqa: E402

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("datawave")

BASE_URL = "https://hs-consumer-api.cricinfo.com"
STATS_MATCH_URL = "https://stats.espncricinfo.com/ci/engine/match/{match_id}.html"
MASTER_ASSET = "cricket_lake_unfiltered_master.tar.gz"
STOP_ASSET = "datawave_q4_stop.json"
MARKER_PREFIX = "datawave_q4_chunk_"
PACK_PREFIX = "datawave_q4_pack_"
MANIFEST_PREFIX = "datawave_q4_manifest_"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
CHUNKS = 4
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
    re.DOTALL,
)

_ICC_EVENT_PATTERNS = (
    "icc cricket world cup", "icc world cup", "icc men's t20 world cup",
    "icc world twenty20", "world t20", "icc champions trophy",
    "icc world test championship",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(now: Optional[datetime] = None) -> str:
    return (now or _now()).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _is_excluded(competition: str) -> bool:
    folded = competition.casefold()
    return any(token in folded for token in (
        "women", "under-19", "under 19", "u-19", "u19", "emerging",
        "rising stars"))


def q4_target(competition: str) -> Optional[str]:
    """The wave's Q4 bucket for a competition name, or None."""
    if not competition or _is_excluded(competition):
        return None
    folded = competition.casefold()
    if "indian premier league" in folded or folded == "ipl":
        return "IPL"
    if folded == "sa20":
        return "SA20"
    if "the hundred men's competition" in folded:
        return "The Hundred"
    if "major league cricket" in folded:
        return "MLC"
    if "icc" in folded:
        # Flagship ICC events only: the qualifier/regional/WCL/league
        # variants share the name prefixes but are not events the app
        # counts in tournament tables.
        if any(token in folded for token in (
                "qualifier", "qual", "qlf", "region", "wcl", "league",
                "intercontinental", "tri-series")):
            return None
        if any(pattern in folded for pattern in _ICC_EVENT_PATTERNS):
            return "ICC events"
    return None


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

def enumerate_series(master_archive: Path) -> List[Dict[str, Any]]:
    """Male target series present in the published master snapshot."""
    series: Dict[int, Dict[str, Any]] = {}
    with tarfile.open(master_archive, "r:gz") as tar:
        for member in tar:
            if not member.isfile() or not member.name.endswith(".json"):
                continue
            handle = tar.extractfile(member)
            if handle is None:
                continue
            try:
                match = json.load(handle)
            except json.JSONDecodeError:
                continue
            meta = match.get("meta") or {}
            if meta.get("gender") != "male":
                continue
            competition = meta.get("competition") or ""
            bucket = q4_target(competition)
            if bucket is None:
                continue
            series_id = meta.get("source_series_id")
            if not isinstance(series_id, int):
                continue
            entry = series.setdefault(series_id, {
                "series_id": series_id,
                "bucket": bucket,
                "competition": competition,
                "season": str(meta.get("season") or ""),
                "format": meta.get("format_bucket") or meta.get("format"),
                "sample_match_id": str(match.get("match_id") or ""),
                "matches_in_master": 0,
            })
            entry["matches_in_master"] += 1
    return sorted(series.values(), key=lambda s: (s["bucket"], s["season"], s["series_id"]))


def _load_known_ids(workdir: Path, repo: str) -> List[str]:
    asset = release_store.find_asset(repo, release_store.RELEASE_CATALOG,
                                     "lake_catalog.sqlite.gz")
    if asset is None:
        raise SystemExit("lake catalog missing from the release; refusing to plan")
    staged = release_store.download_asset(
        repo, release_store.RELEASE_CATALOG, "lake_catalog.sqlite.gz", workdir,
        overwrite=False)
    connection = catalog_db.load_catalog_gz(staged)
    try:
        return [str(mid) for mid in catalog_db.all_match_ids(connection)]
    finally:
        connection.close()


def _series_identity(client: CricinfoClient, match_id: str,
                     delay_sec: float) -> tuple[Optional[int], Optional[str]]:
    """Resolve the consumer series objectId from one match's stats page.

    The built meta stores ``source_series_id`` (the stats-engine series id).
    The consumer series API keys on the series *objectId*, which differs for
    older series (2003 World Cup: stats id 865, objectId 61124).
    """
    if not match_id:
        return None, None
    url = STATS_MATCH_URL.format(match_id=match_id)
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    response, error = client.get(url, headers=headers, delay_sec=delay_sec)
    if error or response is None or response.status_code != 200:
        return None, None
    match = _NEXT_DATA_RE.search(response.text)
    if not match:
        return None, None
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None, None
    app = data.get("props", {}).get("appPageProps", {}).get("data", {})
    series = (app.get("match") or {}).get("series") or {}
    return series.get("objectId"), series.get("slug")


def _done_chunks(repo: str) -> set[int]:
    """Chunk numbers already checkpointed on the release."""
    done: set[int] = set()
    for asset in release_store.list_assets(repo, release_store.RELEASE_RAW):
        name = str(asset.get("name") or "")
        if not (name.startswith(MARKER_PREFIX) and name.endswith(".done.json")):
            continue
        try:
            done.add(int(name[len(MARKER_PREFIX):len(MARKER_PREFIX) + 2]))
        except ValueError:
            continue
    return done


def run_plan(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    if _stop_flag(args.repo) and not args.ignore_stop:
        logger.error("Stop flag %s is set on %s; clear it before planning",
                     STOP_ASSET, release_store.RELEASE_RAW)
        return 3
    master = release_store.download_asset(
        args.repo, release_store.RELEASE_PUBLISHED, MASTER_ASSET, workdir,
        overwrite=False)
    series = enumerate_series(master)
    known_ids = _load_known_ids(workdir, args.repo)

    # The schedule endpoint keys on the consumer objectId, not the stats id
    # the built meta stores. Resolve it once per series from a sample match.
    client = CricinfoClient(breaker_threshold=args.circuit_breaker_limit)
    unresolved = 0
    for entry in series:
        try:
            object_id, slug = _series_identity(
                client, str(entry.get("sample_match_id") or ""), args.delay)
        except CircuitBreakerTripped as exc:
            logger.critical("Circuit breaker tripped resolving series ids: %s", exc)
            _record_stop(args.repo, {
                "item": "q4", "phase": "plan",
                "stopped_at_series": entry.get("series_id"),
                "reason": str(exc), "stamp": _stamp(),
            })
            return 3
        entry["object_id"] = object_id
        entry["series_slug"] = slug
        if object_id is None:
            unresolved += 1
            logger.warning("Could not resolve objectId for series %s (%s)",
                           entry.get("series_id"), entry.get("competition"))
    logger.info("Resolved %s/%s series objectIds", len(series) - unresolved, len(series))

    done = set() if args.force else _done_chunks(args.repo)
    chunks = []
    size = max(1, (len(series) + CHUNKS - 1) // CHUNKS) if series else 1
    for index in range(CHUNKS):
        if index in done:
            continue
        part = series[index * size:(index + 1) * size]
        if part:
            chunks.append({"chunk": index, "series_ids": [s["series_id"] for s in part]})

    plan = {
        "item": "q4",
        "stamp": _stamp(),
        "created_at": _now().isoformat(),
        "series": series,
        "chunks": chunks,
        "total_series": len(series),
        "done_chunks": sorted(done),
        "known_ids": known_ids,
    }
    plan_path = workdir / "datawave_plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    logger.info("Planned %s series in %s chunks", len(series), len(chunks))
    print(json.dumps({
        "total_series": len(series),
        "chunks": [c["chunk"] for c in chunks],
        "series": len(series),
        "known_ids": len(known_ids),
        "unresolved_object_ids": unresolved,
    }, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

def _schedule_url(series_id: int) -> str:
    return f"/v1/pages/series/schedule?seriesId={series_id}"


def _headers(path: str) -> Dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Origin": "https://www.espncricinfo.com",
        "Referer": "https://www.espncricinfo.com/",
        "Accept": "application/json",
        "x-hsci-auth-token": generate_url_token(path),
    }


def _normalize_listed(match: dict) -> dict:
    teams = []
    for entry in match.get("teams") or []:
        team = (entry or {}).get("team") or {}
        name = team.get("name") or team.get("longName") or team.get("abbreviation")
        if name:
            teams.append(name)
    return {
        "match_id": str(match.get("objectId") or match.get("id") or ""),
        "date": str(match.get("startDate") or "")[:10],
        "state": match.get("state"),
        "status_text": match.get("statusText"),
        "title": match.get("title"),
        "teams": teams,
        "winner_team_id": match.get("winnerTeamId"),
        "has_scorecard": bool(match.get("hasScorecard")),
        "result_status": match.get("resultStatus"),
    }


def _stop_flag(repo: str) -> Optional[dict]:
    asset = release_store.find_asset(repo, release_store.RELEASE_RAW, STOP_ASSET)
    return asset


def _record_stop(repo: str, payload: dict) -> None:
    path = Path("datawave_stop.json")
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    release_store.upload_asset(repo, release_store.RELEASE_RAW, path, STOP_ASSET)


def _write_pack(pack_path: Path, raw_dir: Path, series_ids: List[int]) -> None:
    with tarfile.open(pack_path, "w:gz") as tar:
        for series_id in series_ids:
            schedule = raw_dir / str(series_id) / "schedule.json.gz"
            if schedule.exists():
                tar.add(schedule, arcname=f"{series_id}/schedule.json.gz")


def run_worker(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    plan = json.loads((workdir / "datawave_plan.json").read_text(encoding="utf-8"))
    chunk = next((c for c in plan.get("chunks") or []
                  if int(c.get("chunk")) == int(args.chunk)), None)
    if chunk is None:
        logger.error("Chunk %s is not in the plan", args.chunk)
        return 1
    series_by_id = {int(s["series_id"]): s for s in plan.get("series") or []}

    if _stop_flag(args.repo) and not args.ignore_stop:
        logger.error("Stop flag is set on %s; refusing to fetch", release_store.RELEASE_RAW)
        return 3

    raw_dir = workdir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    client = CricinfoClient(breaker_threshold=args.circuit_breaker_limit)
    results: List[dict] = []
    requests_made = requests_ok = 0
    stamp = plan.get("stamp") or _stamp()

    for index, series_id in enumerate(chunk["series_ids"], 1):
        if index % 10 == 1 and _stop_flag(args.repo) and not args.ignore_stop:
            logger.error("Stop flag appeared before series %s; stopping", series_id)
            _record_stop(args.repo, {
                "item": "q4", "chunk": args.chunk, "stopped_at_series": series_id,
                "index": index, "reason": "stop flag set by another job",
                "stamp": _stamp(),
            })
            break
        meta = series_by_id.get(int(series_id), {})
        object_id = meta.get("object_id")
        if not object_id:
            results.append({"series_id": series_id, "status": "failed",
                            "error": "consumer series objectId not resolved in plan"})
            continue
        path = _schedule_url(int(object_id))
        requests_made += 1
        logger.info("[%s/%s] Fetching series %s (objectId %s)",
                    index, len(chunk["series_ids"]), series_id, object_id)
        try:
            response, error = client.get(f"{BASE_URL}{path}", headers=_headers(path),
                                         delay_sec=args.delay)
        except CircuitBreakerTripped as exc:
            logger.critical("Circuit breaker tripped: %s", exc)
            _record_stop(args.repo, {
                "item": "q4", "chunk": args.chunk, "stopped_at_series": series_id,
                "index": index, "reason": str(exc), "stamp": _stamp(),
            })
            return 3
        if error or response is None or response.status_code != 200:
            results.append({"series_id": series_id, "status": "failed",
                            "error": error or f"HTTP {response.status_code if response else 'none'}"})
            continue
        requests_ok += 1
        payload = response.content
        target = raw_dir / str(series_id)
        target.mkdir(parents=True, exist_ok=True)
        (target / "schedule.json.gz").write_bytes(gzip.compress(payload))
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            results.append({"series_id": series_id, "status": "failed",
                            "error": "JSON parse error"})
            continue
        listed = [_normalize_listed(m) for m in (data.get("content") or {}).get("matches") or []
                  if isinstance(m, dict)]
        meta = series_by_id.get(int(series_id), {})
        results.append({
            "series_id": series_id,
            "status": "ok",
            "bucket": meta.get("bucket"),
            "competition": meta.get("competition"),
            "season": meta.get("season"),
            "format": meta.get("format"),
            "listed": listed,
        })

    pack_name = f"{MARKER_PREFIX}{int(args.chunk):02d}_{stamp}.pack.tar.gz"
    # Only a chunk with no failures is a finished checkpoint; a chunk with
    # failures is re-fetched whole on the next dispatch.
    failures = [r for r in results if r["status"] != "ok"]
    suffix = "done" if not failures else "failed"
    marker_name = f"{MARKER_PREFIX}{int(args.chunk):02d}_{stamp}.{suffix}.json"
    pack_path = workdir / pack_name
    ok_series = [int(r["series_id"]) for r in results if r["status"] == "ok"]
    _write_pack(pack_path, raw_dir, ok_series)
    marker = {
        "chunk": int(args.chunk),
        "stamp": stamp,
        "pack": pack_name,
        "series_ok": ok_series,
        "failed": failures,
        "requests_made": requests_made,
        "requests_ok": requests_ok,
    }
    marker_path = workdir / marker_name
    marker_path.write_text(json.dumps(marker, indent=2), encoding="utf-8")
    release_store.upload_asset(args.repo, release_store.RELEASE_RAW, pack_path)
    release_store.upload_asset(args.repo, release_store.RELEASE_RAW, marker_path)
    logger.info("Chunk %s finished: %s series ok, %s failed",
                args.chunk, len(ok_series), len(marker["failed"]))
    print(json.dumps({"chunk": args.chunk, "ok": len(ok_series),
                      "failed": len(marker["failed"]), "pack": pack_name}, indent=2))
    return 0 if not marker["failed"] else 4


# ---------------------------------------------------------------------------
# Commit
# ---------------------------------------------------------------------------

def _download_markers(repo: str) -> List[dict]:
    markers = []
    for asset in release_store.list_assets(repo, release_store.RELEASE_RAW):
        name = str(asset.get("name") or "")
        if name.startswith(MARKER_PREFIX) and name.endswith(".done.json"):
            markers.append(asset)
    return markers


def run_commit(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    plan = json.loads((workdir / "datawave_plan.json").read_text(encoding="utf-8"))
    known_ids = {str(mid) for mid in plan.get("known_ids") or []}
    series_by_id = {int(s["series_id"]): s for s in plan.get("series") or []}
    stamp = _stamp()

    markers = _download_markers(args.repo)
    if not markers:
        logger.warning("No finished chunk markers; nothing to commit")
        print(json.dumps({"series": 0, "matches_listed": 0, "matches_missing": 0}, indent=2))
        return 0

    staged = workdir / "chunks"
    staged.mkdir(parents=True, exist_ok=True)
    schedules: Dict[int, dict] = {}
    requests_made = requests_ok = 0
    for asset in markers:
        marker_path = release_store.download_asset(
            args.repo, release_store.RELEASE_RAW, str(asset["name"]), staged)
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        requests_made += int(marker.get("requests_made") or 0)
        requests_ok += int(marker.get("requests_ok") or 0)
        pack_path = release_store.download_asset(
            args.repo, release_store.RELEASE_RAW, str(marker["pack"]), staged)
        with tarfile.open(pack_path, "r:gz") as tar:
            for member in tar:
                if not member.isfile() or not member.name.endswith("/schedule.json.gz"):
                    continue
                series_id = int(member.name.split("/")[0])
                handle = tar.extractfile(member)
                if handle is None:
                    continue
                try:
                    schedules[series_id] = json.loads(gzip.decompress(handle.read()))
                except (json.JSONDecodeError, OSError):
                    continue

    series_rows = []
    totals = {"matches_listed": 0, "matches_in_lake": 0, "matches_missing": 0,
              "abandoned_missing": 0}
    for series_id, data in sorted(schedules.items()):
        meta = series_by_id.get(series_id, {})
        listed = [_normalize_listed(m) for m in (data.get("content") or {}).get("matches") or []
                  if isinstance(m, dict)]
        in_lake = [m for m in listed if m["match_id"] in known_ids]
        missing = [m for m in listed if m["match_id"] not in known_ids]
        abandoned = [
            m for m in missing
            if not m["has_scorecard"]
            or "abandon" in str(m["status_text"] or "").lower()
            or "no result" in str(m["status_text"] or "").lower()
        ]
        totals["matches_listed"] += len(listed)
        totals["matches_in_lake"] += len(in_lake)
        totals["matches_missing"] += len(missing)
        totals["abandoned_missing"] += len(abandoned)
        series_rows.append({
            "series_id": series_id,
            "bucket": meta.get("bucket"),
            "competition": meta.get("competition") or (data.get("series") or {}).get("name"),
            "season": meta.get("season") or str((data.get("series") or {}).get("season") or ""),
            "format": meta.get("format"),
            "matches_listed": len(listed),
            "matches_in_lake": len(in_lake),
            "matches_missing": missing,
        })

    manifest = {
        "version": "lake_datawave_q4_v1",
        "generated_at": _now().isoformat(),
        "stamp": stamp,
        "requests": {"made": requests_made, "ok": requests_ok},
        "totals": {"series": len(series_rows), **totals},
        "series": series_rows,
    }
    manifest_name = f"{MANIFEST_PREFIX}{stamp}.json"
    manifest_path = workdir / manifest_name
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    pack_name = f"{PACK_PREFIX}{stamp}.tar.gz"
    pack_path = workdir / pack_name
    with tarfile.open(pack_path, "w:gz") as tar:
        for series_id, data in sorted(schedules.items()):
            blob = gzip.compress(json.dumps(data).encode("utf-8"))
            info = tarfile.TarInfo(name=f"{series_id}/schedule.json.gz")
            info.size = len(blob)
            info.mtime = int(time.time())
            tar.addfile(info, io.BytesIO(blob))

    release_store.upload_asset(args.repo, release_store.RELEASE_RAW, pack_path)
    release_store.upload_asset(args.repo, release_store.RELEASE_RAW, manifest_path)
    logger.info("Committed %s series: %s", len(series_rows), json.dumps(totals))
    print(json.dumps({"series": len(series_rows), **totals,
                      "manifest": manifest_name, "pack": pack_name}, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--plan", action="store_true")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--item", choices=["q4"], default="q4")
    parser.add_argument("--chunk", type=int, default=0)
    parser.add_argument("--workdir", default="datawave_work")
    parser.add_argument("--repo", default=release_store.DEFAULT_REPO)
    parser.add_argument("--delay", type=float, default=1.0)
    parser.add_argument("--circuit-breaker-limit", type=int, default=5)
    parser.add_argument("--force", action="store_true",
                        help="Ignore finished-chunk markers when planning")
    parser.add_argument("--ignore-stop", action="store_true",
                        help="Ignore a stop flag (owner override only)")
    args = parser.parse_args()
    if args.plan:
        return run_plan(args)
    if args.worker:
        return run_worker(args)
    if args.commit:
        return run_commit(args)
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
