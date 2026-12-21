import json
from pathlib import Path
import unittest

from jsonschema import Draft202012Validator

from src.builder import build_match
from helpers import ball, details

FIXTURES = Path(__file__).parent / "fixtures" / "future"
SCHEMA = json.loads((Path(__file__).parent.parent / "schema" / "schema.json").read_text())


def _load(mid):
    fixture = json.loads((FIXTURES / f"{mid}.json").read_text())
    commentary = {}
    for key, balls in fixture["commentary"].items():
        commentary_key = int(key) if key.isdigit() else tuple(key.split(":"))
        commentary[commentary_key] = balls
    return fixture, fixture["raw_details"], commentary


def _build(mid):
    fixture, raw, commentary = _load(mid)
    result = build_match(fixture["match_id"], raw, commentary)
    assert result.ok, result.error
    return result.match


def _deliveries(match):
    return [delivery for inning in match["innings"] for over in inning["overs"]
            for delivery in over["deliveries"]]


class FixtureProvenanceTests(unittest.TestCase):
    def test_fixtures_record_archive_member_sha256(self):
        files = sorted(FIXTURES.glob("*.json"))
        self.assertTrue(files)
        for path in files:
            fixture = json.loads(path.read_text())
            provenance = fixture["provenance"]
            self.assertEqual(provenance["release"], "lake-raw")
            self.assertTrue(provenance["archive"].startswith("raw_shard_"))
            self.assertIn("scorecard.json.gz", provenance["source_sha256"])
            for digest in provenance["source_sha256"].values():
                self.assertEqual(len(digest), 64)
                int(digest, 16)


class FieldingTests(unittest.TestCase):
    def test_dropped_catch_event_keeps_fielder_id(self):
        match = _build("1136576")
        balls = {d["actual_delivery"]: d for d in _deliveries(match)}
        events = balls["11.1"]["fielding_events"]
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["type"], "dropped_catch")
        self.assertEqual(events[0]["fielders"], [
            {"name": "DJ Hooda", "player_id": "espn_497121"},
        ])
        self.assertIsNone(balls["19.6"]["fielding_events"])

    def test_run_out_and_stumping_chances(self):
        match = _build("1144512")
        events = {d["actual_delivery"]: d["fielding_events"] for d in _deliveries(match)}
        self.assertEqual(events["49.6"], [{
            "type": "run_out_chance",
            "fielders": [{"name": "F du Plessis", "player_id": "espn_44828"}],
        }])
        self.assertIsNone(events["49.5"])

        match = _build("1185856")
        events = {d["actual_delivery"]: d["fielding_events"] for d in _deliveries(match)}
        self.assertEqual(events["3.1"][0]["type"], "run_out_chance")
        self.assertEqual(events["15.6"], [{
            "type": "stumping_chance",
            "fielders": [{"name": "J Charles", "player_id": "espn_333066"}],
        }])

    def test_innings_fielding_stats_preserve_zero_and_null(self):
        match = _build("1473472")
        first, second = match["innings"][0], match["innings"][1]
        self.assertEqual(first["fielding_stats"], {
            "catches_dropped": 2, "catches": 7, "runs_saved": 3,
        })
        self.assertEqual(second["fielding_stats"], {
            "catches_dropped": 1, "catches": 2, "runs_saved": None,
        })
        self.assertIsNone(_build("1136576")["innings"][0]["fielding_stats"])

    def test_zero_fielding_stats_stay_zero_not_null(self):
        raw = details()
        raw["content"]["innings"][0].update(catchesDropped=0, catches=0, runsSaved=0)
        result = build_match("zero", raw, {1: [ball()]})
        self.assertTrue(result.ok)
        self.assertEqual(result.match["innings"][0]["fielding_stats"], {
            "catches_dropped": 0, "catches": 0, "runs_saved": 0,
        })


class TimestampTests(unittest.TestCase):
    def test_source_timestamp_is_exact_string(self):
        match = _build("1195584")
        stamps = {d["actual_delivery"]: d["source_timestamp"] for d in _deliveries(match)}
        self.assertEqual(stamps["19.5"], "2019-12-26T09:44:41.000Z")
        self.assertEqual(stamps["19.6"], "2019-12-26T09:45:15.000Z")

    def test_absent_timestamp_is_null(self):
        match = _build("351680")
        for delivery in _deliveries(match):
            self.assertIsNone(delivery["source_timestamp"])


class CloseOfPlayTests(unittest.TestCase):
    def test_close_of_play_entries(self):
        match = _build("1223869")
        entries = match["meta"]["close_of_play"]
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0], {
            "day_number": 1, "date": "2020-12-17", "innings_number": 1, "team": "India",
            "player1_id": "espn_279810", "player1_name": "WP Saha",
            "player2_id": "espn_26421", "player2_name": "R Ashwin",
            "player1_runs": 9, "player2_runs": 15, "overs": 89,
            "runs": 233, "wickets": 6, "event": None,
        })
        self.assertEqual(entries[2]["day_number"], 3)
        self.assertEqual(entries[2]["event"], 3)
        self.assertIsNone(entries[2]["player1_id"])
        self.assertIsNone(entries[2]["player1_name"])

        test_2008 = _build("351680")["meta"]["close_of_play"]
        self.assertEqual(len(test_2008), 4)
        self.assertEqual(test_2008[3]["event"], 1)
        self.assertIsNone(_build("1370353")["meta"]["close_of_play"])


class NotesTests(unittest.TestCase):
    def test_session_events_keep_text_day_and_over(self):
        match = _build("1223869")
        first = match["innings"][0]["session_events"]
        self.assertEqual(first[0], {
            "type": "drinks", "day": 1, "innings_number": 1, "over": 12.0,
            "text": "Drinks: India - 25/1 in 12.0 overs (MA Agarwal 10, CA Pujara 14)",
        })
        self.assertEqual([e["type"] for e in first[:4]], ["drinks", "lunch", "drinks", "tea"])
        self.assertEqual(first[-1]["type"], "innings_break")
        self.assertEqual(first[-1]["day"], 2)
        self.assertEqual(first[-1]["over"], 93.1)

    def test_powerplay_and_unrecognized_notes_are_ignored(self):
        match = _build("1370353")
        texts = [e["text"] for inn in match["innings"] for e in inn["session_events"]]
        self.assertFalse(any(text.startswith("Powerplay") for text in texts))
        self.assertNotIn("Reserve day used", texts)
        second = match["innings"][1]["session_events"]
        self.assertEqual(second[0], {
            "type": "rain", "day": None, "innings_number": 2, "over": None,
            "text": "Rain: Chennai Super Kings - 0/0",
        })
        self.assertEqual(second[1]["over"], 0.3)

    def test_new_ball_events_parse_stated_over_only(self):
        match = _build("1223869")
        self.assertEqual(match["innings"][0]["new_ball_events"], [{
            "innings_number": 1, "over": 80.1, "text": "New ball taken at 80.1 overs",
        }])
        match = _build("1119552")
        self.assertEqual(match["innings"][1]["new_ball_events"][0]["over"], 80.0)
        self.assertEqual(match["innings"][2]["new_ball_events"][0]["over"], 82.0)

        raw = details()
        raw["content"]["notes"] = {"groups": [{"type": "DAY", "day": 1, "notes": [
            "A innings",
            "New ball taken",
            "Drinks: A - 10/1 in 5.0 overs (P1 5, P2 4)",
            "Not a recognized note: A - 20/1",
        ]}]}
        result = build_match("notes", raw, {1: [ball()]})
        self.assertTrue(result.ok)
        inning = result.match["innings"][0]
        self.assertEqual(inning["new_ball_events"], [{
            "innings_number": 1, "over": None, "text": "New ball taken",
        }])
        self.assertEqual(len(inning["session_events"]), 1)
        self.assertEqual(inning["session_events"][0]["type"], "drinks")


class DRSAndPhaseTests(unittest.TestCase):
    def test_drs_reviews_resolve_players_and_team(self):
        match = _build("1359488")
        review = match["innings"][0]["drs_reviews"][0]
        self.assertEqual(review, {
            "overs_actual": 1.3, "balls_actual": None, "review_team": "PBKS",
            "review_side": "batting", "umpire_name": "BNJ Oxenford",
            "umpire_espn_id": 7029, "batsman_id": "espn_721867",
            "bowler_id": "espn_696401", "decision_challenge_type": 1,
            "decision_challenge_sub_type": 4, "is_umpire_call": False,
            "result_type": "upheld", "original_decision": "out",
            "drs_decision": "notout", "remaining_count": None,
        })
        self.assertEqual(len(match["innings"][0]["drs_reviews"]), 5)
        self.assertIsNone(_build("1223869")["innings"][0]["drs_reviews"])

    def test_phase_groups_keep_raw_ranges_and_totals(self):
        match = _build("1003889")
        groups = match["innings"][0]["phase_groups"]
        self.assertEqual([g["type"] for g in groups],
                         ["POWERPLAY", "MIDDLE_OVERS", "FINAL_OVERS"])
        self.assertEqual(groups[0], {
            "type": "POWERPLAY", "start_over": 1, "end_over": 6,
            "overs_runs": 66, "overs_wickets": 1, "total_runs": 66,
            "total_wickets": 1, "is_complete": True,
        })
        self.assertEqual(groups[2]["start_over"], 17)
        self.assertEqual(groups[2]["end_over"], 20)
        self.assertIsNone(_build("1223869")["innings"][0]["phase_groups"])


class AbsentKeyTests(unittest.TestCase):
    def test_absent_keys_are_null_and_schema_valid(self):
        result = build_match("absent", details(), {1: [ball()]})
        self.assertTrue(result.ok)
        match = result.match
        self.assertIsNone(match["meta"]["close_of_play"])
        inning = match["innings"][0]
        for key in ("fielding_stats", "session_events", "new_ball_events",
                    "drs_reviews", "phase_groups"):
            self.assertIsNone(inning[key], key)
        delivery = inning["overs"][0]["deliveries"][0]
        self.assertIsNone(delivery["fielding_events"])
        self.assertIsNone(delivery["source_timestamp"])
        validator = Draft202012Validator(SCHEMA)
        self.assertEqual(list(validator.iter_errors(match)), [])

    def test_present_fixtures_validate_against_schema(self):
        validator = Draft202012Validator(SCHEMA)
        for path in sorted(FIXTURES.glob("*.json")):
            fixture = json.loads(path.read_text())
            result = build_match(fixture["match_id"], fixture["raw_details"],
                                 {int(k): v for k, v in fixture["commentary"].items()})
            self.assertTrue(result.ok, path.name)
            errors = list(validator.iter_errors(result.match))
            self.assertEqual(errors, [], [e.message for e in errors])


if __name__ == "__main__":
    unittest.main()
