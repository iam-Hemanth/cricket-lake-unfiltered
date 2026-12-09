"""The data-wave fetch targets and the rankings feed shape.

These are not parser tests; they pin the two new fetch surfaces added for
the 9 Dec 2026 data wave: which competitions Q4 covers, and what the draft
``lake_rankings_v1`` feed must carry.
"""
import json
import unittest

from scripts.datawave_fetch import q4_target
from scripts.scrape_rankings import build_payload


class Q4TargetTests(unittest.TestCase):
    def test_leagues_are_matched(self):
        for name in ("IPL", "Indian Premier League",
                     "Pepsi Indian Premier League"):
            self.assertEqual(q4_target(name), "IPL", name)
        self.assertEqual(q4_target("SA20"), "SA20")
        self.assertEqual(q4_target("The Hundred Men's Competition"), "The Hundred")
        self.assertEqual(q4_target("Major League Cricket"), "MLC")

    def test_non_targets_are_skipped(self):
        for name in ("Major League Tournament", "Major League 4-day Tournament",
                     "The Hundred Women's Competition", "Asia Cup",
                     "Ireland Inter-Provincial Twenty20 Trophy", ""):
            self.assertIsNone(q4_target(name), name)

    def test_icc_flagship_events_are_matched(self):
        for name in ("ICC Cricket World Cup", "ICC Men's T20 World Cup",
                     "ICC World Twenty20", "ICC Champions Trophy",
                     "ICC World Test Championship"):
            self.assertEqual(q4_target(name), "ICC events", name)

    def test_icc_qualifiers_and_regions_are_skipped(self):
        for name in ("ICC Cricket World Cup Qualifier",
                     "ICC Cricket World Cup Qualifier Play-off",
                     "ICC Men's T20 World Cup Africa Region Final",
                     "ICC Men's T20 World Cup Asia Qualifier A",
                     "ICC Men's Cricket World Cup League 2",
                     "ICC Intercontinental Cup", "ICC WCL Championship",
                     "ICC Tri-Series (in South Africa)"):
            self.assertIsNone(q4_target(name), name)


def _page(tables):
    return (
        '<html><script id="__NEXT_DATA__" type="application/json">'
        + json.dumps({"props": {"appPageProps": {"data": {
            "content": {"rankings": tables}}}}})
        + "</script></html>"
    )


class RankingsPayloadTests(unittest.TestCase):
    def test_team_and_player_tables_are_normalized(self):
        team_html = _page([{
            "matchClassMeta": {"id": 1, "name": "Tests", "slug": "tests"},
            "modified": "2026-12-01T00:00:00Z",
            "teams": [{
                "rank": 1, "rating": 125, "points": 3262, "matches": 26,
                "team": {"objectId": 3, "name": "South Africa",
                         "longName": "South Africa", "abbreviation": "SA",
                         "slug": "south-africa"},
            }],
        }])
        player_html = _page([{
            "roleType": "BATTING",
            "matchClassMeta": {"id": 1, "name": "Tests", "slug": "tests"},
            "players": [{
                "rank": 1, "rating": 880,
                "player": {"objectId": 303669, "name": "JE Root",
                           "longName": "Joe Root", "slug": "joe-root",
                           "dateOfBirth": {"year": 1990, "month": 12, "date": 30}},
            }],
        }])
        payload = build_payload(team_html, player_html, fetched_at="2026-12-10T00:00:00Z")
        self.assertEqual(payload["version"], "lake_rankings_v1")
        self.assertEqual(payload["as_of"], "2026-12-01T00:00:00Z")
        self.assertEqual(payload["counts"], {
            "team_tables": 1, "team_rows": 1,
            "player_tables": 1, "player_rows": 1,
        })
        team = payload["team_tables"][0]["teams"][0]
        self.assertEqual(team["team"]["object_id"], 3)
        self.assertEqual(team["team"]["name"], "South Africa")
        player = payload["player_tables"][0]["players"][0]
        self.assertEqual(player["player"]["long_name"], "Joe Root")
        self.assertEqual(player["player"]["date_of_birth"], "1990-12-30")

    def test_empty_pages_yield_no_tables(self):
        payload = build_payload("<html></html>", "<html></html>")
        self.assertEqual(payload["counts"]["team_tables"], 0)
        self.assertEqual(payload["counts"]["player_tables"], 0)
        self.assertIsNone(payload["as_of"])


if __name__ == "__main__":
    unittest.main()
