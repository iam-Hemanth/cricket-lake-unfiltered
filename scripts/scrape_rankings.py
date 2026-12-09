#!/usr/bin/env python3
"""
scripts/scrape_rankings.py
Scrape the published ICC team and player rankings from ESPNcricinfo and emit
``rankings.json`` (schema ``lake_rankings_v1``) for downstream apps.

Kept strictly separate from match ingestion: the rankings are a daily feed,
not match JSON, and never enter the reparse. The feed carries each table's
published "modified" date where ESPN provides one (team tables) plus the
fetch time; player tables carry no modified date on the page, so their
as-of date is the fetch time and the per-format team date is the nearest
published signal.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from curl_cffi import requests

TEAM_URL = "https://www.espncricinfo.com/rankings/icc-team-ranking"
PLAYER_URL = "https://www.espncricinfo.com/rankings/icc-player-ranking"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
    re.DOTALL,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("rankings_scraper")


def extract_next_data(html: str) -> dict:
    match = _NEXT_DATA_RE.search(html or "")
    if not match:
        return {}
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}


def rankings_tables(html: str) -> list[dict]:
    app = (
        (extract_next_data(html) or {})
        .get("props", {})
        .get("appPageProps", {})
        .get("data", {})
    )
    content = app.get("content") if isinstance(app, dict) else None
    tables = (content or {}).get("rankings") if isinstance(content, dict) else None
    return [table for table in tables or [] if isinstance(table, dict)]


def _match_class(table: dict) -> dict:
    meta = table.get("matchClassMeta") or {}
    return {
        "id": meta.get("id"),
        "name": meta.get("name"),
        "slug": meta.get("slug"),
    }


def _team(team: dict | None) -> dict:
    team = team or {}
    return {
        "object_id": team.get("objectId"),
        "name": team.get("name"),
        "long_name": team.get("longName"),
        "abbreviation": team.get("abbreviation"),
        "slug": team.get("slug"),
    }


def _dob(player: dict) -> str | None:
    dob = player.get("dateOfBirth") or {}
    if not (dob.get("year") and dob.get("month") and dob.get("date")):
        return None
    return f"{dob['year']:04d}-{dob['month']:02d}-{dob['date']:02d}"


def _player(player: dict | None) -> dict:
    player = player or {}
    return {
        "object_id": player.get("objectId"),
        "name": player.get("name"),
        "long_name": player.get("longName"),
        "slug": player.get("slug"),
        "date_of_birth": _dob(player),
    }


def normalize_team_table(table: dict) -> dict:
    return {
        "match_class": _match_class(table),
        "modified": table.get("modified"),
        "teams": [
            {
                "rank": row.get("rank"),
                "rating": row.get("rating"),
                "points": row.get("points"),
                "matches": row.get("matches"),
                "team": _team(row.get("team")),
            }
            for row in table.get("teams") or []
            if isinstance(row, dict)
        ],
    }


def normalize_player_table(table: dict) -> dict:
    return {
        "role_type": table.get("roleType"),
        "match_class": _match_class(table),
        "players": [
            {
                "rank": row.get("rank"),
                "rating": row.get("rating"),
                "player": _player(row.get("player")),
            }
            for row in table.get("players") or []
            if isinstance(row, dict)
        ],
    }


def build_payload(team_html: str, player_html: str, fetched_at: str | None = None) -> dict:
    team_tables = [normalize_team_table(t) for t in rankings_tables(team_html)]
    player_tables = [normalize_player_table(t) for t in rankings_tables(player_html)]
    modified_dates = [t["modified"] for t in team_tables if t.get("modified")]
    return {
        "version": "lake_rankings_v1",
        "generated_at": fetched_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": {"team_page": TEAM_URL, "player_page": PLAYER_URL},
        "as_of": max(modified_dates) if modified_dates else None,
        "team_tables": team_tables,
        "player_tables": player_tables,
        "counts": {
            "team_tables": len(team_tables),
            "team_rows": sum(len(t["teams"]) for t in team_tables),
            "player_tables": len(player_tables),
            "player_rows": sum(len(t["players"]) for t in player_tables),
        },
    }


def fetch(url: str, *, retries: int = 2, timeout: int = 25, delay_sec: float = 1.0) -> str:
    last_error = ""
    for attempt in range(retries + 1):
        if delay_sec > 0:
            time.sleep(delay_sec)
        try:
            response = requests.get(
                url,
                headers={"User-Agent": USER_AGENT,
                         "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
                impersonate="chrome124",
                timeout=timeout,
            )
            if response.status_code == 200 and extract_next_data(response.text):
                return response.text
            last_error = f"HTTP {response.status_code}"
            logger.warning("GET %s returned %s", url, response.status_code)
        except Exception as exc:
            last_error = str(exc)
            logger.warning("GET %s attempt %d failed: %s", url, attempt + 1, exc)
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"rankings page unavailable: {url}: {last_error}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", default="data/rankings.json")
    parser.add_argument("--summary", default=None)
    parser.add_argument("--delay", type=float, default=1.0,
                        help="Delay between the two page requests (seconds)")
    args = parser.parse_args()

    team_html = fetch(TEAM_URL, delay_sec=args.delay)
    player_html = fetch(PLAYER_URL, delay_sec=args.delay)
    payload = build_payload(team_html, player_html)
    if not payload["counts"]["team_tables"] or not payload["counts"]["player_tables"]:
        logger.error("Rankings pages returned no tables; aborting without writing output")
        return 2

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".tmp.json")
    tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    tmp_path.replace(out_path)

    if args.summary:
        summary_path = Path(args.summary)
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        summary_path.write_text(json.dumps({
            "version": payload["version"],
            "generated_at": payload["generated_at"],
            "as_of": payload["as_of"],
            "counts": payload["counts"],
        }, indent=2) + "\n", encoding="utf-8")

    logger.info("Wrote %s: %s", out_path, json.dumps(payload["counts"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
