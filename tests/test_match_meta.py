"""Stream M: source-backed match metadata and player traits through build_match()."""
import copy
import json
from pathlib import Path
import unittest

from src import schedule_only
from src.builder import References, build_match, build_schedule_only_match

FIXTURES = Path(__file__).parent / "fixtures" / "future_meta"


def _load(mid):
    return json.loads((FIXTURES / f"{mid}.json").read_text())


def _build(mid):
    fixture = _load(mid)
    result = build_match(mid, fixture["details"], fixture["commentary"], References())
    return fixture, result


class FixtureProvenanceTests(unittest.TestCase):
    def test_fixtures_record_source_archive_member_and_sha256(self):
        expected = {
            "1370353": ("raw_shard_49.tar.gz", "1370353/scorecard.json.gz"),
            "1223869": ("raw_shard_61.tar.gz", "1223869/scorecard.json.gz"),
            "351680": ("raw_shard_00.tar.gz", "351680/scorecard.json.gz"),
            "335357": ("raw_shard_61.tar.gz", "335357/scorecard.json.gz"),
        }
        for mid, (archive, member) in expected.items():
            fixture = _load(mid)
            self.assertEqual(fixture["source_match_id"], mid)
            self.assertEqual(fixture["source_archive"], archive)
            self.assertEqual(fixture["source_member"], member)
            self.assertRegex(fixture["source_sha256"], r"^[0-9a-f]{64}$")


class DayNightTests(unittest.TestCase):
    def test_ipl_final_night(self):
        _, result = _build("1370353")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.match["meta"]["day_night"], "day/night")
        self.assertEqual(result.match["meta"]["floodlit"], "night")

    def test_adelaide_test_daynight(self):
        _, result = _build("1223869")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.match["meta"]["day_night"], "day/night")
        self.assertEqual(result.match["meta"]["floodlit"], "daynight")

    def test_2008_test_day(self):
        _, result = _build("351680")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.match["meta"]["day_night"], "day")
        self.assertEqual(result.match["meta"]["floodlit"], "day")

    def test_floodlit_odi_night(self):
        _, result = _build("335357")
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.match["meta"]["day_night"], "day/night")
        self.assertEqual(result.match["meta"]["floodlit"], "night")

    def test_absent_floodlit_is_null_and_daynight_is_ignored(self):
        fixture = _load("335357")
        payload = copy.deepcopy(fixture["details"])
        payload["match"].pop("floodlit", None)
        payload["match"]["dayNight"] = True
        result = build_match("absent-dn", payload, {}, References())
        self.assertTrue(result.ok, result.error)
        self.assertIsNone(result.match["meta"]["day_night"])
        self.assertIsNone(result.match["meta"]["floodlit"])

    def test_unknown_floodlit_is_null_and_raw_value_is_kept(self):
        fixture = _load("335357")
        payload = copy.deepcopy(fixture["details"])
        payload["match"]["floodlit"] = "twilight"
        result = build_match("unknown-dn", payload, {}, References())
        self.assertTrue(result.ok, result.error)
        self.assertIsNone(result.match["meta"]["day_night"])
        self.assertEqual(result.match["meta"]["floodlit"], "twilight")

    def test_schedule_only_uses_floodlit_and_null_when_absent(self):
        entry = {
            "objectId": 1473496, "startDate": "2025-05-17T00:00:00.000Z",
            "state": "POST", "statusText": "Match abandoned without a ball bowled",
            "statusEng": "ABANDONED", "title": "58th Match", "format": "T20",
            "generalClassId": 6, "internationalClassId": None, "season": "2025",
            "series": {"objectId": 1449924, "name": "IPL", "season": "2025"},
            "teams": [{"team": {"objectId": 1, "name": "RCB"}},
                      {"team": {"objectId": 2, "name": "KKR"}}],
            "ground": {"name": "M. Chinnaswamy Stadium"},
        }
        for floodlit, day_night in (("day", "day"), ("night", "day/night"),
                                    ("daynight", "day/night")):
            result = build_schedule_only_match(
                "1473496", dict(entry, floodlit=floodlit), References())
            self.assertTrue(result.ok, result.error)
            self.assertEqual(result.match["meta"]["day_night"], day_night)
            self.assertEqual(result.match["meta"]["floodlit"], floodlit)
        absent = build_schedule_only_match(
            "1473496", dict(entry, dayNight=True), References())
        self.assertTrue(absent.ok, absent.error)
        self.assertIsNone(absent.match["meta"]["day_night"])
        self.assertIsNone(absent.match["meta"]["floodlit"])
        self.assertTrue(schedule_only.is_no_play(entry))


class OfficialsAndTraitsTests(unittest.TestCase):
    def test_ipl_final_officials_and_roles(self):
        _, result = _build("1370353")
        self.assertTrue(result.ok, result.error)
        match = result.match
        officials = match["meta"]["officials"]
        self.assertEqual([o["role"] for o in officials],
                         ["umpire", "umpire", "tv_umpire", "match_referee", "reserve_umpire"])
        self.assertEqual(officials[0], {
            "role": "umpire", "name": "Nitin Menon", "espn_id": 30988,
            "source_internal_id": 8538, "country_id": 6,
        })
        self.assertEqual(officials[2]["name"], "KN Ananthapadmanabhan")
        self.assertEqual(officials[3]["name"], "Javagal Srinath")
        self.assertEqual(officials[4]["name"], "Jayaraman Madanagopal")
        for official in officials:
            self.assertNotIn(f"espn_{official['espn_id']}", match["players"])
        little = match["players"]["espn_928067"]
        self.assertEqual(little["name"], "Josh Little")
        self.assertEqual(little["role"], "bowler")
        self.assertIs(little["is_overseas"], True)
        saha = match["players"]["espn_279810"]
        self.assertEqual(saha["role"], "wicketkeeper batter")
        self.assertIs(saha["is_overseas"], False)
        self.assertEqual(match["players"]["espn_625371"]["role"], "allrounder")
        self.assertEqual(match["meta"]["series_result"]["lead_team_name"], "CSK")
        self.assertEqual(match["meta"]["series_result"]["result_type"], 1)
        self.assertIsNone(match["meta"]["series_match_number"])
        self.assertIsNone(match["meta"]["series_total_matches"])
        self.assertEqual(match["meta"]["rain_rule_type"], 9)
        self.assertIsNone(match["outcome"]["win_by_balls"])
        self.assertIsNone(match["meta"]["debut_players"])

    def test_adelaide_test_debut_and_series(self):
        _, result = _build("1223869")
        self.assertTrue(result.ok, result.error)
        match = result.match
        self.assertEqual(match["meta"]["debut_players"], [{
            "player_id": "espn_1076713", "espn_id": 1076713,
            "name": "Cameron Green", "team": "Australia", "class_id": 1,
        }])
        self.assertEqual(match["meta"]["series_match_number"], 1)
        self.assertEqual(match["meta"]["series_total_matches"], 4)
        series = match["meta"]["series_result"]
        self.assertEqual(series["lead_team_id"], 2)
        self.assertEqual(series["lead_team_name"], "Australia")
        self.assertEqual((series["lead_type"], series["lead_how_won"], series["result_type"]),
                         (1, 1, 6))
        self.assertEqual(series["matches_won_by_lead_team"], 1)
        self.assertIsNone(match["meta"]["rain_rule_type"])
        self.assertIsNone(match["outcome"]["win_by_balls"])
        self.assertEqual(match["players"]["espn_1076713"]["role"], "batting allrounder")
        self.assertIs(match["players"]["espn_1076713"]["is_overseas"], False)

    def test_2008_test_day_and_series(self):
        _, result = _build("351680")
        self.assertTrue(result.ok, result.error)
        match = result.match
        self.assertIsNone(match["meta"]["debut_players"])
        self.assertEqual(match["meta"]["series_match_number"], 2)
        self.assertEqual(match["meta"]["series_total_matches"], 2)
        self.assertEqual(match["meta"]["series_result"]["matches_won_by_lead_team"], 2)
        self.assertEqual(match["players"]["espn_38699"]["name"], "Ross Taylor")
        self.assertEqual(match["players"]["espn_38699"]["role"], "middle-order batter")
        self.assertIs(match["players"]["espn_38699"]["is_overseas"], True)

    def test_floodlit_odi_win_by_balls_and_absent_series(self):
        _, result = _build("335357")
        self.assertTrue(result.ok, result.error)
        match = result.match
        self.assertEqual(match["outcome"]["win_by_balls"], 182)
        self.assertIsNone(match["meta"]["rain_rule_type"])
        self.assertIsNone(match["meta"]["series_result"])
        self.assertIsNone(match["meta"]["series_match_number"])
        self.assertIsNone(match["meta"]["series_total_matches"])
        self.assertIsNone(match["meta"]["debut_players"])
        self.assertEqual(match["players"]["espn_56194"]["role"], "opening batter")

    def test_absent_metadata_keys_stay_null(self):
        fixture = _load("335357")
        payload = copy.deepcopy(fixture["details"])
        match = payload["match"]
        for key in ("floodlit", "umpires", "tvUmpires", "matchReferees",
                    "reserveUmpires", "debutPlayers", "statusData"):
            match.pop(key, None)
        payload["content"].pop("supportInfo", None)
        for group in payload["content"]["matchPlayers"]["teamPlayers"]:
            for entry in group["players"]:
                entry.pop("isOverseas", None)
                entry["player"].pop("playingRoles", None)
        result = build_match("absent-meta", payload, {}, References())
        self.assertTrue(result.ok, result.error)
        meta = result.match["meta"]
        self.assertIsNone(meta["day_night"])
        self.assertIsNone(meta["floodlit"])
        self.assertIsNone(meta["officials"])
        self.assertIsNone(meta["debut_players"])
        self.assertIsNone(meta["series_match_number"])
        self.assertIsNone(meta["series_total_matches"])
        self.assertIsNone(meta["series_result"])
        self.assertIsNone(meta["rain_rule_type"])
        self.assertIsNone(result.match["outcome"]["win_by_balls"])
        for record in result.match["players"].values():
            self.assertIsNone(record["role"])
            self.assertIsNone(record["is_overseas"])

    def test_conflicting_player_traits_stay_null_and_are_disclosed(self):
        fixture = _load("335357")
        payload = copy.deepcopy(fixture["details"])
        group = payload["content"]["matchPlayers"]["teamPlayers"][0]
        first = group["players"][0]
        duplicate = copy.deepcopy(first)
        duplicate["player"]["playingRoles"] = ["bowler"]
        duplicate["isOverseas"] = not first["isOverseas"]
        group["players"].append(duplicate)
        result = build_match("conflict-traits", payload, {}, References())
        self.assertTrue(result.ok, result.error)
        pid = f"espn_{first['player']['objectId']}"
        record = result.match["players"][pid]
        self.assertIsNone(record["role"])
        self.assertIsNone(record["is_overseas"])
        issues = result.match["meta"]["identity_issues"]
        self.assertTrue(any(i.get("reason") == "conflicting_player_traits"
                            and i.get("player_id") == pid and i.get("trait") == "role"
                            for i in issues))
        self.assertTrue(any(i.get("reason") == "conflicting_player_traits"
                            and i.get("player_id") == pid and i.get("trait") == "is_overseas"
                            for i in issues))


if __name__ == "__main__":
    unittest.main()
