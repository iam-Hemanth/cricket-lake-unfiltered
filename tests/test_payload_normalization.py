import gzip
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.commentary import (
    canonical_match_payload,
    fetch_match_details,
    load_raw_match_payloads,
)


class PayloadNormalizationTests(unittest.TestCase):
    def test_flat_payload_is_unchanged(self):
        payload = {"match": {"id": 1}, "content": {"innings": []}}
        self.assertIs(canonical_match_payload(payload), payload)

    def test_nested_payload_is_unwrapped(self):
        inner = {"match": {"id": 1}, "content": {"innings": []}}
        wrapped = {"data": inner, "sponsoredFeatures": {"MATCH_POLLS": {}}}
        self.assertIs(canonical_match_payload(wrapped), inner)

    def test_consumer_api_payload_is_folded_into_match_and_content(self):
        payload = {
            "match": {"id": 1, "series": {"objectId": 55}},
            "scorecard": {"innings": [{"inningNumber": 1}], "superOverInnings": []},
            "matchPlayers": {"teamPlayers": []},
            "notes": {"groups": []},
            "matchPlayerAwards": [],
            "supportInfo": {},
        }
        result = canonical_match_payload(payload)
        self.assertIsNot(result, payload)
        self.assertEqual(result["match"], payload["match"])
        self.assertEqual(result["content"]["innings"], [{"inningNumber": 1}])
        self.assertEqual(result["content"]["superOverInnings"], [])
        self.assertEqual(result["content"]["matchPlayers"], {"teamPlayers": []})
        self.assertEqual(result["content"]["notes"], {"groups": []})
        self.assertEqual(result["content"]["supportInfo"], {})

    def test_details_uses_authenticated_api_when_series_id_is_known(self):
        payload = {
            "match": {"id": 1, "series": {"objectId": 55}},
            "scorecard": {"innings": [{"inningNumber": 1}], "superOverInnings": []},
            "matchPlayers": {"teamPlayers": []},
            "notes": {"groups": []},
            "supportInfo": {},
        }
        response = mock.Mock(status_code=200, content=json.dumps(payload).encode())
        client = mock.Mock()
        client.get.return_value = (response, None)
        with mock.patch.dict(os.environ, {"AKAMAI_KEY": "ab" * 32}):
            details, error = fetch_match_details(
                client, "123", series_id="55", delay_sec=0,
            )
        self.assertIsNone(error)
        self.assertEqual(details["match"]["id"], 1)
        self.assertEqual(details["content"]["innings"], [{"inningNumber": 1}])
        requested_url = client.get.call_args.args[0]
        self.assertIn("seriesId=55", requested_url)
        self.assertIn("matchId=123", requested_url)

    def test_unrecognised_payload_is_left_alone(self):
        payload = {"data": {"something": "else"}}
        self.assertIs(canonical_match_payload(payload), payload)

    def test_raw_scorecard_loader_normalises_nested_page(self):
        inner = {"match": {"id": 1}, "content": {"innings": []}}
        wrapped = {"data": inner, "sponsoredFeatures": {}}
        with tempfile.TemporaryDirectory() as tmp:
            match_dir = Path(tmp) / "1"
            match_dir.mkdir()
            with gzip.open(match_dir / "scorecard.json.gz", "wt", encoding="utf-8") as f:
                json.dump(wrapped, f)
            details, _, err = load_raw_match_payloads(match_dir)
        self.assertIsNone(err)
        self.assertEqual(details, inner)


if __name__ == "__main__":
    unittest.main()
