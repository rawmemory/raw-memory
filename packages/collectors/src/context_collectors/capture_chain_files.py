"""Bounded, non-materializing reads of one source's L0 buckets and shared ledgers."""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from context_hub.blob_store import MAX_BLOB_BYTES, BlobStore
from context_hub.cloud_files import is_placeholder, safe_directory
from context_hub.raw_log import REVISION, RawLog, _safe_source_component, native_key
from context_hub.store import _extract_valid_until

from .capture_manifest import _DIGEST, _name, _strict_object

_MAX_LINE = 32 << 20
_MAX_BYTES = 4 << 30
_MAX_RECORDS = 500_000
_MAX_ENTRIES = 200_000
_TIERS = {"shareable", "redacted", "local_only"}


class Changed(Exception):
    pass


class LimitExceeded(Exception):
    pass


class MissingBlob(Exception):
    pass


def _invalid(_):
    raise ValueError


def decode(data: str | bytes) -> dict:
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    obj = json.loads(data, object_pairs_hook=_strict_object, parse_constant=_invalid)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _stamp(info: os.stat_result) -> tuple:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def fingerprint(path: Path) -> tuple:
    info = path.lstat()
    if is_placeholder(path, info):
        raise ValueError
    return _stamp(info)


@dataclass(slots=True)
class Edition:
    origin: str
    order: tuple[int, int]
    start: int
    expires: int | None
    path: Path
    offset: int
    checksum: bytes
    conflict: bool = False


class Archive:
    """Retain only offsets and identity metadata across editions, never a second body store."""

    def __init__(self, root: Path, source: str, check: Callable[[], None]):
        self.log = RawLog(root / "raw", create=False)
        self.blobs = BlobStore(root / "blobs", create=False)
        self.source = source
        self.check = check
        self.files = self._inventory()
        self.blob_files: dict[Path, tuple] = {}
        self.tombstones: set[str] = set()
        self.revoked: set[str] = set()
        self.overrides: dict[str, dict] = {}
        self.records = 0
        self.bytes = sum(info[2] for info in self.files.values())
        if self.bytes > _MAX_BYTES:
            raise LimitExceeded

    def _inventory(self) -> dict[Path, tuple]:
        wanted = _safe_source_component(self.source) + ".jsonl"
        if not safe_directory(self.log.root):
            raise FileNotFoundError
        stack = [self.log.root]
        files = {}
        visited = 0
        while stack:
            directory = stack.pop()
            if not safe_directory(directory) or is_placeholder(directory, directory.lstat()):
                raise ValueError
            with os.scandir(directory) as entries:
                for entry in entries:
                    visited += 1
                    if visited > _MAX_ENTRIES:
                        raise LimitExceeded
                    path = Path(entry.path)
                    if entry.is_symlink():
                        raise ValueError
                    if entry.name == wanted or path in (self.log.tombstones_path, self.log.privacy_overrides_path):
                        files[path] = fingerprint(path)
                    elif entry.is_dir(follow_symlinks=False):
                        stack.append(path)
                    elif entry.name in {f".{wanted}.icloud", "._tombstones.jsonl.icloud",
                                        "._privacy_overrides.jsonl.icloud"}:
                        raise ValueError
        return files

    def unchanged(self) -> bool:
        return self.files == self._inventory() and all(
            safe_directory(p.parent) and fingerprint(p) == stamp
            for p, stamp in self.blob_files.items()
        )

    @contextmanager
    def open(self, path: Path) -> Iterator[BinaryIO]:
        if not safe_directory(path.parent) or fingerprint(path) != self.files[path]:
            raise Changed
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fp:
            if _stamp(os.fstat(fp.fileno())) != self.files[path]:
                raise Changed
            yield fp

    @staticmethod
    def _line(fp: BinaryIO) -> bytes:
        line = fp.readline(_MAX_LINE + 1)
        if len(line) > _MAX_LINE:
            raise LimitExceeded
        if not line.endswith(b"\n"):
            raise ValueError
        return line

    def _records(self, path: Path):
        size = self.files[path][2]
        if not size and path.name.startswith("_"):
            raise ValueError
        with self.open(path) as fp:
            while (position := fp.tell()) < size:
                if self.records % 256 == 0:
                    self.check()
                self.records += 1
                if self.records > _MAX_RECORDS:
                    raise LimitExceeded
                line = self._line(fp)
                event = decode(line)
                if not _name(event.get("id"), 512):
                    raise ValueError
                yield position, line, event
            if fp.tell() != size:
                raise Changed

    def _ledgers(self) -> None:
        # RawLog.privacy_overrides backs up malformed input. Here a read must
        # neither create a backup nor relax an unreadable restriction.
        path = self.log.tombstones_path
        if path in self.files:
            for _, _, entry in self._records(path):
                if type(entry.get("deleted_at")) is not int:
                    raise ValueError
                self.tombstones.add(entry["id"])
        path = self.log.privacy_overrides_path
        if path in self.files:
            for _, _, entry in self._records(path):
                if (entry.get("tier") not in _TIERS or type(entry.get("updated_at")) is not int
                        or (entry.get("lock") is not None and type(entry["lock"]) is not bool)):
                    raise ValueError
                self.overrides[entry["id"]] = entry
            if not self.overrides:
                raise ValueError

    def latest(self, connector: str) -> dict[str, Edition]:
        # Reschedules can move either way across the requested time boundary.
        # Follow ordered_replay's local revision, then observation time, before filtering.
        self._ledgers()
        latest: dict[str, Edition] = {}
        other_ids = set()
        for path in sorted(self.files):
            if path.name.startswith("_"):
                continue
            for position, line, event in self._records(path):
                prov = event["provenance"]
                if event["source"] != self.source or not _name(prov["connector"], 256):
                    raise ValueError
                rid = event["id"]
                if prov["connector"] != connector:
                    other_ids.add(rid)
                    continue
                rev = prov.get("extra", {}).get(REVISION, 0)
                observed = event.get("t_observed", 0)
                if (type(rev) is not int or rev < 0 or type(observed) is not int
                        or type(event["t_start"]) is not int or not _name(prov["source_id"], 512)):
                    raise ValueError
                day = datetime.datetime.fromtimestamp(max(0, event["t_start"]) / 1000, datetime.UTC)
                if path.parent != self.log.root / day.strftime("%Y/%m/%d"):
                    raise ValueError
                if rid in self.tombstones:
                    self.revoked.add(native_key(event))
                order = rev, observed
                old = latest.get(rid)
                if old and old.order > order:
                    continue
                checksum = hashlib.sha256(line).digest()
                conflict = bool(old and old.order == order and (old.conflict or old.checksum != checksum))
                latest[rid] = Edition(
                    native_key(event), order, event["t_start"], _extract_valid_until(event),
                    path, position, checksum, conflict,
                )
        for rid in latest.keys() & other_ids:
            latest[rid].conflict = True
        return latest

    def read(self, fp: BinaryIO, edition: Edition) -> dict:
        fp.seek(edition.offset)
        line = self._line(fp)
        if hashlib.sha256(line).digest() != edition.checksum:
            raise Changed
        return decode(line)

    def body(self, sha: str) -> str:
        if not isinstance(sha, str) or not _DIGEST.fullmatch(sha):
            raise MissingBlob
        path = self.blobs.root / sha[:2] / (sha + ".txt")
        try:
            if not safe_directory(path.parent):
                raise MissingBlob
            stamp = fingerprint(path)
        except (OSError, ValueError) as exc:
            raise MissingBlob from exc
        if self.blob_files.setdefault(path, stamp) != stamp:
            raise Changed
        self.bytes += stamp[2]
        if stamp[2] > MAX_BLOB_BYTES or self.bytes > _MAX_BYTES:
            raise LimitExceeded
        text = self.blobs.verify_blob_text(sha)
        if text is None:
            raise MissingBlob
        return text
