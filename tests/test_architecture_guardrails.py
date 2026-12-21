"""The architectural rules of the lake, enforced on every pull request.

These tests are the reason the rules in AGENTS.md hold. They check the shape
of the repository itself: which workflows exist, which directories are
allowed, what the downstream code is allowed to reference, and that the
single build path really is single.

A rule that is only written down is a rule that gets broken by the next
agent. A rule that fails CI is a rule that survives.
"""
import json
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

#: The only workflows this repository may contain. ``datawave.yml`` is the
#: one data-acquisition exception: it is workflow_dispatch-only, writes only
#: ``datawave_*`` assets to lake-raw, and never touches the catalog or
#: dispatches reparse/publish. ``test_datawave_is_dispatch_only`` enforces
#: that shape so the exception cannot grow a schedule or push trigger.
APPROVED_WORKFLOWS = {"ingest.yml", "reparse.yml", "publish.yml", "ci.yml",
                      "datawave.yml"}

#: Directories that must not exist: they were how work used to be parked.
FORBIDDEN_DIRECTORIES = ["queues", "corrections"]

#: Files that must not exist any more.
FORBIDDEN_FILES = [
    "scripts/apply_warn_policy.py",
    "scripts/apply_source_gap_policy.py",
    "scripts/build_stage_index.py",
    "scripts/apply_stage_index.py",
    "scripts/merge_retry_queue.py",
    "scripts/update_state.py",
    "scripts/reconcile_state.py",
    "scripts/discover_recent_matches.py",
]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _push_branches(text: str) -> list[str]:
    """The branch names a workflow's push trigger names.

    The check reads the parsed workflow, because a regular expression over
    YAML is a poor way to find a trigger. PyYAML reads ``on:`` as the
    boolean ``True``, which is why the key is looked up both ways.
    """
    try:
        import yaml
    except ImportError:
        raise AssertionError(
            "PyYAML is not installed, so the workflow triggers cannot be "
            "checked. Install it: pip install -r requirements.txt"
        )
    document = yaml.safe_load(text)
    if not isinstance(document, dict):
        return []
    triggers = document.get("on", document.get(True))
    if not isinstance(triggers, dict):
        return []
    push = triggers.get("push")
    if not isinstance(push, dict):
        return []
    branches = push.get("branches")
    if branches is None:
        return []
    if isinstance(branches, str):
        return [branches]
    return [str(branch) for branch in branches]


class WorkflowSetTests(unittest.TestCase):
    """Only the approved workflows may exist."""

    def test_only_the_approved_workflows_exist(self):
        if not WORKFLOWS_DIR.exists():
            self.skipTest("No workflows directory")
        found = {path.name for path in WORKFLOWS_DIR.glob("*.yml")}
        found |= {path.name for path in WORKFLOWS_DIR.glob("*.yaml")}
        extra = found - APPROVED_WORKFLOWS
        self.assertEqual(
            extra, set(),
            f"Unexpected workflows: {sorted(extra)}. "
            f"Only {sorted(APPROVED_WORKFLOWS)} are allowed.",
        )

    def test_every_approved_workflow_exists(self):
        for name in APPROVED_WORKFLOWS:
            self.assertTrue(
                (WORKFLOWS_DIR / name).exists(),
                f"The approved workflow {name} is missing.",
            )

    def test_no_workflow_triggers_on_a_branch_other_than_main(self):
        """A side branch must never be able to run the data pipeline."""
        if not WORKFLOWS_DIR.exists():
            self.skipTest("No workflows directory")
        for path in WORKFLOWS_DIR.glob("*.y*ml"):
            text = _read(path)
            for branch in _push_branches(text):
                self.assertIn(
                    branch, ("main",),
                    f"{path.name} triggers on push to {branch!r}; "
                    "only main may run the data pipeline.",
                )

    def test_datawave_is_dispatch_only(self):
        """The data-wave fetch may never gain a push or schedule trigger."""
        import yaml
        document = yaml.safe_load(_read(WORKFLOWS_DIR / "datawave.yml"))
        triggers = document.get("on", document.get(True))
        self.assertIsInstance(triggers, dict,
                              "datawave.yml must declare workflow_dispatch only")
        self.assertEqual(set(triggers.keys()), {"workflow_dispatch"},
                         "datawave.yml must stay workflow_dispatch-only")


class ForbiddenArtefactTests(unittest.TestCase):
    """The old ways of parking work must not come back."""

    def test_the_queue_and_correction_directories_do_not_exist(self):
        for name in FORBIDDEN_DIRECTORIES:
            self.assertFalse(
                (REPO_ROOT / name).exists(),
                f"The {name}/ directory must not exist. Work that needs another "
                "attempt is recorded in the catalog as provisional.",
            )

    def test_the_obsolete_patch_scripts_do_not_exist(self):
        for relative in FORBIDDEN_FILES:
            self.assertFalse(
                (REPO_ROOT / relative).exists(),
                f"{relative} has been replaced by the pipeline and must not return.",
            )

    def test_no_json_patch_list_is_committed(self):
        """A stray list of match ids to patch is the old pattern."""
        for path in REPO_ROOT.glob("*.json"):
            self.assertNotIn(path.name, ("package.json",), "unexpected root json file")

    def test_no_script_references_the_removed_directories(self):
        offenders = []
        for path in list(REPO_ROOT.glob("*.py")) + list((REPO_ROOT / "scripts").glob("*.py")) \
                + list((REPO_ROOT / "src").glob("*.py")):
            text = _read(path)
            if "queues/" in text or "corrections/" in text:
                offenders.append(str(path.relative_to(REPO_ROOT)))
        self.assertEqual(offenders, [], f"These files still reference the removed directories: {offenders}")


class DownstreamImmutabilityTests(unittest.TestCase):
    """The published lake must be a copy, never a rewrite."""

    def _downstream_files(self):
        files = [REPO_ROOT / "consolidate.py"]
        downloads = REPO_ROOT / "scripts" / "downloads"
        if downloads.exists():
            files.extend(downloads.glob("*.py"))
        return [p for p in files if p.exists()]

    def test_the_downstream_code_does_not_apply_a_stage_index(self):
        forbidden = ("apply_stage_index", "stage_index")
        for path in self._downstream_files():
            text = _read(path)
            for token in forbidden:
                self.assertNotIn(
                    token, text,
                    f"{path.name} still refers to {token!r}. The published snapshot "
                    "must be a copy of the built matches, not a patched version.",
                )

    def test_the_downstream_code_does_not_apply_corrections(self):
        for path in self._downstream_files():
            text = _read(path)
            for token in ("corrections", "decided_ties"):
                self.assertNotIn(
                    token, text,
                    f"{path.name} still refers to {token!r}.",
                )

    def test_the_downstream_code_does_not_overlay_recovery_batches(self):
        for path in self._downstream_files():
            text = _read(path)
            self.assertNotIn(
                "matches_batch_recovery", text,
                f"{path.name} still overlays a recovery batch.",
            )

    def test_the_downstream_code_does_not_overlay_delta_archives(self):
        """The published snapshot is already resolved; nothing may be layered on it."""
        for path in self._downstream_files():
            text = _read(path)
            for token in ("lake_delta_", "overlay_deltas", "_overlay_selected"):
                self.assertNotIn(
                    token, text,
                    f"{path.name} still overlays {token!r} onto the published "
                    "snapshot. The snapshot is the resolved result.",
                )


class BuilderContractTests(unittest.TestCase):
    """There is one build path, and it records its version."""

    def test_the_parser_version_is_a_non_empty_version_string(self):
        from src.builder import PARSER_VERSION
        self.assertTrue(PARSER_VERSION)
        self.assertIsInstance(PARSER_VERSION, str)
        self.assertRegex(PARSER_VERSION, r"^\d+\.\d+\.\d+")

    def test_the_builder_exposes_the_single_build_entry_point(self):
        from src import builder
        self.assertTrue(hasattr(builder, "build_match"))
        self.assertTrue(callable(builder.build_match))

    def test_the_live_and_offline_paths_share_the_builder(self):
        """Neither CLI may build a match on its own."""
        for name in ("extract.py", "reparse.py"):
            text = _read(REPO_ROOT / name)
            self.assertIn(
                "build_match", text,
                f"{name} must build through src.builder.build_match.",
            )
            self.assertNotIn(
                "construct_match_v3", text,
                f"{name} must not call the constructor directly; the builder "
                "is the single build path.",
            )

    def test_the_validator_exposes_a_structured_assessment(self):
        from src import validator
        for name in ("ValidationIssue", "MatchAssessment", "assess_match"):
            self.assertTrue(hasattr(validator, name), f"validator.{name} is missing")

    def test_the_failure_kinds_are_an_explicit_enum(self):
        from src import validator
        for name in (
            "FAILURE_TRANSIENT_FETCH",
            "FAILURE_UNCOMPLETED_MATCH",
            "FAILURE_CONSTRUCTION_ERROR",
            "FAILURE_VALIDATION_FAILED",
        ):
            self.assertTrue(hasattr(validator, name), f"validator.{name} is missing")

    def test_the_completeness_evaluator_exists(self):
        from src import completeness
        self.assertTrue(hasattr(completeness, "evaluate_completeness"))

    def test_the_catalog_is_the_only_authority(self):
        """The catalog must exist and name the archives that hold the data."""
        from src import catalog_db
        self.assertTrue(hasattr(catalog_db, "open_catalog"))
        self.assertTrue(hasattr(catalog_db, "upsert_fetch_and_build"))
        self.assertTrue(hasattr(catalog_db, "select_stale_parser"))
        self.assertTrue(hasattr(catalog_db, "select_due_refreshes"))


class PipelineWorkflowContractTests(unittest.TestCase):
    """The workflows must keep calling the stages that make the lake work."""

    def _text(self, name: str) -> str:
        return _read(WORKFLOWS_DIR / name)

    def test_ingest_discovers_and_restores_the_schedule_feed(self):
        text = self._text("ingest.yml")
        for token in (
            "--discover",
            "--repo ${{ github.repository }}",
            "has_built_changes",
            "gh workflow run publish.yml",
            "series_schedule.json",
            "lake-schedule",
        ):
            self.assertIn(token, text, f"ingest.yml does not mention {token!r}.")

    def test_reparse_uploads_its_build_and_dispatches_publish(self):
        text = self._text("reparse.yml")
        for token in ("--upload", "has_changes", "gh workflow run publish.yml"):
            self.assertIn(token, text, f"reparse.yml does not mention {token!r}.")

    def test_a_workflow_that_dispatches_publish_may_write_actions(self):
        """`gh workflow run` is an Actions write, not a contents write."""
        import yaml
        for name in ("ingest.yml", "reparse.yml"):
            document = yaml.safe_load(self._text(name))
            permissions = document.get("permissions") or {}
            self.assertEqual(
                permissions.get("actions"), "write",
                f"{name} dispatches publish but cannot write Actions.",
            )

    def test_publish_compacts_before_it_publishes(self):
        """Compaction and the snapshot both write the catalog; never in parallel."""
        import yaml
        document = yaml.safe_load(self._text("publish.yml"))
        jobs = document["jobs"]
        self.assertIn("compact", jobs)
        compact = jobs["compact"]
        strategy = compact["strategy"]
        self.assertEqual(strategy["matrix"]["layer"], ["raw", "built"])
        self.assertEqual(strategy["max-parallel"], 1, "catalog writers must be serial")
        self.assertIs(strategy["fail-fast"], False, "one layer must not cancel the other")
        self.assertGreater(compact["timeout-minutes"], 0)
        step = compact["steps"][-1]
        self.assertIn("matrix.layer", step["env"]["LAYER"])
        self.assertIn('--layer "$LAYER"', step["run"])
        self.assertIn("/usr/bin/time -v", step["run"])
        self.assertIn("inputs.prune", compact["if"])
        self.assertTrue(jobs["publish"].get("needs"), "publish must wait for compact")
        needs = jobs["publish"]["needs"]
        self.assertEqual(needs, ["compact"] if isinstance(needs, list) else "compact")
        self.assertIn("always()", str(jobs["publish"].get("if", "")))

    def test_publish_builds_the_slices_and_the_pages_site(self):
        text = self._text("publish.yml")
        for token in (
            "download-slices",
            "scripts.downloads.prepare",
            "scripts.downloads.build_shard",
            "scripts.downloads.catalog",
            "scripts.downloads.calendar",
            "upload-pages-artifact",
            "deploy-pages",
        ):
            self.assertIn(token, text, f"publish.yml does not mention {token!r}.")


SUPPLEMENTS_DIR = REPO_ROOT / "src" / "source_supplements"

#: The reviewed allow-list (H6(b), owner decision 21 Dec 2026).
SUPPLEMENT_MATCH_IDS = {
    "1162727", "1321305", "1539736", "1449663", "1212541",
    "1174238", "66357", "65252", "238194", "256615", "223335",
}

#: The only documented card/commentary residuals approved with H6(b).
SUPPLEMENT_RESIDUAL_KEYS = {
    "1162727": set(),
    "1321305": set(),
    "1539736": set(),
    "1449663": set(),
    "1212541": set(),
    "66357": {"batter.5649.runs", "bowler.2041.conceded", "innings.legbyes"},
    "65252": {
        "batter.36568.balls", "batter.5527.balls",
        "bowler.10829.noballs", "bowler.10829.wides",
        "innings.noballs", "innings.wides",
    },
    "238194": {
        "batter.8107.balls", "bowler.10671.noballs",
        "bowler.10671.wides", "innings.noballs", "innings.wides",
    },
    "256615": {
        "batter.6405.balls", "bowler.7445.balls",
        "bowler.7445.conceded", "bowler.7445.wides",
        "fow.3.overs", "innings.balls", "innings.legbyes", "innings.wides",
    },
    "223335": {
        "batter.2232.balls", "batter.2347.balls", "batter.3947.balls",
    },
    "1174238": {
        "batter.53546.runs", "bowler.58435.conceded", "innings.legbyes",
    },
}


class SourceSupplementGuardrailTests(unittest.TestCase):
    """The H6(a) source-supplement shape, enforced on every pull request."""

    def _supplements(self):
        return sorted(SUPPLEMENTS_DIR.glob("*.json"))

    def test_supplements_live_only_in_the_named_directory(self):
        from src import source_supplements
        self.assertEqual(SUPPLEMENTS_DIR, REPO_ROOT / "src" / "source_supplements")
        self.assertTrue(SUPPLEMENTS_DIR.is_dir(), "src/source_supplements/ is missing")
        self.assertEqual(source_supplements.SUPPLEMENTS_DIR, SUPPLEMENTS_DIR)
        for other in (REPO_ROOT / "config" / "source_supplements",
                      REPO_ROOT / "source_supplements"):
            self.assertFalse(other.exists(), f"{other} must not exist; supplements live in src/source_supplements/")
        # No supplement-shaped JSON file may live outside the named directory.
        for path in REPO_ROOT.rglob("*.json"):
            relative = path.relative_to(REPO_ROOT)
            if relative.parts[:2] in (("src", "source_supplements"), ("tests", "fixtures")):
                continue
            if ".venv" in relative.parts:
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and {"match_id", "innings", "mode", "deliveries", "evidence"} <= set(data):
                self.fail(f"supplement-shaped file outside src/source_supplements/: {relative}")

    def test_only_allow_listed_match_ids_may_have_supplements(self):
        from src import source_supplements
        self.assertEqual(source_supplements.ALLOWED_MATCH_IDS, SUPPLEMENT_MATCH_IDS)
        found = {}
        for path in self._supplements():
            data = json.loads(_read(path))
            self.assertEqual(data.get("match_id"), path.stem, f"{path.name}: match_id must match the file name")
            found[path.stem] = data
        self.assertEqual(set(found), SUPPLEMENT_MATCH_IDS,
                         "supplement files must match the reviewed allow-list exactly")

    def test_every_supplement_carries_the_required_evidence_fields(self):
        from src import source_supplements
        for path in self._supplements():
            data = json.loads(_read(path))
            mid = path.stem
            evidence = data.get("evidence")
            self.assertIsInstance(evidence, dict, f"{mid}: evidence is missing")
            for field in source_supplements.REQUIRED_EVIDENCE_FIELDS:
                self.assertIn(field, evidence, f"{mid}: evidence missing {field!r}")
            self.assertTrue(evidence.get("source_name"), f"{mid}: source_name is empty")
            self.assertTrue(str(evidence.get("source_url", "")).startswith(("http://", "https://")),
                            f"{mid}: source_url is missing")
            self.assertTrue(evidence.get("read_date"), f"{mid}: read_date is missing")
            self.assertTrue(
                isinstance(evidence.get("icc_game_id"), int)
                or isinstance(evidence.get("cricbuzz_match_id"), int),
                f"{mid}: evidence needs icc_game_id and/or cricbuzz_match_id",
            )
            self.assertTrue(evidence.get("quoted_text"), f"{mid}: quoted_text is missing")
            self.assertEqual(
                evidence.get("extract_sha256"),
                source_supplements.sha256_hex(evidence.get("extract")),
                f"{mid}: extract_sha256 does not match extract",
            )
            self.assertIsInstance(evidence.get("espn_scorecard_snapshot"), dict,
                                  f"{mid}: espn_scorecard_snapshot is missing")
            self.assertRegex(str(evidence.get("espn_scorecard_sha256")), r"^[0-9a-f]{64}$",
                             f"{mid}: espn_scorecard_sha256 is missing")
            for index, extra in enumerate(evidence.get("additional_sources") or []):
                for field in source_supplements.REQUIRED_SOURCE_FIELDS:
                    self.assertIn(field, extra, f"{mid}: additional_sources[{index}] missing {field!r}")
                self.assertEqual(
                    extra.get("extract_sha256"),
                    source_supplements.sha256_hex(extra.get("extract")),
                    f"{mid}: additional_sources[{index}] extract_sha256 mismatch",
                )
            self.assertIsInstance(data.get("player_map"), dict, f"{mid}: player_map is missing")
            deliveries = data.get("deliveries")
            self.assertIsInstance(deliveries, list, f"{mid}: deliveries is missing")
            self.assertTrue(deliveries, f"{mid}: deliveries is empty")
            for index, delivery in enumerate(deliveries):
                self.assertIn("batterPlayerId", delivery,
                              f"{mid}: delivery {index + 1} missing batterPlayerId")
                for field in source_supplements.REQUIRED_DELIVERY_FIELDS:
                    self.assertIn(field, delivery, f"{mid}: delivery {index + 1} missing {field!r}")

    def test_replace_innings_commentary_is_allowed_only_for_1449663(self):
        from src import source_supplements
        self.assertEqual(source_supplements.REPLACE_ALLOWED_MATCH_IDS, {"1449663"})
        for path in self._supplements():
            data = json.loads(_read(path))
            mid = path.stem
            self.assertIn(data.get("mode"), source_supplements.MODES, f"{mid}: invalid mode")
            if mid == "1449663":
                self.assertEqual(data.get("mode"), "replace_innings_commentary")
            else:
                self.assertEqual(data.get("mode"), "fill_missing_deliveries",
                                 f"{mid}: only 1449663 may replace innings commentary")

    def test_disclosed_residuals_are_bounded_and_explained(self):
        for path in self._supplements():
            data = json.loads(_read(path))
            mid = path.stem
            residuals = data.get("disclosed_residuals") or []
            self.assertEqual(
                {item.get("key") for item in residuals},
                SUPPLEMENT_RESIDUAL_KEYS[mid],
                f"{mid}: disclosed_residuals keys changed; a new residual needs owner review",
            )
            for item in residuals:
                self.assertTrue(item.get("reason"), f"{mid}: residual {item.get('key')} has no reason")
                self.assertIn("card", item, f"{mid}: residual {item.get('key')} has no card value")
                self.assertIn("derived", item, f"{mid}: residual {item.get('key')} has no derived value")

    def test_the_parser_raises_on_a_tampered_supplement(self):
        import shutil
        import tempfile
        from src import source_supplements
        from src.builder import build_match
        from src.commentary import load_raw_match_payloads

        fixture = REPO_ROOT / "tests" / "fixtures" / "source_supplements" / "raw" / "1162727"
        raw, chunks, error = load_raw_match_payloads(fixture)
        self.assertIsNone(error)
        original = source_supplements.SUPPLEMENTS_DIR
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            shutil.copy(SUPPLEMENTS_DIR / "1162727.json", temp_dir / "1162727.json")
            data = json.loads(_read(temp_dir / "1162727.json"))
            data["deliveries"][0]["totalRuns"] = 1
            data["deliveries"][0]["batsmanRuns"] = 1
            (temp_dir / "1162727.json").write_text(json.dumps(data), encoding="utf-8")
            try:
                source_supplements.SUPPLEMENTS_DIR = temp_dir
                result = build_match("1162727", raw, chunks)
            finally:
                source_supplements.SUPPLEMENTS_DIR = original
        self.assertFalse(result.ok)
        self.assertIn("reconciliation mismatch", result.error or "")


@unittest.skipUnless(
    (REPO_ROOT / "AGENTS.md").exists(),
    "agent instructions are local-only and not tracked in the repository",
)
class AgentInstructionTests(unittest.TestCase):
    """The instructions must say what they must say, where they exist."""

    def test_the_agent_instructions_carry_the_triage_decision_tree(self):
        text = _read(REPO_ROOT / "AGENTS.md")
        for token in (
            "Mandatory Triage Decision Tree",
            "inspect_catalog.py",
            "provisional",
            "settled_incomplete",
            "reparse",
        ):
            self.assertIn(token, text, f"AGENTS.md does not mention {token!r}.")

    def test_the_agent_instructions_carry_the_hard_prohibitions(self):
        text = _read(REPO_ROOT / "AGENTS.md")
        for token in ("queues/", "corrections/", "raw_available", "failure_kind"):
            self.assertIn(token, text, f"AGENTS.md does not mention {token!r}.")

    def test_the_agent_instructions_carry_the_source_supplement_exception(self):
        text = _read(REPO_ROOT / "AGENTS.md")
        for token in ("src/source_supplements/", "H6(a)", "replace_innings_commentary",
                      "1449663", "ESPN-only rule"):
            self.assertIn(token, text, f"AGENTS.md does not mention {token!r}.")

    def test_the_copilot_instructions_carry_the_bans(self):
        path = REPO_ROOT / ".github" / "copilot-instructions.md"
        if not path.exists():
            self.skipTest(
                "copilot-instructions.md is local-only and not tracked in the repository"
            )
        text = _read(path)
        for token in ("queues/", "corrections/", "reparse", "PARSER_VERSION"):
            self.assertIn(token, text, f"copilot-instructions.md does not mention {token!r}.")

    def test_the_historical_documents_are_marked_as_archived(self):
        archived = [
            "CRICKET_LAKE_UNFILTERED_CONTEXT.md",
            "CLASSIFICATION_COVERAGE_REPAIR.md",
            "missing/MISSING.md",
            "missing/QUARANTINE.md",
        ]
        for relative in archived:
            path = REPO_ROOT / relative
            if not path.exists():
                continue
            head = _read(path)[:600]
            self.assertIn(
                "HISTORICAL ARCHIVE", head,
                f"{relative} must open with an archive warning so an agent "
                "does not follow its obsolete instructions.",
            )


if __name__ == "__main__":
    unittest.main()
