import unittest
from unittest import mock

from scripts.discover_delta import live_series_map, result_index, scrape_live


class DiscoveryCompletionTests(unittest.TestCase):
    def row(self, result):
        return ["Jersey", "Kenya", "Jersey", result, "Kigali", "Oct 25, 2026"]

    def test_completed_match_is_detected(self):
        cells = self.row("Jersey won by 123 runs")
        self.assertEqual(result_index(cells), 3)

    def test_live_match_has_no_result_cell(self):
        cells = ["Sylhet DIV", "Khulna DIV", "-", "Cox's Bazar", "Oct 24, 2026"]
        self.assertIsNone(result_index(cells))

    def test_draw_and_no_result_are_completed(self):
        self.assertIsNotNone(result_index(["A", "B", "-", "Match drawn", "G", "Oct 1, 2026"]))
        self.assertIsNotNone(result_index(["A", "B", "-", "No result", "G", "Oct 1, 2026"]))

    def test_abandoned_without_a_ball_is_not_scheduled(self):
        cells = ["A", "B", "-", "Abandoned without a ball bowled", "G", "Oct 1, 2026"]
        self.assertIsNone(result_index(cells))

    def test_live_results_carry_series_object_id(self):
        matches = [{
            "objectId": 1546899,
            "startDate": "2026-12-27T00:00:00.000Z",
            "statusText": "Saurashtra won by 4 wickets",
            "format": "List A",
            "series": {"objectId": 1546523, "longName": "Vijay Hazare Trophy"},
            "teams": [{"team": {"name": "Saurashtra"}}, {"team": {"name": "Haryana"}}],
        }]
        with mock.patch("scripts.discover_delta._live_results_matches", return_value=matches):
            records = scrape_live("2026-12-20")
            self.assertEqual(records["1546899"]["series_id"], "1546523")
            self.assertEqual(live_series_map(), {"1546899": "1546523"})


if __name__ == "__main__":
    unittest.main()
