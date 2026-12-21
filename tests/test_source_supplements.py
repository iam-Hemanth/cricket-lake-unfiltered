"""Tests for the reviewed per-match source supplements (H6).

The fixtures under ``tests/fixtures/source_supplements/raw`` are trimmed
copies of the stored raw bundles from lake-raw (catalog raw archives for the
11 matches; provenance: H3_G1_sources.md and H3_G2_sources.md, read date
19 December 2026).  They are used only by these tests.
"""
import copy
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from helpers import ball, details

from src import source_supplements
from src.builder import build_match
from src.commentary import load_raw_match_payloads

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_ROOT = REPO_ROOT / "tests" / "fixtures" / "source_supplements" / "raw"
SUPPLEMENTS_DIR = REPO_ROOT / "src" / "source_supplements"

FILL_MATCHES = [
    "1162727", "1321305", "1539736", "66357", "65252",
    "238194", "256615", "223335", "1174238", "1212541",
]
REPLACE_MATCH = "1449663"

#: (runs, wickets, legal balls, extras) asserted on the built lake innings.
#: The disclosed residuals in H6(b) are kept in the lake raw commentary and
#: reconciled by the app evidence entries; the lake-side numbers below are
#: therefore the merged ESPN+supplement values before those app entries.
EXPECTED = {
    "1162727": (1, 117, 6, 120, {"wides": 4, "noballs": 1, "byes": 0, "legbyes": 1}),
    "1321305": (1, 119, 5, 120, {"wides": 10, "noballs": 1, "byes": 1, "legbyes": 5}),
    "1539736": (1, 111, 10, 120, {"wides": 9, "noballs": 2, "byes": 4, "legbyes": 1}),
    "66357": (1, 199, 8, 300, {"wides": 5, "noballs": 2, "byes": 2, "legbyes": 7}),
    "65252": (2, 217, 9, 300, {"wides": 5, "noballs": 4, "byes": 0, "legbyes": 5}),
    "238194": (1, 288, 10, 300, {"wides": 8, "noballs": 9, "byes": 0, "legbyes": 4}),
    "256615": (2, 113, 10, 207, {"wides": 2, "noballs": 7, "byes": 2, "legbyes": 8}),
    "223335": (1, 201, 9, 300, {"wides": 6, "noballs": 2, "byes": 0, "legbyes": 1}),
    "1174238": (1, 280, 5, 300, {"wides": 5, "noballs": 0, "byes": 0, "legbyes": 1}),
    "1212541": (3, 170, 10, 552, {"wides": 0, "noballs": 1, "byes": 2, "legbyes": 0}),
    "1449663": (2, 106, 10, 84, {"wides": 3, "noballs": 0, "byes": 0, "legbyes": 1}),
}


def _load_raw(match_id):
    raw, chunks, error = load_raw_match_payloads(FIXTURE_ROOT / match_id)
    assert error is None, error
    return raw, chunks


def _build(match_id, raw=None, chunks=None, directory=None):
    if raw is None:
        raw, chunks = _load_raw(match_id)
    original = source_supplements.SUPPLEMENTS_DIR
    if directory is not None:
        source_supplements.SUPPLEMENTS_DIR = Path(directory)
    try:
        return build_match(match_id, raw, chunks)
    finally:
        source_supplements.SUPPLEMENTS_DIR = original


def _innings(match, number):
    return next(inn for inn in match["innings"] if inn["innings_number"] == number)


def _deliveries(innings):
    return [d for ov in innings["overs"] for d in ov["deliveries"]]


def _totals(innings):
    deliveries = _deliveries(innings)
    extras = {
        key: sum(d["extras"].get(key, 0) for d in deliveries)
        for key in ("wides", "noballs", "byes", "legbyes")
    }
    return (
        sum(d["runs"]["total"] for d in deliveries),
        sum(len(d["wickets"]) for d in deliveries),
        sum(d["is_legal"] for d in deliveries),
        extras,
    )


def _copy_supplement(tmp_dir, match_id, mutate):
    path = Path(tmp_dir) / f"{match_id}.json"
    shutil.copy(SUPPLEMENTS_DIR / f"{match_id}.json", path)
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return Path(tmp_dir)


class SourceSupplementPositiveTests(unittest.TestCase):
    def test_every_fill_supplement_reconciles_and_builds(self):
        for match_id in FILL_MATCHES:
            with self.subTest(match_id=match_id):
                result = _build(match_id)
                self.assertTrue(result.ok, result.error)
                self.assertTrue(result.is_publishable, result.tier)
                self.assertEqual(result.assessment.errors, [])
                inn_no, runs, wickets, balls, extras = EXPECTED[match_id]
                innings = _innings(result.match, inn_no)
                got_runs, got_wkts, got_balls, got_extras = _totals(innings)
                self.assertEqual((got_runs, got_wkts, got_balls), (runs, wickets, balls))
                self.assertEqual(got_extras, extras)
                self.assertEqual(innings["source_supplement"]["mode"], "fill_missing_deliveries")
                self.assertTrue(innings["source_supplement"]["supplement_sha256"])

    def test_replace_supplement_rebuilds_1449663_innings_two(self):
        result = _build(REPLACE_MATCH)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.assessment.errors, [])
        innings = _innings(result.match, 2)
        got_runs, got_wkts, got_balls, got_extras = _totals(innings)
        self.assertEqual((got_runs, got_wkts, got_balls), (106, 10, 84))
        self.assertEqual(got_extras, {"wides": 3, "noballs": 0, "byes": 0, "legbyes": 1})
        self.assertEqual(len(_deliveries(innings)), 87)
        provenance = innings["source_supplement"]
        self.assertEqual(provenance["mode"], "replace_innings_commentary")
        self.assertEqual([s["source_name"] for s in provenance["sources"]], ["Cricbuzz"])
        # Innings 1 is not targeted by the supplement.
        self.assertNotIn("source_supplement", _innings(result.match, 1))

    def test_provenance_records_sources_urls_and_file_sha256(self):
        for match_id in FILL_MATCHES + [REPLACE_MATCH]:
            with self.subTest(match_id=match_id):
                result = _build(match_id)
                self.assertTrue(result.ok, result.error)
                inn_no = EXPECTED[match_id][0]
                innings = _innings(result.match, inn_no)
                provenance = innings["source_supplement"]
                expected_sha = hashlib.sha256(
                    (SUPPLEMENTS_DIR / f"{match_id}.json").read_bytes()
                ).hexdigest()
                self.assertEqual(provenance["supplement_sha256"], expected_sha)
                self.assertTrue(provenance["sources"])
                for source in provenance["sources"]:
                    self.assertTrue(source["source_name"])
                    self.assertTrue(source["source_url"].startswith(("http://", "https://")))
                    self.assertEqual(source["read_date"], "2026-12-19")
                for other in result.match["innings"]:
                    if other["innings_number"] != inn_no:
                        self.assertNotIn("source_supplement", other)

    def test_secondary_sources_are_recorded(self):
        for match_id, expected_names in (
            ("1539736", ["ICC", "Cricbuzz"]),
            ("1174238", ["Cricbuzz", "ICC"]),
            ("1212541", ["Cricbuzz", "ICC"]),
        ):
            with self.subTest(match_id=match_id):
                result = _build(match_id)
                self.assertTrue(result.ok, result.error)
                inn_no = EXPECTED[match_id][0]
                sources = _innings(result.match, inn_no)["source_supplement"]["sources"]
                self.assertEqual([s["source_name"] for s in sources], expected_names)
                ids = [
                    s.get("icc_game_id") or s.get("cricbuzz_match_id") for s in sources
                ]
                self.assertTrue(all(isinstance(value, int) for value in ids))

    def test_non_supplemented_match_is_unchanged(self):
        raw = details()
        raw["content"]["innings"][0].update(
            runs=0, wickets=0, balls=1, penalties=0, wides=0, noballs=0, byes=0, legbyes=0
        )
        result = build_match("100", raw, {1: [ball()]})
        self.assertTrue(result.ok, result.error)
        self.assertNotIn("source_supplement", result.match["innings"][0])


class SourceSupplementNegativeTests(unittest.TestCase):
    def _assert_build_error(self, match_id, directory, fragment):
        raw, chunks = _load_raw(match_id)
        result = _build(match_id, raw, chunks, directory=directory)
        self.assertFalse(result.ok)
        self.assertIn(fragment, result.error or "")

    def test_fill_refuses_to_overwrite_an_existing_espn_position(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                first = data["deliveries"][0]
                first.update(oversActual=0.4, oversUnique=0.04, ballNumber=4)
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "overwrite or duplicate")

    def test_fill_refuses_duplicate_supplement_positions(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                duplicate = copy.deepcopy(data["deliveries"][0])
                duplicate["id"] = "supp:1162727:1:99"
                data["deliveries"].append(duplicate)
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "duplicate supplement delivery position")

    def test_replace_mode_is_refused_for_any_other_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                data["mode"] = "replace_innings_commentary"
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "replace_innings_commentary is only allowed")

    def test_reconciliation_mismatch_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                first = data["deliveries"][0]
                first["totalRuns"] = 1
                first["batsmanRuns"] = 1
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "reconciliation mismatch")

    def test_missing_player_mapping_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                del data["player_map"]["Ashfaq Ahmed"]
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "no reviewed player_map entry")

    def test_mapping_to_unknown_player_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                data["player_map"]["Ashfaq Ahmed"] = 999999
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "not in the stored ESPN scorecard")

    def test_ambiguous_player_mapping_raises(self):
        raw, chunks = _load_raw("1162727")
        raw = copy.deepcopy(raw)
        duplicate = copy.deepcopy(raw["content"]["matchPlayers"]["teamPlayers"][0]["players"][0])
        duplicate["player"]["objectId"] = 999999
        # make sure the duplicated player has the mapped internal id
        duplicate["player"]["id"] = 48131
        raw["content"]["matchPlayers"]["teamPlayers"][0]["players"].append(duplicate)
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                data["evidence"]["espn_scorecard_sha256"] = source_supplements.sha256_hex(raw)
            directory = _copy_supplement(tmp, "1162727", mutate)
            with self.assertRaises(source_supplements.SourceSupplementError) as ctx:
                source_supplements.apply_supplement(
                    "1162727", 1, chunks[1], raw["content"]["innings"][0], raw, {},
                    directory=directory,
                )
        self.assertIn("ambiguous", str(ctx.exception))

    def test_missing_evidence_fields_raise(self):
        for field in ("source_url", "read_date", "quoted_text", "extract",
                      "extract_sha256", "espn_scorecard_snapshot",
                      "espn_scorecard_sha256", "source_name"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                def mutate(data, field=field):
                    del data["evidence"][field]
                directory = _copy_supplement(tmp, "1162727", mutate)
                self._assert_build_error("1162727", directory, "missing evidence field")

    def test_missing_source_id_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                del data["evidence"]["icc_game_id"]
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "icc_game_id and/or cricbuzz_match_id")

    def test_extract_hash_mismatch_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                data["evidence"]["extract_sha256"] = "0" * 64
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "extract_sha256 mismatch")

    def test_espn_scorecard_hash_mismatch_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                data["evidence"]["espn_scorecard_sha256"] = "0" * 64
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "espn_scorecard_sha256 does not match")

    def test_espn_scorecard_snapshot_mismatch_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                data["evidence"]["espn_scorecard_snapshot"]["runs"] = 999
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "espn_scorecard_snapshot does not match")

    def test_missing_file_for_allow_listed_match_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._assert_build_error("1162727", Path(tmp), "expected file")

    def test_unlisted_match_id_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "999999.json"
            path.write_text(json.dumps({"match_id": "999999"}), encoding="utf-8")
            with self.assertRaises(source_supplements.SourceSupplementError) as ctx:
                source_supplements.load_supplement("999999", directory=Path(tmp))
            self.assertIn("not in the reviewed allow-list", str(ctx.exception))

    def test_stale_declared_residual_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            def mutate(data):
                data["disclosed_residuals"] = [{
                    "key": "innings.runs", "card": 999, "derived": 998,
                    "reason": "not an actual difference",
                }]
            directory = _copy_supplement(tmp, "1162727", mutate)
            self._assert_build_error("1162727", directory, "declared residual does not match")


if __name__ == "__main__":
    unittest.main()
