"""Storage-only regression checks for the lake compactor."""
from __future__ import annotations

import gc
import sys
import tracemalloc
from contextlib import closing
from pathlib import Path
from unittest import mock

import pytest

from scripts import pipeline_compact
from src import catalog_db, shard_store


def _point_at(db, layer, match_id, source, members):
    digest = shard_store.member_digest_for(layer, match_id, members)
    catalog_db.upsert_match(
        db, match_id, validation_tier="clean", maturity_state="settled",
        **{f"{layer}_archive": source, f"{layer}_sha256": digest},
    )


@pytest.mark.parametrize("layer", ["raw", "built"])
def test_two_shards_three_packs_identical_to_catalog_selected_members(tmp_path, layer):
    """Both layers: late replacement, stale duplicates and multi-shard packs."""
    def bundle(mid, version):
        payload = f"{mid}:{version}".encode()
        if layer == "built":
            return {f"{mid}.json": payload}
        return {
            f"{mid}/scorecard.json.gz": payload,
            f"{mid}/commentary_01.json.gz": payload + b"\0commentary",
            f"{mid}/fetch_meta.json": b'{"stored":true}',
            f"{mid}/meta.json": b"",
        }

    a, b = [shard_store.shard_name(layer, n, 2) for n in range(2)]
    x, y, z = [shard_store.pack_name(layer, n) for n in ("01", "02", "03")]
    archives = {
        a: {**bundle("100", "original"), **bundle("102", "original")},
        b: bundle("101", "original"),
        x: {**bundle("103", "old"), **bundle("104", "x")},
        y: {**bundle("105", "y"), **bundle("100", "stale")},
        z: {**bundle("103", "updated"), **bundle("102", "updated")},
    }
    # AppleDouble and stray members never become part of a raw bundle.
    archives[z]["103/._scorecard.json.gz"] = b"resource fork"
    archives[z]["junk"] = b"unrelated"
    by_id = {"100": a, "101": b, "102": z, "103": z, "104": x, "105": y}
    expected = {a: {}, b: {}}
    with closing(catalog_db.open_catalog(tmp_path / "catalog.sqlite")) as db:
        for archive, members in archives.items():
            shard_store.write_pack(tmp_path / archive, layer, members)
        # Reference implementation: group whole source packs in memory and
        # keep only the catalog's match from each, as the old compactor did.
        old = {
            source: shard_store.members_by_match(layer, shard_store.read_pack(tmp_path / source))
            for source in archives
        }
        for mid, source in by_id.items():
            chosen = old[source][mid]
            _point_at(db, layer, mid, source, chosen)
            expected[(a, b)[int(mid) % 2]].update(chosen)
        with mock.patch.object(shard_store, "read_pack", side_effect=AssertionError("bulk read")), \
                mock.patch.object(shard_store, "_index_archive", wraps=shard_store._index_archive) as scan:
            outcome = shard_store.compact_shards(db, layer, tmp_path, tmp_path, [x, y, z], num_shards=2)
        assert sorted(call.args[0].name for call in scan.call_args_list) == sorted(archives)
        assert outcome["shards_written"] == [a, b]
        assert outcome["rows_repointed"] == 6
        assert not outcome["unverified_assets"]
        for name in (a, b):
            assert shard_store.read_pack(tmp_path / name) == expected[name]
        for mid in by_id:
            row = catalog_db.get_match(db, mid)
            assert row[f"{layer}_archive"] == (a, b)[int(mid) % 2]
        assert all((tmp_path / pack).exists() for pack in (x, y, z))
        assert not list(tmp_path.glob(".compacting-*"))


def _peak_for_pack_count(root: Path, count: int) -> int:
    root.mkdir()
    with closing(catalog_db.open_catalog(root / "catalog.sqlite")) as db:
        packs = []
        for n in range(count):
            mid = str(100 + n)
            pack = shard_store.pack_name("built", str(n))
            members = {f"{mid}.json": bytes([65 + n % 26]) * (512 * 1024)}
            shard_store.write_pack(root / pack, "built", members)
            _point_at(db, "built", mid, pack, members)
            packs.append(pack)
        del members
        gc.collect()
        tracemalloc.start()
        try:
            outcome = shard_store.compact_shards(db, "built", root, root, packs, num_shards=2)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert outcome["rows_repointed"] == count
        return peak


def test_peak_payload_memory_is_independent_of_archive_count(tmp_path):
    # Same output shard count. Caching all archives grows by at least 18 MiB;
    # caching one whole shard still grows by 9 MiB. Allow for index metadata.
    small = _peak_for_pack_count(tmp_path / "small", 4)
    large = _peak_for_pack_count(tmp_path / "large", 40)
    assert large <= small + 2 * 1024**2, (small, large)
    assert large < 8 * 1024**2, large


def test_never_overwrite_a_shard_that_still_holds_an_unverified_row(tmp_path):
    shard = shard_store.shard_name("built", 0, 2)
    pack = shard_store.pack_name("built", "01")
    with closing(catalog_db.open_catalog(tmp_path / "catalog.sqlite")) as db:
        shard_store.write_pack(tmp_path / shard, "built", {"100.json": b"damaged"})
        _point_at(db, "built", "100", shard, {"100.json": b"expected"})
        shard_store.write_pack(tmp_path / pack, "built", {"102.json": b"fresh"})
        _point_at(db, "built", "102", pack, {"102.json": b"fresh"})
        before = (tmp_path / shard).read_bytes()
        with pytest.raises(ValueError, match="unverified shards"):
            shard_store.compact_shards(db, "built", tmp_path, tmp_path, [pack], num_shards=2)
        assert (tmp_path / shard).read_bytes() == before
        assert catalog_db.get_match(db, "102")["built_archive"] == pack
        assert not list(tmp_path.glob(".compacting-*"))


@pytest.mark.parametrize("conflict", ["during", "after"])
def test_catalog_upload_conflict_leaves_packs_intact(tmp_path, monkeypatch, conflict):
    archives = tmp_path / "archives"
    pack = shard_store.pack_name("built", "01")
    catalog = tmp_path / "lake_catalog.sqlite.gz"
    with closing(catalog_db.open_catalog(tmp_path / "lake.sqlite")) as db:
        members = {"100.json": b"kept"}
        shard_store.write_pack(archives / pack, "built", members)
        _point_at(db, "built", "100", pack, members)
        catalog_db.save_catalog_gz(db, catalog)
    listing = {"name": catalog.name, "updated_at": "original",
               "digest": "sha256:" + shard_store.sha256_file(catalog)}
    monkeypatch.setattr(sys, "argv", [
        "pipeline_compact.py", "--workdir", str(tmp_path), "--layer", "built",
        "--force", "--upload", "--prune",
    ])
    # A changed remote digest after a successful upload is as unsafe as
    # an optimistic-lock failure during the upload itself.
    catalog_result = RuntimeError("changed") if conflict == "during" else "uploaded"
    message = "changed" if conflict == "during" else "refusing to prune"
    with mock.patch("src.release_store.list_assets", return_value=[listing, {"name": pack}]), \
            mock.patch("src.release_store.upload_asset", side_effect=["shard", catalog_result]) as upload, \
            mock.patch("src.release_store.delete_asset") as delete:
        with pytest.raises(RuntimeError, match=message):
            pipeline_compact.main()
        assert upload.call_args.kwargs["expected_updated_at"] == "original"
        delete.assert_not_called()


@pytest.mark.parametrize("listing", [None, {"updated_at": "other", "digest": "sha256:changed"}])
def test_unguarded_or_stale_local_catalog_never_uploads(tmp_path, monkeypatch, listing):
    (tmp_path / "lake_catalog.sqlite.gz").write_bytes(b"stale catalog")
    monkeypatch.setattr(sys, "argv", [
        "pipeline_compact.py", "--workdir", str(tmp_path), "--force", "--upload", "--prune",
    ])
    with mock.patch("src.release_store.find_asset", return_value=listing), \
            mock.patch("src.release_store.upload_asset") as upload, \
            mock.patch("src.release_store.delete_asset") as delete:
        with pytest.raises(RuntimeError, match="timestamp|does not match"):
            pipeline_compact.main()
        upload.assert_not_called()
        delete.assert_not_called()
