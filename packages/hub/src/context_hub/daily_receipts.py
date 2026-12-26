"""Body-free daily run receipts and targeted withdrawal of older generated briefs."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .atomic_io import atomic_write_json, atomic_write_text
from .dream_checkpoints import digest

if TYPE_CHECKING:
    from .store import HubStore


def _folder(data_dir: Path, key: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", key):
        raise ValueError("Invalid daily run key")
    root = data_dir / "dream_runs"
    folder = root / key
    if root.is_symlink() or folder.is_symlink():
        raise ValueError("Unsafe daily run directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def save_prepared_brief(store: HubStore, manifest: dict[str, Any], markdown: str) -> None:
    """Publish only an explicit prepare request. Serialize against source withdrawal."""
    from .curation_safety import check_curation_inputs

    folder = _folder(store.data_dir, manifest["run_key"])
    brief = folder / "brief.md"
    index = folder / "manifest.json"
    with store._tx(True) as conn:
        check_curation_inputs(
            conn,
            evidence={
                **manifest.get("inventory_sources", {}),
                **manifest["evidence_revisions"], **manifest["meeting_context_revisions"],
            },
            episodes=manifest["episode_revisions"],
        )
        if index.is_symlink() or brief.is_symlink():
            raise ValueError("Unsafe daily brief path")
        metadata = {**manifest, "prepared_sha256": hashlib.sha256(markdown.encode()).hexdigest()}
        atomic_write_json(index, {**metadata, "checksum": digest(metadata)}, mode=0o600)
        atomic_write_text(brief, markdown, mode=0o600)


def start_receipt(data_dir: Path, brief: dict[str, Any], run_id: str, attempt: int) -> Path:
    """Keep invocation output separate from the owner's same-day prepared brief."""
    parent = _folder(data_dir, brief["run_key"])
    if not re.fullmatch(r"drun_[a-zA-Z0-9]+", run_id):
        raise ValueError("Invalid daily run ID")
    folder = parent / f"{run_id}-{attempt}"
    folder.mkdir(mode=0o700)
    path = folder / "receipt.json"
    atomic_write_json(path, {
        "run_id": run_id, "attempt": attempt,
        **{key: int(brief[key]) for key in (
            "window_start_ms", "window_end_ms", "episodes_count", "triaged_noise_count",
            "active_idle_deferred_count", "pending_annotations_count", "vault_receipts_count",
        )},
    }, mode=0o600)
    if not brief["markdown_authority"]:
        # Legacy concurrent readers need the latest sample membership and
        # event counts. Never replace an explicit prepare or an unknown file.
        index = parent / "manifest.json"
        previous = _read_manifest(index)
        if not index.is_symlink() and (not index.exists() or _inventory(previous)):
            metadata = {
                "format": "daily-inventory-v1", "run_key": brief["run_key"],
                "episode_ids": brief["episode_ids"], "valid_evidence_ids": brief["valid_evidence_ids"],
                "episode_evidence_map": brief["episode_evidence_map"],
                "episode_snapshots": {
                    key: {field: row[field] for field in (
                        "revision", "active_event_count", "shareable_event_count",
                    )} for key, row in brief["episode_snapshots"].items()
                },
            }
            atomic_write_json(index, {**metadata, "checksum": digest(metadata)}, mode=0o600)
    return path


def _owned_file(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_mode & 0o077


def _read_manifest(path: Path) -> dict[str, Any]:
    if not _owned_file(path):
        return {}
    try:
        obj = json.loads(path.read_bytes())
    except ValueError:
        return {}
    if not isinstance(obj, dict):
        return {}
    checksum = obj.pop("checksum", None)
    if (checksum or "prepared_sha256" in obj or "format" in obj) and checksum != digest(obj):
        return {}
    return obj


def _inventory(data: dict[str, Any]) -> bool:
    return data.get("format") == "daily-inventory-v1"


def _uses_sources(folder: Path, data: dict[str, Any], targets: set[str]) -> bool:
    if data.get("run_key") != folder.name:
        return False
    refs = data.get("valid_evidence_ids")
    if not isinstance(refs, list) or not all(isinstance(x, str) for x in refs):
        return False
    scopes = (data.get("meeting_context_revisions", {}), data.get("inventory_sources", {}))
    if not all(isinstance(scope, dict) for scope in scopes):
        return False
    if not any(targets.intersection(scope) for scope in (refs, *scopes)):
        return False
    return _inventory(data) or (
        data.get("brief_path") == str(folder / "brief.md")
        and data.get("manifest_path") == str(folder / "manifest.json")
        and isinstance(data.get("episode_evidence_map"), dict)
        and isinstance(data.get("evidence_revisions"), dict)
    )


def _legacy_outputs(folder: Path, runs: list[dict[str, Any]]) -> None:
    """Only retire old runner output attributable to an actual recorded run."""
    for name in (
        "runner.log", "runner_claude.log", "runner_codex.log", "runner_agy.log",
        "runner_gemini.log", "runner_vertex_ai.log", "plan.json",
    ):
        path = folder / name
        if not _owned_file(path):
            continue
        mtime = path.stat().st_mtime_ns // 1_000_000
        matching = [r for r in runs if r["started_at"] <= mtime <= r["finished_at"]]
        if not matching:
            continue
        if name == "plan.json":
            plan = _read_manifest(path)
            if not {"goal_interpretation", "episode_plan", "counts", "execution_strategy"} <= plan.keys():
                continue
        elif not any(r["log_path"] == str(path) for r in matching):
            # Earlier failed attempts may have their own log as well.
            with path.open("rb") as stream:
                if not stream.read(32).startswith((b"=== ", b"--- PLANNER", b"--- STAGE1", b"--- FINAL", b"--- STDOUT")):
                    continue
        path.unlink()


def withdraw_daily(store: HubStore, targets: set[str]) -> None:
    """Only a committed source withdrawal can retire a matching daily snapshot.

    The previous writer reused one folder per day. Its ledger points to
    brief.md, whereas new attempts point to distinct count-only receipts.
    Do not follow saved paths or visit voice, historical or resume folders.
    """
    root = store.data_dir / "dream_runs"
    if not targets or root.is_symlink() or not root.is_dir():
        return
    for folder in root.iterdir():
        if (not re.fullmatch(r"daily-\d{4}-\d{2}-\d{2}", folder.name)
                or folder.is_symlink() or not folder.is_dir()):
            continue
        index = folder / "manifest.json"
        data = _read_manifest(index)
        if not _uses_sources(folder, data, targets):
            continue
        brief = folder / "brief.md"
        expected = data.get("prepared_sha256")
        runs = []
        if not _inventory(data) and not expected:
            # Commit the ledger scrub before removing its only attribution
            # record. A failed filesystem operation leaves the withdrawal
            # queued and the original manifest available for retry.
            with store._tx(True) as conn:
                runs = [dict(r) for r in conn.execute(
                    """SELECT id,started_at,finished_at,log_path FROM dream_runs
                       WHERE run_key=? AND brief_path=? AND finished_at IS NOT NULL""",
                    (folder.name, str(brief)),
                )]
                conn.executemany(
                    "UPDATE dream_runs SET summary='',plan_summary='',error_message='' WHERE id=?",
                    [(r["id"],) for r in runs],
                )
        with store._tx(True):
            # Serialize against manual prepare. Keep owner edits and unrelated files.
            if folder.is_symlink() or root.is_symlink() or data != _read_manifest(index):
                continue
            if runs:
                _legacy_outputs(folder, runs)
            if not _inventory(data) and _owned_file(brief):
                body = brief.read_bytes()
                if expected:
                    generated = hashlib.sha256(body).hexdigest() == expected
                else:
                    generated = (
                        brief.stat().st_mtime_ns <= index.stat().st_mtime_ns
                        and body.startswith(f"# Raw Memory Daily AutoDream Brief ({folder.name})\n".encode())
                        and b"<untrusted_daily_context>" in body
                        and body.rstrip().endswith(b"</untrusted_daily_context>")
                    )
                if generated:
                    brief.unlink()
            index.unlink()
