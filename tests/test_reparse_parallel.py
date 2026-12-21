"""Parallel reparse: plan, chunk deltas and the single merge.

These tests drive the chunk and merge phases offline on a temporary catalog.
They check that a chunk writes a built pack plus a catalog-row delta, that
merge applies the deltas and uploads the catalog with the optimistic check,
and that two chunks rebuilding disjoint matches produce the same catalog rows
as one sequential reparse.
"""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from helpers import ball, details

from src import catalog_db, shard_store
from src.builder import PARSER_VERSION
from src.commentary import save_raw_payload, write_fetch_meta

NOW = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
FIXED_NOW = NOW.isoformat()
OLD_PARSER = "0.0.1-old"
RAW_PACK = "raw_pack_seed.tar.gz"


def _store_bundle(raw_root: Path, match_id: str, payload: dict) -> None:
    match_dir = raw_root / match_id
    save_raw_payload(
        match_dir, "scorecard.json",
        json.dumps(payload, ensure_ascii=False).encode("utf-8"), "u", 200,
    )
    save_raw_payload(
        match_dir, "commentary_inn1_chunk0.json",
        json.dumps({"comments": [ball()]}).encode("utf-8"), "u", 200,
    )
    write_fetch_meta(match_dir, match_id)


def _run_cli(argv):
    """Run pipeline_reparse.main() with no network and captured stdout."""
    from scripts import pipeline_reparse

    output = io.StringIO()
    with mock.patch("urllib.request.urlopen",
                    side_effect=AssertionError("unexpected network call")), \
            mock.patch.object(sys, "argv", ["pipeline_reparse.py"] + argv), \
            contextlib.redirect_stdout(output):
        code = pipeline_reparse.main()
    return code, output.getvalue()


class ParallelReparseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.seed_raw = self.root / "seed_raw"
        self.payloads = {}
        for match_id in ("100", "101", "102"):
            payload = details()
            payload["content"]["innings"][0].update(
                runs=0, wickets=0, balls=1, penalties=0,
                wides=0, noballs=0, byes=0, legbyes=0,
            )
            self.payloads[match_id] = payload
            _store_bundle(self.seed_raw, match_id, payload)
        self.seed_pack, self.digests = shard_store.write_raw_pack(
            self.root / RAW_PACK,
            {match_id: self.seed_raw / match_id for match_id in self.payloads},
        )
        self.seed_catalog = self.root / "seed_catalog.sqlite.gz"
        connection = catalog_db.open_catalog(self.root / "seed_catalog.sqlite")
        for match_id in self.payloads:
            catalog_db.upsert_match(
                connection, match_id,
                raw_available=1,
                raw_archive=RAW_PACK,
                raw_sha256=self.digests[match_id],
                raw_fetched_at="2026-11-01T00:00:00+00:00",
                parser_version=OLD_PARSER,
                schema_version="3.2.0",
                built_archive="built_pack_old.tar.gz",
                built_sha256="b" * 64,
                validation_tier="clean",
                maturity_state="settled",
                updated_at="2026-11-01T00:00:00+00:00",
            )
        catalog_db.save_catalog_gz(connection, self.seed_catalog)
        connection.close()

    def _workdir(self, name: str) -> Path:
        work = self.root / name
        (work / "archives").mkdir(parents=True)
        shutil.copyfile(self.seed_catalog, work / "lake_catalog.sqlite.gz")
        shutil.copyfile(self.seed_pack, work / "archives" / RAW_PACK)
        return work

    def _load_catalog(self, path: Path):
        connection = catalog_db.load_catalog_gz(path)
        rows = {
            str(row["match_id"]): dict(row)
            for row in connection.execute("SELECT * FROM matches ORDER BY match_id")
        }
        connection.close()
        return rows

    def test_plan_emits_a_twenty_chunk_matrix(self):
        code, output = _run_cli([
            "--plan", "--chunks", "20",
            "--workdir", str(self.root / "plan_work"),
            "--catalog", str(self.seed_catalog),
            "--match-ids", "100,101,102",
            "--now", FIXED_NOW,
        ])
        self.assertEqual(code, 0)
        plan = json.loads(output)
        self.assertEqual(plan["targeted"], 3)
        self.assertEqual(plan["chunk_count"], 20)
        self.assertEqual(plan["chunk_size"], 1)
        self.assertEqual(plan["chunks"], list(range(20)))
        self.assertEqual(plan["matrix"], {"chunk": list(range(20))})
        self.assertEqual(plan["now_utc"], FIXED_NOW)
        self.assertEqual(plan["stamp"], "20261221T120000Z")

    def test_a_chunk_writes_its_delta_and_built_pack_without_saving_the_catalog(self):
        work = self._workdir("chunk_work")
        before = (work / "lake_catalog.sqlite.gz").read_bytes()
        delta_dir = self.root / "chunk_delta"
        code, output = _run_cli([
            "--workdir", str(work),
            "--catalog", str(work / "lake_catalog.sqlite.gz"),
            "--match-ids", "100,101,102",
            "--chunk-index", "1",
            "--chunk-size", "1",
            "--now", FIXED_NOW,
            "--delta-dir", str(delta_dir),
        ])
        self.assertEqual(code, 0)
        summary = json.loads(output)
        self.assertEqual(summary["chunk"], 1)
        self.assertEqual(summary["rebuilt"], 1)
        self.assertEqual(summary["failed"], 0)

        delta = json.loads((delta_dir / "delta_01.json").read_text(encoding="utf-8"))
        self.assertEqual(delta["chunk_index"], 1)
        self.assertEqual(delta["targeted"], 1)
        self.assertEqual(delta["rebuilt"], 1)
        self.assertEqual(delta["failures"], [])
        self.assertEqual(len(delta["rows"]), 1)
        row = delta["rows"][0]
        self.assertEqual(row["match_id"], "101")
        self.assertEqual(row["outcome"], "rebuilt")
        pack_name = delta["built_pack"]
        self.assertEqual(row["built_archive"], pack_name)
        self.assertTrue(pack_name.startswith("built_pack_"))
        pack_path = delta_dir / pack_name
        self.assertTrue(pack_path.is_file())
        members = shard_store.read_pack(pack_path)
        self.assertEqual(sorted(members), ["101.json"])
        self.assertEqual(
            row["built_sha256"],
            shard_store.member_digest(members["101.json"]),
        )
        fields = row["fields"]
        self.assertEqual(fields["built_archive"], pack_name)
        self.assertEqual(fields["built_sha256"], row["built_sha256"])
        self.assertEqual(fields["parser_version"], PARSER_VERSION)
        self.assertEqual(fields["validation_tier"], "clean")
        self.assertEqual(fields["raw_archive"], RAW_PACK)
        self.assertEqual(fields["now_utc"], FIXED_NOW)

        # The chunk job must not write the shared catalog.
        self.assertEqual((work / "lake_catalog.sqlite.gz").read_bytes(), before)

    def test_a_failed_build_is_recorded_as_a_failed_delta_row(self):
        bad_raw = self.root / "bad_raw"
        _store_bundle(bad_raw, "200", {"match": details()["match"]})
        _store_bundle(bad_raw, "201", self.payloads["100"])
        bad_pack, bad_digests = shard_store.write_raw_pack(
            self.root / "bad_raw_pack.tar.gz",
            {"200": bad_raw / "200", "201": bad_raw / "201"},
        )
        work = self.root / "failure_work"
        (work / "archives").mkdir(parents=True)
        shutil.copyfile(bad_pack, work / "archives" / "bad_raw_pack.tar.gz")
        connection = catalog_db.open_catalog(self.root / "failure_seed.sqlite")
        for match_id in ("200", "201"):
            catalog_db.upsert_match(
                connection, match_id,
                raw_available=1, raw_archive="bad_raw_pack.tar.gz",
                raw_sha256=bad_digests[match_id],
                parser_version=OLD_PARSER, validation_tier="clean",
                maturity_state="settled",
            )
        catalog_db.save_catalog_gz(connection, work / "lake_catalog.sqlite.gz")
        connection.close()

        delta_dir = self.root / "failure_delta"
        code, _ = _run_cli([
            "--workdir", str(work),
            "--catalog", str(work / "lake_catalog.sqlite.gz"),
            "--match-ids", "200,201",
            "--chunk-index", "0",
            "--chunk-size", "2",
            "--now", FIXED_NOW,
            "--delta-dir", str(delta_dir),
        ])
        self.assertEqual(code, 0)
        delta = json.loads((delta_dir / "delta_00.json").read_text(encoding="utf-8"))
        self.assertEqual(len(delta["failures"]), 1)
        self.assertEqual(delta["failures"][0]["match_id"], "200")
        by_id = {row["match_id"]: row for row in delta["rows"]}
        self.assertEqual(by_id["200"]["outcome"], "failed")
        self.assertIsNone(by_id["200"]["built_archive"])
        self.assertEqual(by_id["200"]["fields"]["validation_tier"], "failed")
        self.assertEqual(by_id["201"]["outcome"], "rebuilt")
        self.assertEqual(delta["updated_rows"], 2)
        members = shard_store.read_pack(delta_dir / delta["built_pack"])
        self.assertEqual(sorted(members), ["201.json"])

    def test_two_chunks_merge_to_the_same_catalog_as_one_sequential_run(self):
        from scripts import pipeline_reparse

        # Sequential path: one process rebuilds all three targets.
        seq_work = self._workdir("seq_work")
        code, seq_output = _run_cli([
            "--workdir", str(seq_work),
            "--catalog", str(seq_work / "lake_catalog.sqlite.gz"),
            "--match-ids", "100,101,102",
            "--now", FIXED_NOW,
        ])
        self.assertEqual(code, 0)
        seq_summary = json.loads(seq_output)
        self.assertEqual(seq_summary["rebuilt"], 3)
        seq_rows = self._load_catalog(seq_work / "lake_catalog.sqlite.gz")

        # Parallel path: two chunks from the same snapshot, then one merge.
        plan = pipeline_reparse.build_plan_payload(
            ["100", "101", "102"], 2, NOW, PARSER_VERSION,
            None, "100,101,102", False, None, False,
        )
        self.assertEqual(plan["chunk_size"], 2)
        merged_deltas = self.root / "merged_deltas"
        merged_deltas.mkdir()
        for chunk_index in (0, 1):
            work = self._workdir(f"chunk_work_{chunk_index}")
            delta_dir = self.root / f"chunk_delta_{chunk_index}"
            code, _ = _run_cli([
                "--workdir", str(work),
                "--catalog", str(work / "lake_catalog.sqlite.gz"),
                "--match-ids", "100,101,102",
                "--chunk-index", str(chunk_index),
                "--chunk-size", str(plan["chunk_size"]),
                "--now", FIXED_NOW,
                "--delta-dir", str(delta_dir),
            ])
            self.assertEqual(code, 0)
            for path in delta_dir.iterdir():
                shutil.copyfile(path, merged_deltas / path.name)

        merge_work = self._workdir("merge_work")
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        code, merge_output = _run_cli([
            "--merge",
            "--workdir", str(merge_work),
            "--catalog", str(merge_work / "lake_catalog.sqlite.gz"),
            "--plan-file", str(plan_path),
            "--deltas-dir", str(merged_deltas),
            "--now", FIXED_NOW,
        ])
        self.assertEqual(code, 0)
        merge_summary = json.loads(merge_output)
        self.assertEqual(merge_summary["targeted"], 3)
        self.assertEqual(merge_summary["rebuilt"], 3)
        self.assertEqual(merge_summary["q4_added"], 0)
        self.assertEqual(merge_summary["failed"], 0)
        self.assertEqual(merge_summary["updated_rows"], 3)
        self.assertTrue(merge_summary["has_changes"])
        self.assertEqual(len(merge_summary["built_packs"]), 2)
        self.assertIsNone(merge_summary["built_pack"])
        merged_rows = self._load_catalog(merge_work / "lake_catalog.sqlite.gz")

        self.assertEqual(sorted(merged_rows), sorted(seq_rows))
        for match_id in sorted(seq_rows):
            seq = dict(seq_rows[match_id])
            merged = dict(merged_rows[match_id])
            seq_pack = seq.pop("built_archive")
            merged_pack = merged.pop("built_archive")
            self.assertEqual(merged, seq, match_id)
            # The parallel catalog points each match at the chunk pack that
            # holds it, and that pack's member digest matches the catalog.
            self.assertTrue(merged_pack.endswith(".tar.gz"))
            self.assertNotEqual(merged_pack, seq_pack)
            pack = merged_deltas / merged_pack
            self.assertTrue(pack.is_file())
            members = shard_store.read_pack(pack)
            self.assertIn(f"{match_id}.json", members)
            self.assertEqual(
                merged["built_sha256"],
                shard_store.member_digest(members[f"{match_id}.json"]),
            )

    def test_merge_uploads_packs_and_guards_the_catalog_upload(self):
        work = self._workdir("upload_chunk_work")
        delta_dir = self.root / "upload_deltas"
        code, _ = _run_cli([
            "--workdir", str(work),
            "--catalog", str(work / "lake_catalog.sqlite.gz"),
            "--match-ids", "100",
            "--chunk-index", "0",
            "--chunk-size", "1",
            "--now", FIXED_NOW,
            "--delta-dir", str(delta_dir),
        ])
        self.assertEqual(code, 0)
        merge_work = self._workdir("upload_merge_work")
        plan_path = self.root / "upload_plan.json"
        plan_path.write_text(json.dumps({
            "targeted": 1,
            "chunk_size": 1,
            "now_utc": FIXED_NOW,
            "stamp": "20261221T120000Z",
            "catalog_updated_at": "2026-12-21T11:30:00Z",
        }), encoding="utf-8")

        uploads = []
        from scripts import pipeline_reparse

        def fake_upload(repo, release, path, **kwargs):
            uploads.append((release, Path(path).name, kwargs.get("expected_updated_at")))
            return Path(path).name

        with mock.patch.object(pipeline_reparse.release_store, "upload_asset",
                               side_effect=fake_upload):
            code, output = _run_cli([
                "--merge",
                "--workdir", str(merge_work),
                "--catalog", str(merge_work / "lake_catalog.sqlite.gz"),
                "--plan-file", str(plan_path),
                "--deltas-dir", str(delta_dir),
                "--now", FIXED_NOW,
                "--upload",
            ])
        self.assertEqual(code, 0)
        summary = json.loads(output)
        self.assertEqual(summary["rebuilt"], 1)
        self.assertEqual(len(uploads), 2)
        built_uploads = [item for item in uploads if item[0] == "lake-built"]
        catalog_uploads = [item for item in uploads if item[0] == "lake-catalog"]
        self.assertEqual(len(built_uploads), 1)
        self.assertEqual(len(catalog_uploads), 1)
        self.assertEqual(built_uploads[0][2], None)
        self.assertEqual(catalog_uploads[0][2], "2026-12-21T11:30:00Z")


class ReparseWorkflowShapeTests(unittest.TestCase):
    def _document(self):
        import yaml
        path = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "reparse.yml"
        return yaml.safe_load(path.read_text(encoding="utf-8"))

    def test_reparse_has_plan_rebuild_merge_and_dispatch_jobs(self):
        document = self._document()
        jobs = document["jobs"]
        for name in ("plan", "rebuild", "merge", "dispatch_publish"):
            self.assertIn(name, jobs)
        rebuild = jobs["rebuild"]
        self.assertEqual(rebuild["needs"], "plan")
        self.assertEqual(rebuild["strategy"]["max-parallel"], 20)
        self.assertIs(rebuild["strategy"]["fail-fast"], False)
        self.assertIn("chunk", rebuild["strategy"]["matrix"])
        self.assertIn("needs.plan.outputs.chunks", rebuild["strategy"]["matrix"]["chunk"])
        merge = jobs["merge"]
        self.assertEqual(set(merge["needs"]), {"plan", "rebuild"})
        self.assertIn("--merge", json.dumps(merge))
        self.assertIn("--upload", json.dumps(merge))
        self.assertIn("needs.merge.outputs.has_changes", jobs["dispatch_publish"]["if"])
        self.assertEqual(jobs["dispatch_publish"]["needs"], "merge")

    def test_plan_uploads_the_shared_catalog_snapshot_and_plan(self):
        text = Path(
            Path(__file__).resolve().parents[1] / ".github" / "workflows" / "reparse.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("--plan", text)
        self.assertIn("reparse-plan", text)
        self.assertIn("reparse-catalog", text)
        self.assertIn("reparse-chunk-*", text)


if __name__ == "__main__":
    unittest.main()
