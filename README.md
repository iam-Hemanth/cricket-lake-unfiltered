# 🏏 Cricket Lake Unfiltered (18,400+ Matches)

An independent, hardened cricket data lake repository dedicated to **unfiltered, universal cricket match telemetry** directly extracted from ESPNcricinfo.

This dataset expands beyond core international and franchise competitions to encompass **100% of historical domestic first-class, List A, franchise T20 leagues, and associate tournaments** (1877–present day).

---

## 📊 Scope & Universe

- **Total Matches**: **18,428 matches** (5,483 curated international/IPL matches + 12,945 domestic & associate matches)
- **Competitions Covered**:
  - **Domestic T20 Leagues**: Big Bash League (BBL), Pakistan Super League (PSL), Caribbean Premier League (CPL), Bangladesh Premier League (BPL), Vitality Blast / T20 Blast, Syed Mushtaq Ali Trophy, Super Smash, CSA T20.
  - **First-Class & Multi-Day**: County Championship (Div 1 & 2), Sheffield Shield, Ranji Trophy, Duleep Trophy.
  - **List A One-Day**: Royal London One-Day Cup, Marsh Cup, Vijay Hazare Trophy, Ford Trophy.
  - **Historical Cricket**: Pre-2011 Test matches, Pre-2007 ODIs, Associate ICC tournaments & World Cup Qualifiers.
- **Delivery-Level Telemetry**:
  - 2D Wagon Wheel polar coordinates (`wagon_coords: [x, y]`, `wagon_zone`)
  - Pitch map pitch line & length (`pitch_line`, `pitch_length`)
  - Shot classification (`shot_type`, `shot_control`)
  - Player identity keyed by the ESPN id (`espn_id`)
  - Player traits from the scorecard player objects: batting hand, bowling style (code and long label), bowling arm and pace/spin type
- **Stage Metadata**:
  - `meta.match_stage` / `match_number` / `match_group` / raw `match_title`, derived from ESPN match titles and `finalType` (`Final`, `Semi Final`, `Qualifier 1`, `Eliminator`, `Play-off`, `Super Eights`, group labels).

---

## ⚡ Architecture

1. **Layer 1 (Immutable Raw Payloads)**: Byte-for-byte gzipped HTTP response bodies (`raw_batch_*.tar.gz`) stored permanently on release assets.
2. **Layer 2 (Normalized Match JSON v3.0)**: Fully validated ball-by-ball JSON with pitch reality tolerance bounds, MCC Law 28.3 penalty rules, and DRS tracking (`matches_batch_*.tar.gz`).
3. **Consolidated Master Lake**: Unified release archive `cricket_lake_unfiltered_master.tar.gz` and complete manifest `lake_manifest.json`.

---

## 🚀 Workflows

- **`parallel_extract_unfiltered.yml`**: Parallel matrix extractor running 52 batches (250 matches each) with 20 concurrent runners on GitHub Actions.
- **`update_lake.yml`**: 6-hourly discovery and extraction; publishes an append-only delta window and dispatches consolidation.
- **`consolidate_full_lake.yml`**: Master aggregator merging all 52 delta batches with the 5,483 curated matches from `cricket-extractor`; runs on every published delta plus a nightly safety rebuild.
- **`build_downloads.yml`**: Builds the slice catalog and publishes the zips to the rolling `download-slices` release plus the catalog page on GitHub Pages; dispatched by consolidation with a nightly fallback.

## Downloads

The slice catalog is published at
[cricket-lake-unfiltered](https://iam-hemanth.github.io/cricket-lake-unfiltered/).
Each slice is a zip containing match JSON, a filtered `matches_index.csv`, a
slice `lake_manifest.json`, and a slice README. Zips are assets on the rolling
`download-slices` release; verify them against `checksums.txt`. The catalog is
rebuilt after each consolidation, which follows every published 6-hourly delta;
a nightly fallback run covers missed dispatches, and no third-party storage
account or credentials are involved.

A dated **calendar view** at `calendar.html` lists every published match by
year, month and day. Pick a day, open a match to check its innings and
validation tier, or download that single match as `m/<match_id>.json.gz`
(decompressed in the browser). The per-match store is rebuilt with the catalog
and stays inside the Pages size budget.

Every published match carries `meta.validation_status`: `clean` (no caveat),
`warning` (the recorded source warning is in `meta.validation_warnings`) or
`source_gap` (a small, disclosed scorecard/ball-by-ball disagreement; see
`meta.source_gap`). The slice README and the catalog page show the tier counts,
and `matches_index.csv` exposes the status per match. Quarantined matches are
not published.
