import json
from pathlib import Path
import unittest

from src.participants import BOWLING_STYLE_TRAITS, build_participant_registry

FIXTURES = Path(__file__).parent / "fixtures" / "traits"


def _details(players):
    return {"content": {"innings": [
        {"inningBatsmen": [{"player": p} for p in players], "inningBowlers": []}
    ]}}


def _player(name, **overrides):
    base = {"id": 1, "objectId": 1, "name": name, "longName": name,
            "battingStyles": [], "longBattingStyles": [],
            "bowlingStyles": [], "longBowlingStyles": []}
    base.update(overrides)
    return base


class PlayerTraitTests(unittest.TestCase):
    def test_left_handed_spinner(self):
        data = json.loads((FIXTURES / "1550709_players.json").read_text())
        fakhar = next(p for p in data["players"] if p["name"] == "Fakhar Zaman")
        _, registry, issues = build_participant_registry(_details([fakhar]), {})
        record = registry["espn_512191"]
        self.assertEqual(record["batting_hand"], "left")
        self.assertEqual(record["bowling_style"], "slow left-arm orthodox")
        self.assertEqual(record["bowling_style_code"], "sla")
        self.assertEqual(record["bowling_arm"], "left")
        self.assertEqual(record["bowling_type"], "spin")
        self.assertEqual(issues, [])

    def test_right_handed_pacer(self):
        data = json.loads((FIXTURES / "1022593_players.json").read_text())
        _, registry, issues = build_participant_registry(_details(data["players"]), {})
        record = registry["espn_253802"]
        self.assertEqual(record["batting_hand"], "right")
        self.assertEqual(record["bowling_style"], "right-arm medium")
        self.assertEqual(record["bowling_style_code"], "rm")
        self.assertEqual(record["bowling_arm"], "right")
        self.assertEqual(record["bowling_type"], "pace")
        self.assertEqual(issues, [])

    def test_empty_style_lists_stay_null(self):
        data = json.loads((FIXTURES / "1550709_players.json").read_text())
        farhan = next(p for p in data["players"] if p["name"] == "Sahibzada Farhan")
        _, registry, issues = build_participant_registry(_details([farhan]), {})
        record = registry["espn_647785"]
        self.assertEqual(record["batting_hand"], "right")
        self.assertIsNone(record["bowling_style"])
        self.assertIsNone(record["bowling_style_code"])
        self.assertIsNone(record["bowling_arm"])
        self.assertIsNone(record["bowling_type"])
        self.assertEqual(issues, [])

    def test_multiple_styles_take_the_primary(self):
        data = json.loads((FIXTURES / "1550709_players.json").read_text())
        hasan = next(p for p in data["players"] if p["name"] == "Hasan Nawaz")
        _, registry, issues = build_participant_registry(_details([hasan]), {})
        record = registry["espn_1398125"]
        self.assertEqual(record["bowling_style_code"], "rm")
        self.assertEqual(record["bowling_style"], "right-arm medium")
        self.assertEqual(record["bowling_type"], "pace")
        self.assertEqual(issues, [])

    def test_conflicting_objects_stay_null(self):
        first = _player("Two Styles", objectId=77, bowlingStyles=["sla"],
                        longBowlingStyles=["slow left-arm orthodox"])
        second = _player("Two Styles", objectId=77, bowlingStyles=["ob"],
                         longBowlingStyles=["right-arm offbreak"])
        _, registry, issues = build_participant_registry(_details([first, second]), {})
        record = registry["espn_77"]
        for key in ("bowling_style", "bowling_style_code", "bowling_arm"):
            self.assertIsNone(record[key], key)
        # Both objects agree on the group, so the consensus type survives.
        self.assertEqual(record["bowling_type"], "spin")
        self.assertTrue(any(issue["reason"] == "conflicting_player_traits" for issue in issues))

    def test_unknown_code_is_an_issue_not_a_guess(self):
        player = _player("Mystery", objectId=88, bowlingStyles=["zz"],
                         longBowlingStyles=["right-arm mystery"])
        _, registry, issues = build_participant_registry(_details([player]), {})
        record = registry["espn_88"]
        self.assertIsNone(record["bowling_type"])
        self.assertEqual(record["bowling_arm"], "right")
        self.assertTrue(any(issue["reason"] == "unknown_bowling_style_code" for issue in issues))

    def test_every_observed_code_is_mapped(self):
        codes = json.loads((FIXTURES / "codes.json").read_text())
        missing = sorted(code for code in codes if code not in BOWLING_STYLE_TRAITS)
        self.assertEqual(missing, [], f"unmapped ESPN style codes: {missing}")


if __name__ == '__main__':
    unittest.main()
