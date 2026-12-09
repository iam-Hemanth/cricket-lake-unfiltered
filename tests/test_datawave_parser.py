"""The data-wave parser items: Q1 boundary, Q2 longName, Q3 stage/group,
X1 date of birth, X3 captain/keeper, and Q4 schedule-only records."""
import unittest

from helpers import ball, details

from src import schedule_only
from src.builder import (
    PARSER_VERSION, References, build_match, build_schedule_only_match,
)
from src.catalog_fields import extract_catalog_metadata
from src.stage import derive_stage
from src.validator import validate_match_data


def _clean_payload(runs=0):
    payload = details()
    payload["content"]["innings"][0].update(
        runs=runs, wickets=0, balls=1, penalties=0, wides=0, noballs=0,
        byes=0, legbyes=0,
    )
    return payload


class BoundaryTests(unittest.TestCase):
    """Q1: the commentary ball's isFour/isSix flags become delivery.boundary."""

    def _boundary(self, **flags):
        payload = _clean_payload(runs=4)
        shot = dict(ball())
        shot.update(batsmanRuns=4, totalRuns=4, totalInningRuns=4, **flags)
        result = build_match("600", payload, {1: [shot]}, References())
        self.assertTrue(result.ok, result.error)
        return result.match["innings"][0]["overs"][0]["deliveries"][0], result

    def test_four(self):
        delivery, _ = self._boundary(isFour=True, isSix=False)
        self.assertEqual(delivery["boundary"], "four")

    def test_six(self):
        delivery, _ = self._boundary(isFour=False, isSix=True)
        self.assertEqual(delivery["boundary"], "six")

    def test_neither(self):
        delivery, _ = self._boundary()
        self.assertIsNone(delivery["boundary"])

    def test_both_flags_conflict_is_null_and_disclosed(self):
        delivery, result = self._boundary(isFour=True, isSix=True)
        self.assertIsNone(delivery["boundary"])
        notes = result.match["meta"]["normalization_notes"]
        self.assertTrue(any(note.get("rule_id") == "conflicting_boundary_flags"
                            for note in notes))


class RegistryTests(unittest.TestCase):
    """Q2 full names, X1 date of birth, X3 captain and keeper."""

    def _payload(self):
        payload = _clean_payload()
        group_a = payload["content"]["matchPlayers"]["teamPlayers"][0]
        group_b = payload["content"]["matchPlayers"]["teamPlayers"][1]
        group_a["players"][0]["player"]["longName"] = "Player One Full"
        group_a["players"][0]["player"]["dateOfBirth"] = {
            "year": 1990, "month": 12, "date": 30}
        group_a["players"][0]["playerRoleType"] = "C"
        group_b["players"][0]["playerRoleType"] = "WK"
        payload["match"]["teams"][0]["captain"] = {"objectId": 1001}
        return payload

    def test_long_name_wins(self):
        result = build_match("700", self._payload(), {1: [ball()]}, References())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.match["players"]["espn_1001"]["name"],
                         "Player One Full")

    def test_date_of_birth(self):
        result = build_match("701", self._payload(), {1: [ball()]}, References())
        self.assertEqual(result.match["players"]["espn_1001"]["date_of_birth"],
                         "1990-12-30")
        self.assertIsNone(result.match["players"]["espn_1002"]["date_of_birth"])

    def test_captain_and_keeper_per_team(self):
        result = build_match("702", self._payload(), {1: [ball()]}, References())
        roles = result.match["team_roles"]
        self.assertEqual(roles["A"]["captain_id"], "espn_1001")
        self.assertIsNone(roles["A"]["keeper_id"])
        self.assertEqual(roles["B"]["keeper_id"], "espn_1012")
        self.assertIsNone(roles["B"]["captain_id"])

    def test_conflicting_birth_dates_stay_null(self):
        payload = self._payload()
        # The same internal player appears on a scorecard line with another DOB.
        payload["content"]["innings"][0]["inningBatsmen"][0]["player"]["dateOfBirth"] = {
            "year": 1991, "month": 1, "date": 1}
        result = build_match("703", payload, {1: [ball()]}, References())
        self.assertIsNone(result.match["players"]["espn_1001"]["date_of_birth"])
        self.assertTrue(any(issue.get("reason") == "conflicting_date_of_birth"
                            for issue in result.match["meta"]["identity_issues"]))


class StageTests(unittest.TestCase):
    """Q3: ICC pool groups and IPL qualifying matches."""

    def test_pool_group(self):
        stage = derive_stage({"title": "2nd Match, Pool A"})
        self.assertEqual(stage["match_group"], "Pool A")
        self.assertEqual(stage["match_number"], 2)

    def test_qualifying_match(self):
        stage = derive_stage({"title": "1st Qualifying Match"})
        self.assertEqual(stage["match_stage"], "Qualifier 1")
        self.assertEqual(stage["match_number"], 1)


class ScheduleOnlyTests(unittest.TestCase):
    """Q4: a record with no innings for a match ESPN lists without a scorecard."""

    def _entry(self, status="Match abandoned without a ball bowled", winner=None):
        return {
            "objectId": 1473496,
            "startDate": "2025-05-17T00:00:00.000Z",
            "state": "POST",
            "statusText": status,
            "statusEng": "ABANDONED",
            "title": "58th Match",
            "format": "T20",
            "generalClassId": 6,
            "internationalClassId": None,
            "season": "2025",
            "series": {"objectId": 1449924, "name": "IPL", "season": "2025",
                       "trophyId": 117},
            "teams": [
                {"team": {"objectId": 1, "name": "RCB"}},
                {"team": {"objectId": 2, "name": "KKR"}},
            ],
            "ground": {"name": "M. Chinnaswamy Stadium", "town": {"name": "Bengaluru"}},
            "winnerTeamId": winner,
            "hasScorecard": True,
        }

    def test_no_play_rule(self):
        self.assertTrue(schedule_only.is_no_play(self._entry()))
        self.assertTrue(schedule_only.is_no_play(
            self._entry("Zimbabwe won (walkover without a ball bowled)")))
        self.assertTrue(schedule_only.is_no_play(self._entry("Match cancelled")))
        postponed = self._entry("")
        postponed["statusEng"] = "POSTPONED"
        self.assertFalse(schedule_only.is_no_play(postponed))
        completed = self._entry("RCB won by 5 wickets")
        completed["statusEng"] = "RESULT"
        self.assertFalse(schedule_only.is_no_play(completed))

    def test_record_shape(self):
        result = build_schedule_only_match(
            "1473496", self._entry(), References(), source_series_id=16622)
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.tier, "abandoned")
        match = result.match
        self.assertEqual(match["innings"], [])
        self.assertEqual(match["playing_xi"], {})
        self.assertEqual(match["meta"]["teams"], ["RCB", "KKR"])
        self.assertEqual(match["meta"]["validation_status"], "abandoned")
        self.assertEqual(match["meta"]["source_coverage"], "schedule_only")
        self.assertEqual(match["meta"]["match_number"], 58)
        self.assertEqual(match["outcome"]["result"], "no result")
        self.assertIsNone(match["outcome"]["winner"])
        self.assertEqual(match["meta"]["parser_version"], PARSER_VERSION)
        self.assertEqual(match["meta"]["source_series_id"], 16622)
        fallback = build_schedule_only_match("1473496", self._entry(), References())
        self.assertEqual(fallback.match["meta"]["source_series_id"], 1449924)
        identity, index_meta = extract_catalog_metadata(match)
        self.assertEqual((identity["team1"], identity["team2"]), ("RCB", "KKR"))
        self.assertEqual(index_meta["date"], "2025-05-17")
        self.assertEqual(validate_match_data(match), [])

    def test_walkover_keeps_the_winner(self):
        entry = self._entry("Zimbabwe won (walkover without a ball bowled)", winner=1)
        entry["teams"] = [
            {"team": {"objectId": 1, "name": "Zimbabwe"}},
            {"team": {"objectId": 2, "name": "England"}},
        ]
        result = build_schedule_only_match("66427", entry, References())
        self.assertEqual(result.match["outcome"]["result"], "walkover")
        self.assertEqual(result.match["outcome"]["winner"], "Zimbabwe")


if __name__ == "__main__":
    unittest.main()
