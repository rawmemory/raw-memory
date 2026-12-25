"""Consistent historical snapshots and input-bound checkpoints for AutoDream."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from .atomic_io import atomic_write_json

_MARKER = "shadow-origin.json"


def digest(value: Any) -> str:
    blob = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def run_directory(data_dir: Path, key: str, *, resume: bool) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", key):
        raise ValueError("Invalid backfill run key")
    directory = data_dir / "dream_runs" / key
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("Symlinked checkpoint directory")
    if resume:
        plan = directory / "plan.json"
        if not plan.is_file() or plan.is_symlink():
            raise ValueError("Cannot resume a missing backfill plan")
        if json.loads(plan.read_text(encoding="utf-8")).get("run_key") != key:
            raise ValueError("Mismatched backfill checkpoint")
        if (directory / "report.json").exists() or (directory / "committed.json").exists():
            raise ValueError("Cannot resume an already completed backfill")
        if any(x.is_symlink() for x in directory.rglob("*")):
            raise ValueError("Symlinked checkpoint entry")
    elif directory.exists():
        raise ValueError("Existing checkpoint directory requires explicit resume")
    return directory


def _source_id(src: Path) -> str:
    stat = src.stat()
    return digest([str(src), stat.st_dev, stat.st_ino])


def _evidence_digest(conn: sqlite3.Connection, cutoff: int) -> str:
    """Detect revisions, deletion, or a stricter grant since the clone, ignoring new rows."""
    h = hashlib.sha256()
    rows = conn.execute(
        "SELECT rowid, id, privacy_tier, deleted, valid_until, content_hash, revision FROM raw_events "
        "WHERE rowid <= ? ORDER BY rowid",
        (cutoff,),
    )
    for row in rows:
        h.update(json.dumps(list(row), separators=(",", ":")).encode())
        h.update(b"\n")
    return h.hexdigest()


def _read_only(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=30)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _skip_links(directory: str, names: list[str]) -> set[str]:
    return {name for name in names if (Path(directory) / name).is_symlink()}


def clone_hub_for_shadow_dream(
    src_data_dir: Path,
    dst_data_dir: Path,
    *,
    resume_run_key: str | None = None,
    include_runner_config: bool = True,
) -> dict[str, Any]:
    """Build a validated, private copy next to its destination. Never replace an old run."""
    started = time.monotonic()
    src = Path(src_data_dir).expanduser().resolve()
    raw_dst = Path(dst_data_dir).expanduser()
    dst = raw_dst.resolve()
    if raw_dst.is_symlink() or src.is_relative_to(dst) or dst.is_relative_to(src):
        raise ValueError("Use disjoint source and shadow directories without links")
    src_db, dst_db = src / "hub.sqlite3", dst / "hub.sqlite3"
    if src_db.is_symlink() or not src_db.is_file():
        raise ValueError("Missing or invalid source Hub database")

    if resume_run_key is not None:
        marker = dst / _MARKER
        if (
            not marker.is_file()
            or marker.is_symlink()
            or not dst_db.is_file()
            or dst_db.is_symlink()
            or dst_db.samefile(src_db)
        ):
            raise ValueError("No independent shadow snapshot to resume")
        meta = json.loads(marker.read_text(encoding="utf-8"))
        if (
            meta.get("source") != _source_id(src_db)
            or meta.get("shadow_inode") != dst_db.stat().st_ino
        ):
            raise ValueError("Shadow source identity mismatch")
        run_directory(dst, resume_run_key, resume=True)
        with closing(_read_only(src_db)) as live:
            if _evidence_digest(live, int(meta["last_rowid"])) != meta.get("evidence"):
                raise ValueError("Source evidence or privacy changed. Use a new shadow snapshot.")
        copied = meta.get("copied_meta", [])
    else:
        if dst.exists() and (not dst.is_dir() or any(dst.iterdir())):
            raise ValueError(
                "Shadow destination must be new or empty. Use --resume for an existing run."
            )
        dst.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
        temp = Path(tempfile.mkdtemp(prefix=".dream-shadow-", dir=dst.parent))
        try:
            db = temp / "hub.sqlite3"
            with closing(_read_only(src_db)) as live, closing(sqlite3.connect(db)) as copy:
                # Pin the WAL read snapshot so ongoing collection cannot repeatedly
                # restart a multi-gigabyte backup. Release it before integrity scans.
                live.execute("BEGIN")
                live.execute("SELECT rootpage FROM sqlite_schema LIMIT 1").fetchone()
                try:
                    live.backup(copy, pages=2048)
                finally:
                    live.rollback()
                if copy.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                    raise ValueError("Shadow database failed integrity check")
                last_rowid = int(
                    copy.execute("SELECT coalesce(max(rowid), 0) FROM raw_events").fetchone()[0]
                )
                fingerprint = _evidence_digest(copy, last_rowid)
            db.chmod(0o600)
            copied = []
            names = ["project_aliases.json", "entity_registry.json", "consolidation_state.json"]
            if include_runner_config:
                names.append("dream_config.json")
            for name in names:
                source = src / name
                if source.is_file() and not source.is_symlink():
                    shutil.copyfile(source, temp / name)
                    (temp / name).chmod(0o600)
                    copied.append(name)
            md = src / "markdown"
            if md.is_dir() and not md.is_symlink():
                shutil.copytree(md, temp / "before_markdown", ignore=_skip_links)
            blobs_dir = src / "blobs"
            if blobs_dir.is_dir() and not blobs_dir.is_symlink():
                shutil.copytree(blobs_dir, temp / "blobs", ignore=_skip_links)
                copied.append("blobs")
            mem_dir = src / "memory"
            if mem_dir.is_dir() and not mem_dir.is_symlink():
                shutil.copytree(mem_dir, temp / "memory", ignore=_skip_links)
                copied.append("memory")
            atomic_write_json(
                temp / _MARKER,
                {
                    "source": _source_id(src_db),
                    "shadow_inode": db.stat().st_ino,
                    "last_rowid": last_rowid,
                    "evidence": fingerprint,
                    "copied_meta": copied,
                },
                mode=0o600,
            )
            # Directory rename can only replace an empty directory. If another job
            # claimed this path between the checks, its files remain untouched.
            os.replace(temp, dst)
        finally:
            if temp.exists():
                shutil.rmtree(temp)

    return {
        "ok": True,
        "src_data_dir": str(src),
        "dst_data_dir": str(dst),
        "resumed": resume_run_key is not None,
        "db_bytes": dst_db.stat().st_size,
        "copied_meta": copied,
        "elapsed_s": round(time.monotonic() - started, 2),
    }


def read_checkpoint(path: Path, inputs: str, *, resume: bool) -> dict | None:
    if not resume or path.is_symlink() or not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            return None
        proof = obj.pop("_checkpoint", None)
        if proof != {"input": inputs, "output": digest(obj)} or obj.get("fallback"):
            return None
        return obj
    except (OSError, ValueError):
        return None


def write_checkpoint(path: Path, inputs: str, record: dict) -> None:
    payload = {key: value for key, value in record.items() if key != "_checkpoint"}
    payload["_checkpoint"] = {"input": inputs, "output": digest(payload)}
    atomic_write_json(path, payload, mode=0o600)


def aggregate_report(report: dict) -> dict:
    """Whitelist numeric results for a report that can be shown without owner content."""
    result = {
        k: report[k]
        for k in (
            "ok",
            "status",
            "mode",
            "clusters_count",
            "shards_count",
            "elapsed_s",
            "llm_calls",
            "reused_checkpoints",
            "replacement_scope",
        )
        if k in report
    }
    plan = report.get("plan") or {}
    if plan:
        result["plan"] = {
            k: plan[k]
            for k in (
                "mode",
                "preserve_manual",
                "preserved_manual_count",
                "episodes_eligible",
                "episodes_automation_triaged",
                "episodes_empty_skipped",
                "episodes_triaged_noise",
                "clusters_count",
                "shards_count",
                "outcomes",
                "replacement_scope",
                "planned_episodes",
            )
            if k in plan
        }
    for key in (
        "before",
        "after",
        "committed",
        "usage",
        "replaced",
        "shadow_clone",
        "wiki_v6_bundle",
    ):
        if key in report:
            result[key] = {
                name: value
                for name, value in report[key].items()
                if isinstance(value, (int, float))
            }
            if "episodes_by_status" in report[key]:
                result[key]["episodes_by_status"] = {
                    status: count
                    for status, count in report[key]["episodes_by_status"].items()
                    if status in {"pending_curation", "curated", "manual", "skipped_low_signal"}
                    and isinstance(count, int)
                }
    if "replaced" in report:
        result["replaced"]["decisions"] = {
            key: value
            for key, value in report["replaced"].get("decisions", {}).items()
            if isinstance(value, int)
        }
    return result
