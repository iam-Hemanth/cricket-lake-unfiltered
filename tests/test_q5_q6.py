"""Q5 and Q6: raw card boundaries, innings end events, allocations and phases."""
import json
from pathlib import Path
import unittest

from helpers import ball, details

from src import source_facts, validator
from src.builder import PARSER_VERSION, References, build_match
from src.constructor import construct_match_v3
from src.validator import validate_hundred_contract, validate_match_data

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "q5_q6"
HUNDRED_FIXTURE = Path(__file__).parent / "fixtures" / "hundred" / "1417818.json"


def _load_fixture(mid):
    data = json.loads((FIXTURE_DIR / f"{mid}.json").read_text())
    chunks = {}
    for key, balls in data["commentary"].items():
        if ":" in key:
            label, index = key.split(":", 1)
            chunks[(label, int(index))] = balls
        else:
            chunks[int(key)] = balls
    return data, chunks


def _build_fixture(testcase, mid):
    data, chunks = _load_fixture(mid)
    result = build_match(mid, data["details"], chunks, References())
    testcase.assertTrue(result.ok, result.error)
    testcase.assertEqual(result.tier, "clean")
    testcase.assertEqual(
        validate_match_data(result.match, data["details"]["content"]["innings"]),
        [],
    )
    return result.match, data


def _deliveries(innings):
    return [d for over in innings["overs"] for d in over["deliveries"]]


class FixtureMatchTests(unittest.TestCase):
    """The fixed matches named by the Q5/Q6 plan."""

    def test_wellington_declared_and_follow_on(self):
        match, _ = _build_fixture(self, "1322356")
        innings = match["innings"]
        england_first = innings[0]
        self.assertEqual(england_first["batting_team"], "England")
        self.assertEqual(england_first["source_scorecard"]["runs"], 435)
        self.assertEqual(england_first["source_scorecard"]["wickets"], 8)
        self.assertTrue(england_first["declared"])
        self.assertEqual(england_first["end_event"], "declared")
        self.assertFalse(england_first["follow_on"])
        self.assertFalse(innings[1]["follow_on"])
        self.assertTrue(innings[2]["follow_on"])
        self.assertEqual(innings[2]["batting_team"], "New Zealand")
        self.assertFalse(innings[3]["follow_on"])
        self.assertEqual([i["end_event"] for i in innings],
                         ["declared", "all_out", "all_out", "all_out"])
        self.assertEqual({d["phase"] for inn in innings for d in _deliveries(inn)},
                         {"neutral"})

    def test_2023_final_short_chase_powerplay_note_and_phases(self):
        match, _ = _build_fixture(self, "1370353")
        innings = match["innings"][1]
        self.assertEqual(innings["allocated_legal_balls"], 90)
        self.assertEqual(innings["allocation_source"], "scorecard.totalBalls")
        self.assertEqual(innings["powerplay_balls"], 24)
        self.assertEqual(innings["phase_basis"], "powerplay_note")
        self.assertEqual(innings["end_event"], "target_reached")
        conway = [
            d for d in _deliveries(innings)
            if d["batter_id"] == "espn_379140" and d["phase"] == "powerplay"
        ]
        self.assertEqual(sum(d["runs"]["batter"] for d in conway), 27)
        self.assertEqual(sum(1 for d in conway if d["is_legal"]), 12)
        self.assertIn("middle", {d["phase"] for d in _deliveries(innings)})

    def test_adelaide_2020_india_36_for_9_is_all_out_and_tests_neutral(self):
        match, _ = _build_fixture(self, "1223869")
        india = match["innings"][2]
        self.assertEqual(india["batting_team"], "India")
        self.assertEqual(india["source_scorecard"]["runs"], 36)
        self.assertEqual(india["source_scorecard"]["wickets"], 9)
        self.assertEqual(india["end_event"], "all_out")
        self.assertIsNone(india["allocated_legal_balls"])
        self.assertIsNone(india["powerplay_balls"])
        self.assertEqual({d["phase"] for inn in match["innings"] for d in _deliveries(inn)},
                         {"neutral"})

    def test_rcb_95_for_9_short_innings_and_iyer_powerplay(self):
        match, _ = _build_fixture(self, "1473471")
        rcb = match["innings"][0]
        self.assertEqual(rcb["source_scorecard"]["runs"], 95)
        self.assertEqual(rcb["source_scorecard"]["wickets"], 9)
        self.assertEqual(rcb["allocated_legal_balls"], 84)
        # Raw card event is 5 (overs complete: 95/9 in 14.0 overs, two batters
        # not out); the confirmed code table maps 5 to overs_complete.
        self.assertEqual(rcb["end_event"], "overs_complete")
        chase = match["innings"][1]
        self.assertEqual(chase["powerplay_balls"], 24)
        self.assertEqual(chase["phase_basis"], "powerplay_note")
        iyer = [
            d for d in _deliveries(chase)
            if d["batter_id"] == "espn_642519" and d["phase"] == "powerplay"
        ]
        self.assertEqual(sum(d["runs"]["batter"] for d in iyer), 2)
        self.assertEqual(sum(1 for d in iyer if d["is_legal"]), 2)

    def test_mi_139_for_8_is_overs_complete_with_96_ball_allocation(self):
        match, _ = _build_fixture(self, "1426298")
        mi = match["innings"][1]
        self.assertEqual(mi["batting_team"], "MI")
        self.assertEqual(mi["source_scorecard"]["runs"], 139)
        self.assertEqual(mi["source_scorecard"]["wickets"], 8)
        self.assertEqual(mi["allocated_legal_balls"], 96)
        self.assertEqual(mi["end_event"], "overs_complete")

    def test_q5_card_boundaries_match_raw_cards(self):
        expected = {
            "800469": (64, 22, 18),
            "966747": (21, 3, 20),
            "913657": (73, 21, 16),
        }
        for mid, (fours, sixes, batter_innings) in expected.items():
            match, data = _build_fixture(self, mid)
            entries = [
                entry
                for inn in match["innings"]
                for entry in inn["batter_boundaries"]
            ]
            self.assertEqual(len(entries), batter_innings, mid)
            self.assertEqual(sum(e["fours"] or 0 for e in entries), fours, mid)
            self.assertEqual(sum(e["sixes"] or 0 for e in entries), sixes, mid)
            for inn, raw_inn in zip(match["innings"], data["details"]["content"]["innings"]):
                self.assertNotIn("batter_boundaries", inn["source_scorecard"])
                self.assertEqual(
                    inn["source_scorecard"],
                    source_facts.scorecard_snapshot(raw_inn),
                )
            # Q5 must not change the per-delivery boundary rule: the raw
            # commentary flags (isFour/isSix) still decide delivery.boundary.
            raw_flags = {
                "four": sum(
                    1 for balls in data["commentary"].values() for b in balls
                    if b.get("isFour") is True and b.get("isSix") is not True
                ),
                "six": sum(
                    1 for balls in data["commentary"].values() for b in balls
                    if b.get("isSix") is True and b.get("isFour") is not True
                ),
            }
            delivery_flags = [
                d["boundary"] for inn in match["innings"] for d in _deliveries(inn)
            ]
            self.assertEqual(delivery_flags.count("four"), raw_flags["four"], mid)
            self.assertEqual(delivery_flags.count("six"), raw_flags["six"], mid)
        hales = [
            entry
            for inn in _build_fixture(self, "913657")[0]["innings"]
            for entry in inn["batter_boundaries"]
            if entry["player_id"] == "espn_249866"
        ]
        self.assertEqual(len(hales), 1)
        self.assertEqual((hales[0]["fours"], hales[0]["sixes"]), (22, 4))

    def test_q5_missing_raw_values_stay_null_not_zero(self):
        raw = details()
        raw["content"]["innings"][0]["inningBatsmen"] = [
            {"player": {"id": 1, "objectId": 1001, "name": "P1"},
             "battedType": "yes", "runs": 4, "balls": 1},
            {"player": {"id": 2, "objectId": 1002, "name": "P2"},
             "battedType": "yes", "runs": 0, "balls": 1, "fours": 0, "sixes": 0},
            {"player": {"id": 3, "objectId": 1003, "name": "P3"},
             "battedType": "DNB", "runs": 0, "balls": 0, "fours": 0, "sixes": 0},
        ]
        raw["content"]["innings"][0].update(
            runs=0, wickets=0, balls=1, penalties=0, wides=0, noballs=0,
            byes=0, legbyes=0,
        )
        result = build_match("q5-missing", raw, {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(
            result.match["innings"][0]["batter_boundaries"],
            [
                {"player_id": "espn_1001", "fours": None, "sixes": None},
                {"player_id": "espn_1002", "fours": 0, "sixes": 0},
            ],
        )
        self.assertIsNone(
            _deliveries(result.match["innings"][0])[0]["boundary"])

    def test_aggregate_card_boundaries_never_set_delivery_boundary(self):
        raw = details()
        raw["content"]["innings"][0]["inningBatsmen"][0].update(
            battedType="yes", runs=4, balls=1, fours=1, sixes=0)
        raw["content"]["innings"][0].update(
            runs=4, wickets=0, balls=1, penalties=0, wides=0, noballs=0,
            byes=0, legbyes=0,
        )
        shot = dict(ball())
        shot.update(batsmanRuns=4, totalRuns=4, totalInningRuns=4)
        result = build_match("q5-flag", raw, {1: [shot]}, References())
        self.assertTrue(result.ok, result.error)
        delivery = _deliveries(result.match["innings"][0])[0]
        self.assertIsNone(delivery["boundary"])


class Q6NegativeAndContractTests(unittest.TestCase):
    """Unknown events, fallbacks and the Hundred contract."""

    def test_unknown_event_code_is_unknown_and_not_declared(self):
        raw = details()
        raw["content"]["innings"][0]["event"] = 99
        result = build_match("q6-unknown-code", raw, {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        inn = result.match["innings"][0]
        self.assertEqual(inn["end_event"], "unknown")
        self.assertFalse(inn["declared"])

    def test_code_4_is_unknown(self):
        raw = details()
        raw["content"]["innings"][0]["event"] = 4
        result = build_match("q6-code-4", raw, {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.match["innings"][0]["end_event"], "unknown")

    def test_missing_event_is_unknown_and_not_declared(self):
        raw = details()
        raw["content"]["innings"][0].pop("event", None)
        result = build_match("q6-missing-event", raw, {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        inn = result.match["innings"][0]
        self.assertEqual(inn["end_event"], "unknown")
        self.assertFalse(inn["declared"])

    def test_declared_raw_flag_without_event_code(self):
        raw = details()
        raw["content"]["innings"][0]["isDeclared"] = True
        result = build_match("q6-raw-declared", raw, {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        inn = result.match["innings"][0]
        self.assertEqual(inn["end_event"], "unknown")
        self.assertTrue(inn["declared"])

    def test_limited_overs_without_note_uses_format_default(self):
        raw = details()
        raw["content"]["innings"][0].update(
            runs=0, wickets=0, balls=1, penalties=0, wides=0, noballs=0,
            byes=0, legbyes=0,
        )
        result = build_match("q6-default-t20", raw, {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        inn = result.match["innings"][0]
        self.assertEqual(inn["powerplay_balls"], 36)
        self.assertEqual(inn["phase_basis"], "format_default")
        self.assertEqual(_deliveries(inn)[0]["phase"], "powerplay")

    def test_odi_without_note_uses_60_ball_default(self):
        raw = details()
        raw["match"].update(
            format="ODI", generalClassId=5, internationalClassId=2,
            series={"name": "ODI series", "season": "2023"},
        )
        raw["content"]["innings"][0].update(
            runs=0, wickets=0, balls=1, penalties=0, wides=0, noballs=0,
            byes=0, legbyes=0,
        )
        result = build_match("q6-default-odi", raw, {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        inn = result.match["innings"][0]
        self.assertEqual(inn["powerplay_balls"], 60)
        self.assertEqual(inn["phase_basis"], "format_default")

    def test_powerplay_note_parsing_overs_conversion_and_rejections(self):
        self.assertEqual(source_facts.parse_powerplay_end(
            "Powerplay 1: Overs 0.1 - 4.0 (Mandatory - 52 runs, 0 wicket)"), 24)
        self.assertEqual(source_facts.parse_powerplay_end(
            "Powerplay 1: Overs 0.1 - 5.6 (Mandatory - 28 runs, 3 wickets)"), 36)
        self.assertEqual(source_facts.parse_powerplay_end(
            "Powerplay 1: Overs 1 - 6, 52 runs, 0 wickets"), 36)
        self.assertEqual(source_facts.parse_powerplay_end(
            "Powerplay 1: Balls 1 - 25 (Mandatory - 39 runs, 1 wicket)"), 25)
        self.assertIsNone(source_facts.parse_powerplay_end(
            "Powerplay 2: Overs 10.1 - 40.0 (Mandatory - 114 runs, 6 wickets)"))
        self.assertIsNone(source_facts.parse_powerplay_end(
            "Batting Powerplay 45.1-50.0"))

    def test_hundred_fixture_still_passes_hundred_contract(self):
        data = json.loads(HUNDRED_FIXTURE.read_text())
        chunks = {int(k): v for k, v in data["commentary"].items()}
        match, error = construct_match_v3("1417818", data["details"], chunks, {})
        self.assertIsNone(error)
        self.assertEqual(validate_hundred_contract(match), [])
        self.assertEqual(
            validate_match_data(match, data["details"]["content"]["innings"]), [])
        # The Hundred's own metadata fields stay as hundred.innings_metadata
        # computed them.
        for inn in match["innings"]:
            self.assertIn(inn["phase_basis"],
                          ("nominal_conditions", "special_innings", "unknown"))

    def test_parser_version_bumped(self):
        self.assertEqual(PARSER_VERSION, "3.5.0-unified")

    def test_other_limited_overs_buckets_keep_neutral_phase_with_unknown_metadata(self):
        raw = details()
        raw["match"].update(
            format="T20", generalClassId=13, internationalClassId=None,
            series={"name": "Other T20 league", "season": "2023"},
        )
        raw["content"]["innings"][0].update(
            runs=0, wickets=0, balls=1, penalties=0, wides=0, noballs=0,
            byes=0, legbyes=0,
        )
        result = build_match("q6-other-t20", raw, {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.match["meta"]["format_bucket"], "OtherT20")
        inn = result.match["innings"][0]
        self.assertIsNone(inn["powerplay_balls"])
        self.assertEqual(inn["phase_basis"], "unknown")
        self.assertEqual({d["phase"] for d in _deliveries(inn)}, {"neutral"})


if __name__ == "__main__":
    unittest.main()
