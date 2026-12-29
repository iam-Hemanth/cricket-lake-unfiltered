"""The ingest health rule: fail a run that clearly failed, after committing.

A run that planned matches and built nothing, that tripped a worker's circuit
breaker, or that failed at least half of the planned matches is a failed run.
A normal run (nothing planned, or every planned match built) must stay green.
"""
import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from scripts import pipeline_ingest


def _outcomes(**overrides):
    base = {
        "planned": 10,
        "built": 10,
        "failed": 0,
        "processed": 10,
        "breaker_trips": 0,
        "top_failures": [],
    }
    base.update(overrides)
    return base


class IngestHealthRuleTests(unittest.TestCase):
    def test_nothing_planned_is_healthy(self):
        verdict = pipeline_ingest.evaluate_ingest_health(_outcomes(
            planned=0, built=0, failed=0, processed=0,
        ))
        self.assertTrue(verdict["ok"], verdict)
        self.assertEqual(verdict["reasons"], [])

    def test_all_built_is_healthy(self):
        verdict = pipeline_ingest.evaluate_ingest_health(_outcomes())
        self.assertTrue(verdict["ok"], verdict)

    def test_partial_below_half_failed_is_healthy(self):
        verdict = pipeline_ingest.evaluate_ingest_health(_outcomes(
            planned=10, built=8, failed=2, processed=10,
        ))
        self.assertTrue(verdict["ok"], verdict)

    def test_half_failed_is_unhealthy(self):
        verdict = pipeline_ingest.evaluate_ingest_health(_outcomes(
            planned=10, built=5, failed=5, processed=10,
        ))
        self.assertFalse(verdict["ok"])
        self.assertTrue(any("50%" in reason for reason in verdict["reasons"]))

    def test_zero_built_with_fetch_failures_is_unhealthy(self):
        verdict = pipeline_ingest.evaluate_ingest_health(_outcomes(
            planned=10, built=0, failed=10, processed=10,
            top_failures=[("Details fetch failed: HTTP 403", 10)],
        ))
        self.assertFalse(verdict["ok"])
        self.assertTrue(any("built 0" in reason for reason in verdict["reasons"]))

    def test_a_breaker_trip_is_unhealthy_even_when_most_matches_built(self):
        verdict = pipeline_ingest.evaluate_ingest_health(_outcomes(
            planned=10, built=9, failed=1, processed=10, breaker_trips=1,
        ))
        self.assertFalse(verdict["ok"])
        self.assertTrue(any("breaker" in reason for reason in verdict["reasons"]))

    def test_a_small_run_with_a_breaker_trip_is_unhealthy(self):
        verdict = pipeline_ingest.evaluate_ingest_health(_outcomes(
            planned=4, built=3, failed=1, processed=4, breaker_trips=1,
        ))
        self.assertFalse(verdict["ok"])


class IngestHealthCollectionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, name, data):
        (self.root / name).write_text(json.dumps(data), encoding="utf-8")

    def test_outcomes_are_collected_from_plan_and_chunk_results(self):
        self._write("ingest_plan.json", {"total_selected": 4})
        self._write("chunk_results_0.json", [
            {"match_id": "1", "status": "ok"},
            {"match_id": "2", "status": "fetch_failed",
             "error": "Details fetch failed: HTTP 403"},
        ])
        self._write("chunk_results_1.json", [
            {"match_id": "3", "status": "fetch_failed",
             "error": "Details fetch failed: HTTP 403"},
            {"match_id": "4", "status": "fetch_failed",
             "error": "Circuit breaker tripped after 5 consecutive blocked requests.",
             "breaker_tripped": True},
        ])
        outcomes = pipeline_ingest.collect_ingest_outcomes(self.root)
        self.assertEqual(outcomes["planned"], 4)
        self.assertEqual(outcomes["built"], 1)
        self.assertEqual(outcomes["failed"], 3)
        self.assertEqual(outcomes["processed"], 4)
        self.assertEqual(outcomes["breaker_trips"], 1)
        self.assertEqual(
            outcomes["top_failures"],
            [("Details fetch failed: HTTP 403", 2),
             ("Circuit breaker tripped after 5 consecutive blocked requests.", 1)],
        )
        self.assertFalse(pipeline_ingest.evaluate_ingest_health(outcomes)["ok"])

    def test_top_three_failure_messages_are_kept(self):
        self._write("ingest_plan.json", {"total_selected": 5})
        self._write("chunk_results_0.json", [
            {"match_id": str(i), "status": "fetch_failed", "error": f"HTTP {code}"}
            for i, code in enumerate([403, 429, 503, 500], start=1)
        ])
        outcomes = pipeline_ingest.collect_ingest_outcomes(self.root)
        self.assertEqual(len(outcomes["top_failures"]), 3)
        self.assertEqual([m for m, _ in outcomes["top_failures"]],
                         ["HTTP 403", "HTTP 429", "HTTP 503"])

    def test_health_mode_writes_summary_and_fails_on_bad_run(self):
        self._write("ingest_plan.json", {"total_selected": 2})
        self._write("chunk_results_0.json", [
            {"match_id": "1", "status": "fetch_failed",
             "error": "Details fetch failed: HTTP 403"},
            {"match_id": "2", "status": "fetch_failed",
             "error": "Details fetch failed: HTTP 403"},
        ])
        summary_path = self.root / "step_summary.md"
        args = argparse.Namespace(workdir=str(self.root))
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_path)}), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = pipeline_ingest.run_health(args)
        self.assertEqual(code, 1)
        summary = summary_path.read_text(encoding="utf-8")
        self.assertIn("| Planned | 2 |", summary)
        self.assertIn("| Built | 0 |", summary)
        self.assertIn("| Failed | 2 |", summary)
        self.assertIn("| Breaker trips | 0 |", summary)
        self.assertIn("Details fetch failed: HTTP 403", summary)
        self.assertIn("Verdict: FAILED", summary)

    def test_health_mode_passes_a_good_run(self):
        self._write("ingest_plan.json", {"total_selected": 2})
        self._write("chunk_results_0.json", [
            {"match_id": "1", "status": "ok"},
            {"match_id": "2", "status": "ok"},
        ])
        summary_path = self.root / "step_summary.md"
        args = argparse.Namespace(workdir=str(self.root))
        with mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary_path)}), \
                redirect_stdout(io.StringIO()):
            code = pipeline_ingest.run_health(args)
        self.assertEqual(code, 0)
        self.assertIn("Verdict: OK", summary_path.read_text(encoding="utf-8"))

    def test_health_mode_fails_when_the_plan_is_missing(self):
        args = argparse.Namespace(workdir=str(self.root))
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = pipeline_ingest.run_health(args)
        self.assertEqual(code, 1)

    def test_worker_marks_a_circuit_breaker_trip_explicitly(self):
        self._write("ingest_plan.json", {
            "stamp": "20261228T120000Z",
            "total_selected": 2,
            "chunks": [{"chunk": 0, "match_ids": ["1", "2"]}],
            "refresh_attempts": {"1": 0, "2": 0},
            "series_ids": {},
        })
        args = argparse.Namespace(
            workdir=str(self.root), chunk=0, delay=0.0, circuit_breaker_limit=5,
        )
        with mock.patch.object(
                pipeline_ingest, "fetch_match_bundle",
                side_effect=pipeline_ingest.CircuitBreakerTripped("blocked")), \
                mock.patch.object(pipeline_ingest, "CricinfoClient", lambda **_: None), \
                redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
            self.assertEqual(pipeline_ingest.run_worker(args), 0)
        results = json.loads(
            (self.root / "chunk_results_0.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["breaker_tripped"])
        self.assertEqual(results[0]["status"], "fetch_failed")


if __name__ == "__main__":
    unittest.main()
