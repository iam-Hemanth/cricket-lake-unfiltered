"""
src/shard_store.py
Storage for the lake's two layers: raw payloads and built matches.

Both layers live in gzipped tar archives that are split into a fixed number
of shards. A match always belongs to the same shard, so a shard can be
fetched, verified and replaced on its own.

The catalog decides which archive holds a match and what the digest of its
member must be. Nothing here infers precedence from a file name or from the
order archives happen to be unpacked in: a member is only accepted when it
matches the digest the catalog recorded for it.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
from contextlib import closing
import tarfile
import tempfile
import zlib
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from src.catalog_db import NUM_SHARDS
from src.commentary import bundle_sha256_from_members, raw_payload_files

#: The layers the lake stores.
LAYER_RAW = "raw"
LAYER_BUILT = "built"


def shard_id(match_id: str, num_shards: int = NUM_SHARDS) -> int:
    """The shard a match belongs to.

    ESPN match ids are integers, so the shard is simply the id modulo the
    shard count. Any id that is not an integer falls back to a CRC32, which
    keeps the mapping stable without needing a different scheme.
    """
    text = str(match_id)
    try:
        return int(text) % num_shards
    except ValueError:
        return zlib.crc32(text.encode("utf-8")) % num_shards


def shard_name(layer: str, index: int, num_shards: int = NUM_SHARDS) -> str:
    """The archive name of one shard."""
    return f"{layer}_shard_{index:02d}.tar.gz"


def pack_name(layer: str, stamp: str) -> str:
    """The archive name of an incremental pack."""
    return f"{layer}_pack_{stamp}.tar.gz"


def sha256_bytes(payload: bytes) -> str:
    """The digest of a byte string."""
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    """The digest of a file's contents."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def member_digest(payload: bytes) -> str:
    """The digest of an archive member's uncompressed content.

    The catalog stores the digest of the content, not of the gzip wrapper,
    so a member can be verified after it is extracted.
    """
    return sha256_bytes(payload)


def members_by_match(layer: str, members: Dict[str, bytes]) -> Dict[str, Dict[str, bytes]]:
    """Group an archive's members by the match they belong to.

    A raw match occupies every ``<match_id>/...`` member in the archive: its
    scorecard, every commentary chunk, and its fetch metadata. A built match
    occupies ``<match_id>.json``. Grouping once keeps every later lookup O(1).
    """
    grouped: Dict[str, Dict[str, bytes]] = {}
    if layer == LAYER_RAW:
        for name, payload in members.items():
            if "/" not in name:
                continue
            match_id, base = name.split("/", 1)
            if not match_id or not base or base.startswith("._"):
                continue
            grouped.setdefault(match_id, {})[name] = payload
        return grouped
    for name, payload in members.items():
        if "/" in name or not name.endswith(".json"):
            continue
        grouped.setdefault(name[:-5], {})[name] = payload
    return grouped


def has_payload(layer: str, match_id: str, match_members: Dict[str, bytes]) -> bool:
    """Whether a match's member group holds the payload the layer requires."""
    if layer == LAYER_RAW:
        return f"{match_id}/scorecard.json.gz" in match_members
    return f"{match_id}.json" in match_members


def member_digest_for(layer: str, match_id: str, match_members: Dict[str, bytes]) -> Optional[str]:
    """The digest the catalog stores for a match's member group."""
    if layer == LAYER_RAW:
        return bundle_sha256_from_members(match_members, match_id)
    payload = match_members.get(f"{match_id}.json")
    return member_digest(payload) if payload is not None else None


def _add_member(archive: tarfile.TarFile, name: str, payload: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(payload)
    info.mtime = 0
    info.mode = 0o644
    archive.addfile(info, io.BytesIO(payload))


def write_pack(
    out_path: str | Path,
    layer: str,
    members: Dict[str, bytes],
) -> Path:
    """Write a set of archive members into a gzipped tar archive.

    ``members`` maps an archive member name to its uncompressed content.
    The archive is written beside its destination and renamed into place, so
    a partial write is never published.
    """
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    os.close(handle)
    temp_path = Path(temp_name)
    try:
        with tarfile.open(temp_path, "w:gz") as archive:
            for name in sorted(members):
                payload = members[name]
                _add_member(archive, name, payload)
        temp_path.replace(target)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def read_pack(path: str | Path) -> Dict[str, bytes]:
    """Read every member of a gzipped tar archive into memory."""
    members: Dict[str, bytes] = {}
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            if not member.isfile():
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            members[member.name] = handle.read()
    return members


def collect_raw_members(raw_match_dirs: Dict[str, Path]) -> Dict[str, bytes]:
    """Gather the raw members of several match directories.

    Each match directory contributes its scorecard, every commentary chunk it
    holds, and its fetch metadata, so the raw layer keeps the complete
    evidence of a fetch. The ``*.json.gz`` payloads are stored uncompressed
    inside the archive, which is the convention both the migration and the
    ingest path already use.
    """
    members: Dict[str, bytes] = {}
    for match_id, directory in raw_match_dirs.items():
        directory = Path(directory)
        for path in raw_payload_files(directory):
            with gzip.open(path, "rb") as handle:
                members[f"{match_id}/{path.name}"] = handle.read()
        for name in ("fetch_meta.json", "meta.json"):
            metadata = directory / name
            if metadata.exists():
                members[f"{match_id}/{name}"] = metadata.read_bytes()
    return members


def catalog_targets(
    connection,
    wanted_ids: Iterable[str],
    layer: str = LAYER_RAW,
) -> Dict[str, List[Tuple[str, str]]]:
    """Group the wanted match ids by the archive that holds them.

    The catalog names the authoritative archive and the digest of each
    match's member. Grouping by archive means every archive is opened once,
    no matter how many matches it holds.
    """
    column = "raw_archive" if layer == LAYER_RAW else "built_archive"
    digest_column = "raw_sha256" if layer == LAYER_RAW else "built_sha256"
    targets: Dict[str, List[Tuple[str, str]]] = {}
    ids = [str(mid) for mid in wanted_ids]
    if not ids:
        return targets
    placeholders = ", ".join("?" for _ in ids)
    cursor = connection.execute(
        f"SELECT match_id, {column} AS archive, {digest_column} AS digest"
        f"  FROM matches WHERE match_id IN ({placeholders})",
        ids,
    )
    for row in cursor:
        archive = row["archive"]
        if not archive:
            continue
        targets.setdefault(str(archive), []).append((str(row["match_id"]), row["digest"]))
    return targets


def materialize_from_catalog(
    connection,
    wanted_ids: Iterable[str],
    archive_dir: str | Path,
    dest_dir: str | Path,
    layer: str = LAYER_RAW,
    verify: bool = True,
) -> Dict[str, Any]:
    """Extract the wanted matches from the archives the catalog names.

    Only the members the catalog points at are extracted, and their digests
    are checked. A member whose digest does not match is reported and left
    out, because a corrupted archive must never be mistaken for good data.
    """
    archive_root = Path(archive_dir)
    destination = Path(dest_dir)
    destination.mkdir(parents=True, exist_ok=True)

    targets = catalog_targets(connection, wanted_ids, layer)
    extracted: List[str] = []
    missing: List[str] = []
    mismatched: List[str] = []
    archives_opened: List[str] = []

    for archive_name, entries in sorted(targets.items()):
        archive_path = archive_root / archive_name
        if not archive_path.exists():
            missing.extend(match_id for match_id, _ in entries)
            continue
        archives_opened.append(archive_name)
        members = read_pack(archive_path)
        grouped = members_by_match(layer, members)
        for match_id, digest in entries:
            match_members = grouped.get(match_id) or {}
            if not has_payload(layer, match_id, match_members):
                missing.append(match_id)
                continue
            if verify and digest:
                actual = member_digest_for(layer, match_id, match_members)
                if actual != digest:
                    mismatched.append(match_id)
                    continue
            if layer == LAYER_RAW:
                target_dir = destination / match_id
                target_dir.mkdir(parents=True, exist_ok=True)
                for name, payload in match_members.items():
                    base = name.split("/", 1)[1]
                    if base.endswith(".json.gz"):
                        with gzip.open(target_dir / base, "wb") as out:
                            out.write(payload)
                    elif base in ("fetch_meta.json", "meta.json"):
                        (target_dir / base).write_bytes(payload)
            else:
                with open(destination / f"{match_id}.json", "wb") as out:
                    out.write(match_members[f"{match_id}.json"])
            extracted.append(match_id)

    return {
        "extracted": extracted,
        "missing": missing,
        "mismatched": mismatched,
        "archives_opened": archives_opened,
        "archive_count": len(archives_opened),
    }


def _index_archive(
    source: Path,
    layer: str,
    wanted: Set[str],
    index: sqlite3.Connection,
    spool: BinaryIO,
) -> None:
    """Read a source tar once, spooling only its authoritative members.

    A gzipped tar cannot cheaply seek to a decompressed offset. Independent
    fast gzip frames let us jump straight to each member even when a pack
    spans all 64 shards, without a second full lake's worth of *expanded*
    bytes on the runner. The disposable index holds offsets, not payloads.
    """
    with gzip.open(source, "rb") as stream, tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            # Before Python 3.13, even stream mode retains every TarInfo.
            archive.members.clear()
            if not member.isfile():
                continue
            name = member.name
            if layer == LAYER_RAW:
                match_id, _, base = name.partition("/")
                if not match_id or not base or base.startswith("._"):
                    continue
            else:
                if "/" in name or not name.endswith(".json"):
                    continue
                match_id = name[:-5]
            if match_id not in wanted:
                continue
            payload = archive.extractfile(member)
            if payload is None:
                continue
            offset = spool.tell()
            with payload, gzip.GzipFile(fileobj=spool, mode="wb", compresslevel=1) as frame:
                shutil.copyfileobj(payload, frame, length=128 * 1024)
            # As with read_pack(), the last occurrence of a name in this
            # authoritative tar wins. Never pick a copy in a different tar.
            index.execute(
                "INSERT OR REPLACE INTO members VALUES (?, ?, ?, ?)",
                (match_id, name, offset, member.size),
            )


def _read_indexed_match(index: sqlite3.Connection, spool: BinaryIO, match_id: str) -> Dict[str, bytes]:
    """Materialize just one match for the shared raw/built digest check."""
    members = {}
    for name, offset, size in index.execute(
        "SELECT name, offset, size FROM members WHERE match_id = ? ORDER BY name", (match_id,)
    ):
        spool.seek(offset)
        with gzip.GzipFile(fileobj=spool, mode="rb") as frame:
            data = frame.read(size)
        if len(data) != size:
            raise OSError(f"Truncated compaction spool for {name}")
        members[name] = data
    return members


def compact_shards(
    connection,
    layer: str,
    archive_dir: str | Path,
    out_dir: str | Path,
    pending_packs: Sequence[str],
    num_shards: int = NUM_SHARDS,
) -> Dict[str, Any]:
    """Fold verified matches into one output shard at a time.

    Scan the catalog and every source before replacing anything: callers
    can use the same input and output directory. RAM holds catalog keys,
    bounded disk-index pages, and one match, not a shard or a pack.
    """
    if layer not in (LAYER_RAW, LAYER_BUILT) or num_shards <= 0:
        raise ValueError("Expected a raw or built layer and a positive shard count")
    archive_root = Path(archive_dir)
    output_root = Path(out_dir)
    output_root.mkdir(parents=True, exist_ok=True)
    column = f"{layer}_archive"
    sources: Dict[str, Set[str]] = {}
    targets: Dict[int, List[Tuple[str, str, Optional[str]]]] = {}
    for row in connection.execute(
        f"SELECT match_id, {column} AS archive, {layer}_sha256 AS digest"
        f" FROM matches WHERE {column} IS NOT NULL"
    ):
        match_id, source = str(row["match_id"]), str(row["archive"])
        sources.setdefault(source, set()).add(match_id)
        targets.setdefault(shard_id(match_id, num_shards), []).append(
            (match_id, source, row["digest"])
        )

    missing: Set[str] = set()
    invalid: Set[str] = set()
    written: List[str] = []
    placed: List[Tuple[str, str]] = []
    with tempfile.TemporaryDirectory(dir=output_root, prefix=".compacting-") as work:
        stage = Path(work)
        with closing(sqlite3.connect(stage / "index.sqlite")) as index, \
                tempfile.TemporaryFile(dir=stage) as spool:
            # Only the private scratch index is disposable; never change the catalog pragmas.
            index.execute("PRAGMA journal_mode=OFF")
            index.execute("PRAGMA cache_size=-4096")
            index.execute(
                "CREATE TABLE members (match_id TEXT, name TEXT, offset INTEGER, size INTEGER,"
                " PRIMARY KEY(match_id, name)) WITHOUT ROWID"
            )
            for source, wanted in sorted(sources.items()):
                path = archive_root / source
                if not path.is_file():
                    missing.add(source)
                    continue
                _index_archive(path, layer, wanted, index, spool)
            index.commit()
            for number, rows in sorted(targets.items()):
                name = shard_name(layer, number, num_shards)
                before = len(placed)
                with tarfile.open(stage / name, "w:gz") as archive:
                    for match_id, source, digest in sorted(rows):
                        members = _read_indexed_match(index, spool, match_id)
                        if not has_payload(layer, match_id, members) or (
                            digest and member_digest_for(layer, match_id, members) != digest
                        ):
                            # A bad pack must stay referenced. A bad shard must
                            # not be overwritten with an incomplete replacement.
                            invalid.add(source)
                            del members
                            continue
                        for key, payload in members.items():
                            _add_member(archive, key, payload)
                        del members, payload
                        placed.append((name, match_id))
                if len(placed) > before:
                    written.append(name)

        unsafe = invalid.intersection(written)
        if unsafe:
            raise ValueError(f"Refusing to overwrite unverified shards: {sorted(unsafe)}")
        for name in written:
            (stage / name).replace(output_root / name)

    connection.executemany(f"UPDATE matches SET {column} = ? WHERE match_id = ?", placed)
    return {
        "shards_written": written,
        "rows_repointed": len(placed),
        "superseded_assets": sorted(missing),
        "unverified_assets": sorted(invalid),
        "pending_packs": list(pending_packs),
    }


def write_raw_pack(
    out_path: str | Path,
    raw_match_dirs: Dict[str, Path],
) -> Tuple[Path, Dict[str, str]]:
    """Pack raw match directories into one archive.

    Returns the archive path and the full-bundle digest of each match, so the
    catalog records exactly what the archive holds: scorecard, every
    commentary chunk and the fetch metadata.
    """
    members = collect_raw_members(raw_match_dirs)
    path = write_pack(out_path, LAYER_RAW, members)
    grouped = members_by_match(LAYER_RAW, members)
    digests: Dict[str, str] = {}
    for match_id in raw_match_dirs:
        match_members = grouped.get(str(match_id)) or {}
        if not has_payload(LAYER_RAW, str(match_id), match_members):
            continue
        digests[str(match_id)] = member_digest_for(LAYER_RAW, str(match_id), match_members)
    return path, digests


def write_built_pack(
    out_path: str | Path,
    built_matches: Dict[str, bytes],
) -> Tuple[Path, Dict[str, str]]:
    """Pack built match JSONs into one archive, returning their digests.

    The keys are match ids. A key that already carries the ``.json``
    extension is accepted as well, so a caller cannot end up with a member
    named ``<id>.json.json`` and a catalog row that points at nothing.
    """
    members: Dict[str, bytes] = {}
    digests: Dict[str, str] = {}
    for match_id, payload in built_matches.items():
        stem = str(match_id)
        if stem.endswith(".json"):
            stem = stem[:-5]
        members[f"{stem}.json"] = payload
        digests[stem] = member_digest(payload)
    path = write_pack(out_path, LAYER_BUILT, members)
    return path, digests
