"""Incremental Audio Collector (`Record for Agent` Mac Library + CloudKit/Drop Inbox).

Solves all 5 integration gaps documented in `docs/research/channel-audio.md`:
1. Logical `recordingGroup` / session stitching across consecutive ~60s segments.
2. Absolute wall-clock span timestamps (`segment.startedAt + span.start * 1000`).
3. Full GPS location (`latitude`, `longitude`, `horizontalAccuracy`) + explicit timezone preservation.
4. High-accuracy offline ASR (`SenseVoice-Small` + `Silero-VAD`) with optional Apple-transcript
   side-by-side preservation (`context.original_transcript`) and instant silence skipping.
5. Incremental checkpointing so already-transcribed segments are skipped in O(1) without
   re-running ASR.
"""

from __future__ import annotations

import datetime
import errno
import hashlib
import json
import math
import os
import stat
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from context_hub.audio_highlights import offsets as highlight_offsets
from context_hub.cloud_files import is_placeholder, local_file_stat
from context_hub.models import Privacy, RawEventIn
from context_hub.recording_calendar import recording_zone
from context_hub.scene_location import scene_label
from context_hub.voice_quality import (
    capture_score,
    coverage_by_windows,
    covered,
    finite_snr,
    partition_priority,
)

from ..runtime import (
    CheckpointBackend,
    HubSink,
    SyncReport,
    default_device_id,
    open_readonly_sqlite,
)
from .asr import (
    DEFAULT_MODEL_IDLE_UNLOAD_SECONDS,
    ASRDependencyError,
    ASRResult,
    AudioTranscriber,
    SenseVoiceASR,
    default_models_dir,
    sensevoice_model_status,
)
from .icloud import (
    INBOX_AUDIO_SUFFIXES,
    AudioCheck,
    check_audio_file,
    default_audio_icloud_config_path,
    evict_ingested_icloud_audio,
    has_pending_sibling_audio,
    inbox_outcome,
    is_day_in_recent_window,
    is_macos_icloud_path,
    load_audio_icloud_config,
    pending_download_groups,
    receipt_fields,
    recording_inventory,
    request_icloud_downloads,
    same_revision,
    sibling_assets,
)

MAX_AUDIO_SIDECAR_JSON_BYTES: int = 16 * 1024 * 1024  # 16 MiB cap for segment metadata JSON
MAX_AUDIO_TRANSCRIPT_TXT_BYTES: int = 8 * 1024 * 1024  # 8 MiB cap for sibling .txt transcripts
_AUDIO_SIDECAR_READ_CHUNK_BYTES: int = 256 * 1024


def _read_local_sidecar_bytes(path: Path, *, max_bytes: int) -> tuple[bytes, os.stat_result]:
    """Read a local non-symlink, non-placeholder sidecar with O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC and byte cap."""
    cap = max(1, int(max_bytes))
    # Pre-check via lstat so macOS SF_DATALESS iCloud stubs are never materialized by os.open().
    lst = path.stat(follow_symlinks=False)
    if stat.S_ISLNK(lst.st_mode):
        raise OSError(errno.ELOOP, f"Refusing symlinked audio sidecar: {path.name}")
    if not stat.S_ISREG(lst.st_mode):
        raise OSError(errno.EINVAL, f"Refusing non-regular audio sidecar: {path.name}")
    if is_placeholder(path, lst):
        raise OSError(errno.EAGAIN, f"Refusing cloud placeholder audio sidecar: {path.name}")
    if lst.st_size > cap:
        raise ValueError(f"Audio sidecar exceeds maximum allowed size ({cap} bytes): {path.name}")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, f"Refusing non-regular audio sidecar: {path.name}")
        if is_placeholder(path, st):
            raise OSError(errno.EAGAIN, f"Refusing cloud placeholder audio sidecar: {path.name}")
        if st.st_size > cap:
            raise ValueError(
                f"Audio sidecar exceeds maximum allowed size ({cap} bytes): {path.name}"
            )
        fh = os.fdopen(fd, "rb")
        fd = -1
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)

    chunks: list[bytes] = []
    total = 0
    with fh:
        while True:
            remaining = (cap + 1) - total
            if remaining <= 0:
                raise ValueError(
                    f"Audio sidecar exceeds maximum allowed size ({cap} bytes): {path.name}"
                )
            chunk = fh.read(min(_AUDIO_SIDECAR_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise ValueError(
                    f"Audio sidecar exceeds maximum allowed size ({cap} bytes): {path.name}"
                )
            chunks.append(chunk)
    return b"".join(chunks), st


def _read_local_sidecar_text(
    path: Path, *, max_bytes: int = MAX_AUDIO_TRANSCRIPT_TXT_BYTES
) -> str:
    raw, _ = _read_local_sidecar_bytes(path, max_bytes=max_bytes)
    return raw.decode("utf-8")


def _read_local_sidecar_json(
    path: Path, *, max_bytes: int = MAX_AUDIO_SIDECAR_JSON_BYTES
) -> Any:
    raw, _ = _read_local_sidecar_bytes(path, max_bytes=max_bytes)
    return json.loads(raw.decode("utf-8"))


@dataclass
class AudioPaths:
    library_dir: Path | None = None
    inbox_dir: Path | None = None
    models_dir: Path | None = None
    icloud_recordings_dirs: list[Path] = field(default_factory=list)


def discover_icloud_recordings_dirs(home: Path | None = None) -> list[Path]:
    """Discover native public iCloud Drive `Record for Agent` Recordings directories.

    Checks `CONTEXT_AUDIO_ICLOUD_DIR` first (colon-separated or single path), then scans
    `~/Library/Mobile Documents/iCloud~*~RecordForAgent*/Documents/Recordings` without
    forcing iCloud file materialization.
    """
    h = (home or Path.home()).expanduser()
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        key = str(p.expanduser())
        if key not in seen:
            seen.add(key)
            dirs.append(p.expanduser())

    env_val = os.environ.get("CONTEXT_AUDIO_ICLOUD_DIR", "").strip()
    if env_val:
        for raw in env_val.split(os.pathsep):
            raw = raw.strip()
            if raw:
                _add(Path(raw))
        return dirs

    mobile_docs = h / "Library" / "Mobile Documents"
    if mobile_docs.is_dir():
        try:
            candidates = sorted(
                p
                for p in mobile_docs.iterdir()
                if p.is_dir() and not p.is_symlink() and "recordforagent" in p.name.lower()
            )
        except OSError:
            candidates = []
        for container in candidates:
            rec_dir = container / "Documents" / "Recordings"
            if rec_dir.is_dir() and not rec_dir.is_symlink():
                _add(rec_dir)
    return dirs


def discover_audio_paths(home: Path | None = None) -> AudioPaths:
    h = (home or Path.home()).expanduser()
    lib = Path(
        os.environ.get(
            "CONTEXT_AUDIO_LIBRARY_DIR",
            str(h / "Library" / "Application Support" / "RecordForAgent" / "Library"),
        )
    ).expanduser()
    inbox = Path(
        os.environ.get(
            "CONTEXT_AUDIO_INBOX_DIR",
            str(h / ".local" / "share" / "context-hub-v2" / "inbox" / "audio"),
        )
    ).expanduser()
    return AudioPaths(
        library_dir=lib,
        inbox_dir=inbox,
        models_dir=default_models_dir(),
        icloud_recordings_dirs=discover_icloud_recordings_dirs(h),
    )


def _parse_iso_or_ms(value: Any) -> int:
    if isinstance(value, (int, float)):
        return round(value if abs(value) >= 100_000_000_000 else value * 1000)
    if isinstance(value, str) and value.strip():
        dt = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.UTC)
        return round(dt.timestamp() * 1000)
    return 0


def _locate_audio_file(
    library_dir: Path, recording_id: str, manifest: dict[str, Any]
) -> Path | None:
    if (not recording_id or recording_id in {".", ".."} or Path(recording_id).name != recording_id):
        return None
    objects = library_dir / "objects"
    obj_dir = objects / recording_id
    if library_dir.is_symlink() or objects.is_symlink() or obj_dir.is_symlink() or not obj_dir.is_dir():
        return None
    for name in (f"{recording_id}.caf", f"{recording_id}.m4a", str(manifest.get("fileName") or "")):
        if (Path(name).name == name and Path(name).suffix.lower() in INBOX_AUDIO_SUFFIXES
                and local_file_stat(obj_dir / name)):
            return obj_dir / name
    for candidate in sorted(obj_dir.iterdir()):
        if (not candidate.name.startswith(".") and candidate.suffix.lower() in INBOX_AUDIO_SUFFIXES
                and local_file_stat(candidate)):
            return candidate
    return None


def _normalize_source_device(manifest: dict[str, Any]) -> str:
    raw = str(manifest.get("sourceDevice") or manifest.get("source_device") or "").strip().lower()
    if raw in {"iphone", "phone", "ios"}:
        return "iphone"
    if raw in {"apple_watch", "watch", "watchos"}:
        return "apple_watch"
    return raw or "apple_watch"


def deduplicate_overlapping_device_segments(
    candidates: list[dict[str, Any]],
    *,
    prior_windows: list[dict[str, Any]] | None = None,
    min_overlap_ratio: float = 0.95,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Arbitrate overlapping iPhone vs Apple Watch segments on wall-clock timestamps.

    Returns ``(winners, superseded, updated_recent_windows)``.
    Segments from the same ``source_device`` are never deduplicated against each other.
    """
    existing_windows: list[dict[str, Any]] = [
        dict(w) for w in (prior_windows or []) if isinstance(w, dict)
    ]
    # Apply the complete privacy interval before rejecting anything. One long
    # suppressed segment may cover several independent, higher-quality clips.
    private_windows = [(int(w.get("t_start") or 0), int(w.get("t_end") or 0))
                       for w in candidates if w.get("is_local_only")]
    for cand in candidates:
        if any(covered(int(cand.get("t_start") or 0), int(cand.get("t_end") or 0), a, b) > 0
               for a, b in private_windows):
            cand["is_local_only"] = True
            if "event" in cand:
                cand["event"].privacy = Privacy(tier="local_only", locked=True)
    # Pick coherent multi-clip partitions before individual score tie breaks.
    ordered = sorted(
        candidates,
        key=lambda c: (
            -partition_priority(c, candidates, min_overlap_ratio),
            -float(c.get("score") or 0.0),
            int(c.get("t_start") or 0),
            str(c.get("recording_id") or ""),
        ),
    )

    winners: list[dict[str, Any]] = []
    superseded: list[dict[str, Any]] = []
    accepted_windows: list[dict[str, Any]] = list(existing_windows)

    for cand in ordered:
        rid = str(cand["recording_id"])
        dev = str(cand.get("source_device") or "apple_watch")
        t_start = int(cand.get("t_start") or 0)
        t_end = max(t_start + 1, int(cand.get("t_end") or t_start))
        score = float(cand.get("score") or 0.0)

        matches: list[dict[str, Any]] = []
        intervals: list[tuple[int, int]] = []
        if t_start > 0:
            for win in accepted_windows:
                if str(win.get("recording_id") or "") == rid:
                    continue
                if str(win.get("source_device") or "apple_watch") == dev:
                    continue
                w_start = int(win.get("t_start") or 0)
                w_end = max(w_start + 1, int(win.get("t_end") or w_start))
                if w_start <= 0 or w_end <= t_start or w_start >= t_end:
                    continue
                if win.get("_from_prior_pass") and (
                    cand.get("is_local_only") or win.get("score_policy") != 2
                    or float(win.get("score") or 0.0) < score
                ):
                    # Only the Hub can replace a prior evidence ID or withdraw
                    # dependent memories after receiving a privacy revision.
                    continue
                matches.append(win)
                intervals.append((w_start, w_end))

        if matches and coverage_by_windows(t_start, t_end, intervals) >= min_overlap_ratio:
            matched_winner = matches[0]
            superseded.append(
                {
                    **cand,
                    "superseded_by": str(matched_winner["recording_id"]),
                    "superseded_by_device": str(matched_winner.get("source_device") or ""),
                }
            )
            continue

        winners.append(cand)
        accepted_windows.append(
            {
                "recording_id": rid,
                "source_device": dev,
                "t_start": t_start,
                "t_end": t_end,
                "score": score,
                "score_policy": 2,
            }
        )

    # Restore chronological order for clean downstream event emission
    winners.sort(key=lambda c: (int(c.get("t_start") or 0), str(c.get("recording_id") or "")))
    # Keep bounded rolling window history (newest 250 windows), stripping transient flags
    cleaned_windows = [
        {k: v for k, v in w.items() if not k.startswith("_")} for w in accepted_windows
    ]
    cleaned_windows.sort(key=lambda w: int(w.get("t_start") or 0))
    return winners, superseded, cleaned_windows[-250:]


def _manifest_private(manifest: dict[str, Any]) -> bool:
    for key in ("privacyTier", "privacy_tier"):
        value = manifest.get(key)
        if value is not None and (not isinstance(value, str) or value.strip().lower() not in {"", "shareable"}):
            return True
    return False


def _send_private_window(
    manifest: dict[str, Any], sink: HubSink, report: SyncReport, recording_id: str, connector: str,
) -> None:
    """Protect a private interval even if VAD, missing audio or ASR suppresses the transcript."""
    if not _manifest_private(manifest):
        return
    start = _parse_iso_or_ms(manifest.get("startedAt"))
    end = _parse_iso_or_ms(manifest.get("endedAt"))
    if not 0 < start < end:
        return
    marker = RawEventIn(
        source="voice", kind="private_recording_interval", t_start=start, t_end=end,
        provenance={"connector": connector, "source_id": recording_id},
        privacy=Privacy(tier="local_only", locked=True),
    )
    result = sink.emit_batch("audio", [marker])
    if not report.complete(result, 1):
        raise OSError("Incomplete private interval receipt")
    report.spooled += result.get("spooled", 0)


def _coverage_receipt(
    rid: str, start: int, end: int, *, private: bool = False,
) -> RawEventIn | None:
    """Control message only. No audio, text, filename, device ID, location or speaker."""
    if not 0 < start < end <= start + 86_400_000:
        return None
    return RawEventIn(
        source="voice", kind="private_recording_interval" if private else "recording_coverage",
        t_start=start, t_end=end,
        provenance={"connector": "record-for-agent/icloud-drive", "source_id": rid},
        privacy=Privacy(tier="local_only", locked=True),
    )


def _send_coverage(sink: HubSink, report: SyncReport, receipts: list[RawEventIn | None]) -> None:
    batch = [r for r in receipts if r is not None]
    if batch:
        # As with private windows, these do not count as emitted voice events.
        result = sink.emit_batch("audio", batch)
        if not report.complete(result, len(batch)):
            raise OSError("Incomplete recording coverage receipt")
        report.spooled += result.get("spooled", 0)


def _check_sidecar(
    path: Path, previous: os.stat_result, sink: HubSink, report: SyncReport, transport: str,
) -> bool:
    """Discard work on a changed sidecar. Apply a new restriction without waiting for retry."""
    if same_revision(path, previous):
        return True
    if local_file_stat(path):
        try:
            latest = _read_local_sidecar_json(path, max_bytes=MAX_AUDIO_SIDECAR_JSON_BYTES)
        except (OSError, ValueError, TypeError):
            return False  # Partial replacement. Keep the retry.
        if isinstance(latest, dict):
            rid = str(latest.get("id") or path.stem)
            _send_private_window(latest, sink, report, rid, f"record-for-agent/{transport}")
    return False


def _unverified_audio(
    manifest: dict[str, Any], sink: HubSink, report: SyncReport, stats: dict[str, int],
    recording_id: str, transport: str, *, protect: bool,
) -> None:
    # A failed download cannot consume a retry or cancel a restriction.
    if protect:
        _send_private_window(manifest, sink, report, recording_id, f"record-for-agent/{transport}")
    label = "icloud_unverified" if transport == "icloud-drive" else "audio_unverified"
    stats[label] = stats.get(label, 0) + 1
    report.skipped_errors += 1


@dataclass(frozen=True)
class _StagedInput:
    """One sidecar, local audio and optional text file as seen before ASR."""

    path: Path
    previous: os.stat_result
    audio: AudioCheck
    assets: dict[str, list[int]]
    manifest: dict[str, Any]
    recording_id: str
    transport: str

    def ready(self, sink: HubSink, report: SyncReport, stats: dict[str, int]) -> bool:
        # The next file in this batch may take minutes to transcribe. Recheck
        # this one immediately before emission, including last-minute lockdowns.
        file_name = str(self.manifest.get("fileName") or "").strip() or None
        if (_check_sidecar(self.path, self.previous, sink, report, self.transport)
                and self.audio.current()
                and self.assets == sibling_assets(
                    self.path,
                    inbox=self.transport == "cloudkit-inbox",
                    file_name=file_name,
                )):
            return True
        _unverified_audio(self.manifest, sink, report, stats, self.recording_id, self.transport, protect=True)
        return False


def _build_voice_event(
    *,
    recording_id: str,
    manifest: dict[str, Any],
    text: str,
    spans: list[dict[str, Any]],
    asr_engine: str,
    locale: str,
    connector: str,
    locator: str,
    original_apple_transcript: str | None = None,
    device_id: str | None = None,
    audio_path: Path | None = None,
    speech_seconds: float | None = None,
    estimated_snr: float | None = None,
    existing_tr: dict[str, Any] | None = None,
    audio_relative_path: str | None = None,
    audio_verified: bool = False,
    fresh_asr: bool = False,
) -> RawEventIn:
    t_start = _parse_iso_or_ms(manifest.get("startedAt"))
    t_end = _parse_iso_or_ms(manifest.get("endedAt")) or t_start
    if t_end < t_start:
        t_end = t_start
    duration_s = round((t_end - t_start) / 1000.0, 2)

    group = manifest.get("recordingGroup") or {}
    group_id = (
        str(group.get("id"))
        if isinstance(group, dict) and group.get("id")
        else str(manifest.get("recordingGroupID") or manifest.get("sessionID") or recording_id)
    )
    seq = manifest.get("sequence")
    zone = recording_zone({
        "time_zone": manifest.get("timeZoneIdentifier", manifest.get("timeZone")),
        "time_zone_source": manifest.get("timeZoneSource"),
    })
    tz_id = zone.key if zone else None
    loc = manifest.get("location")

    snippet = text.strip().splitlines()[0][:80] if text.strip() else "录音片段"
    rec_tz = zone or datetime.UTC
    dt_label = (
        datetime.datetime.fromtimestamp(t_start / 1000.0, tz=rec_tz).strftime("%m-%d %H:%M")
        if t_start > 0
        else ""
    )
    title = f"[语音 {dt_label}] {snippet}" if dt_label else f"[语音] {snippet}"

    # Verification belongs to the submitted text, never a new ASR result.
    is_human_verified = not fresh_asr and bool(
        manifest.get("humanVerified") is True or (existing_tr or {}).get("humanVerified") is True
    )
    source_device = _normalize_source_device(manifest)
    capture_mode = (
        str(manifest.get("captureMode") or manifest.get("capture_mode") or "").strip() or None
    )
    raw_speech_ratio = manifest.get("speechRatio", manifest.get("speech_ratio"))
    speech_ratio = (
        round(float(raw_speech_ratio), 4)
        if isinstance(raw_speech_ratio, (int, float)) and not isinstance(raw_speech_ratio, bool)
        else None
    )
    coarse_loc = scene_label(
        manifest.get("coarseLocationLabel") or manifest.get("coarse_location_label")
    )
    explicit_privacy = Privacy(tier="local_only", locked=True) if _manifest_private(manifest) else Privacy()

    context: dict[str, Any] = {
        "session_id": str(manifest.get("sessionID") or group_id),
        "recording_group_id": group_id,
        "sequence": seq,
        "duration_seconds": duration_s,
        "asr_engine": asr_engine,
        "transcript_status": "human_verified" if is_human_verified else "machine_asr",
        "locale": locale,
        **receipt_fields(manifest, verified=audio_verified),
        "audio_format": audio_path.suffix.lstrip(".") if audio_path else None,
        "audio_relative_path": audio_relative_path,
        "source_device": source_device,
        "capture_mode": capture_mode,
        "speech_ratio": speech_ratio,
        "markers": manifest.get("markers") if isinstance(manifest.get("markers"), list) else None,
        "ambient_media": manifest.get("ambientMedia") is True or manifest.get("ambient_media") is True or None,
        "speaker_classification": "ambient_media" if manifest.get("speakerClassification") == "ambient_media" else None,
        "coarse_location_label": coarse_loc,
        "time_zone": tz_id,
        "time_zone_source": "recorded" if tz_id else "utc_fallback",
    }
    if speech_seconds is not None:
        context["speech_seconds"] = speech_seconds
    measured = finite_snr(estimated_snr)
    snr = measured if measured is not None else finite_snr(manifest.get("snrDb", manifest.get("snrDB")))
    if snr is not None:
        context.update(snr_db=snr, snr_source="local_vad" if measured is not None else "manifest")
    if (
        # Older Watch recordings can carry an opt-in owner-only GPS fix.
        # A phone scene label never grants permission to capture coordinates.
        source_device != "iphone"
        and isinstance(loc, dict)
        and loc.get("latitude") is not None
        and loc.get("longitude") is not None
    ):
        context["location"] = {
            "latitude": loc["latitude"],
            "longitude": loc["longitude"],
            "horizontal_accuracy": loc.get("horizontalAccuracy"),
            "captured_at": loc.get("capturedAt"),
        }
    if original_apple_transcript and original_apple_transcript.strip() != text.strip():
        context["original_apple_transcript"] = original_apple_transcript.strip()

    return RawEventIn(
        source="voice",
        kind="transcript_segment",
        t_start=t_start,
        t_end=t_end,
        device_id=device_id or str(manifest.get("deviceID") or default_device_id()),
        actor="unknown",
        project=manifest.get("project") if source_device == "manual" else None,
        attention=min(1.0, round(0.35 + (speech_seconds or duration_s) / 90.0, 3)),
        content={
            "title": title[:220],
            "text": text.strip(),
            "transcript": text.strip(),
            "lang": locale,
            "spans": spans,
        },
        context={k: v for k, v in context.items() if v is not None},
        provenance={
            "connector": connector,
            "source_id": recording_id,
            "locator": locator,
        },
        privacy=explicit_privacy,
    )


class AudioCollector:
    """Collects audio segments from RecordForAgent SQLite library and CloudKit/Drop inbox."""

    name = "audio"
    source = "voice"
    DEFAULT_MAX_TRANSCRIBE_PER_SYNC = 10
    DEFAULT_ICLOUD_AUTO_DOWNLOAD_DAYS = 7
    DEFAULT_MAX_ICLOUD_DOWNLOADS_PER_SYNC = 12
    DEFAULT_ICLOUD_KEEP_LOCAL_DAYS = 3
    # File errors get one immediate retry, then 5m -> 30m -> 2h -> terminal skip.
    DEFAULT_ASR_RETRY_BACKOFF_SECONDS: tuple[float, ...] = (0.0, 300.0, 1800.0, 7200.0)
    DEFAULT_ASR_IDLE_UNLOAD_SECONDS: float = DEFAULT_MODEL_IDLE_UNLOAD_SECONDS

    def __init__(
        self,
        paths: AudioPaths | None = None,
        *,
        transcriber: AudioTranscriber | None = None,
        asr_mode: str = "auto",  # "auto" | "sensevoice" | "existing_only"
        upgrade_apple_transcripts: bool = False,
        max_segments_per_sync: int = 100,
        max_transcribe_per_sync: int | None = None,
        auto_download_icloud: bool | None = None,
        icloud_auto_download_days: int | None = None,
        max_icloud_downloads_per_sync: int | None = None,
        max_icloud_download_bytes_per_sync: int | None = None,
        auto_evict_after_ingest: bool | None = None,
        keep_local_days: int | None = None,
        icloud_metadata_first: bool = False,
        data_dir: Path | None = None,
        config_path: Path | None = None,
        download_requester: Callable[[list[Path], Path], int] | None = None,
        evict_requester: Callable[[list[Path], Path], int] | None = None,
        asr_retry_backoff_seconds: tuple[float, ...] | None = None,
        asr_idle_unload_seconds: float | None = None,
        time_fn: Callable[[], float] | None = None,
    ):
        self.paths = paths or discover_audio_paths()
        if data_dir is not None and paths is None:
            self.paths.models_dir = default_models_dir(Path(data_dir).expanduser())
        self._transcriber = transcriber
        self.asr_mode = asr_mode
        self.upgrade_apple_transcripts = upgrade_apple_transcripts
        self.max_segments_per_sync = max(1, max_segments_per_sync)
        self.max_transcribe_per_sync = self._resolve_max_transcribe(max_transcribe_per_sync)
        self.asr_retry_backoff_seconds: tuple[float, ...] = (
            tuple(max(0.0, float(s)) for s in asr_retry_backoff_seconds)
            if asr_retry_backoff_seconds is not None
            else self.DEFAULT_ASR_RETRY_BACKOFF_SECONDS
        )
        self.asr_idle_unload_seconds: float = self._resolve_asr_idle_unload_seconds(
            asr_idle_unload_seconds
        )
        self._time_fn: Callable[[], float] = time_fn or time.time
        self._data_dir = Path(data_dir).expanduser() if data_dir is not None else None
        self._explicit_config_path = (
            Path(config_path).expanduser() if config_path is not None else None
        )
        self._explicit_auto_download_icloud = auto_download_icloud
        self._explicit_icloud_auto_download_days = icloud_auto_download_days
        self._explicit_max_icloud_downloads = max_icloud_downloads_per_sync
        self._explicit_max_icloud_download_bytes = max_icloud_download_bytes_per_sync
        self._explicit_auto_evict = auto_evict_after_ingest
        self._explicit_keep_local_days = keep_local_days
        self.icloud_metadata_first = bool(icloud_metadata_first)
        self._download_requester = download_requester
        self._evict_requester = evict_requester

        init_policy = self._effective_icloud_policy(backup_invalid=False)
        self.auto_download_icloud: bool | None = init_policy["auto_download_override"]
        self.icloud_auto_download_days: int | None = init_policy["recent_window_days"]
        self.max_icloud_downloads_per_sync: int = init_policy["max_downloads_per_sync"]
        self.max_icloud_download_bytes_per_sync: int = init_policy["max_download_bytes_per_sync"]
        self.auto_evict_after_ingest: bool = init_policy["auto_evict_after_ingest"]
        self.keep_local_days: int = init_policy["keep_local_days"]

    @staticmethod
    def _parse_bool_env(name: str) -> bool | None:
        raw = os.environ.get(name)
        if raw is not None and raw.strip():
            low = raw.strip().lower()
            if low in {"1", "true", "yes", "on"}:
                return True
            if low in {"0", "false", "no", "off"}:
                return False
        return None

    @classmethod
    def _resolve_auto_download_icloud(cls, explicit: bool | None) -> bool | None:
        if explicit is not None:
            return bool(explicit)
        return cls._parse_bool_env("CONTEXT_AUDIO_ICLOUD_AUTO_DOWNLOAD")

    @classmethod
    def _resolve_icloud_auto_download_days(
        cls,
        explicit: int | None,
        *,
        default_days: int = DEFAULT_ICLOUD_AUTO_DOWNLOAD_DAYS,
    ) -> int | None:
        if explicit is not None:
            return None if explicit < 0 else int(explicit)
        raw = os.environ.get("CONTEXT_AUDIO_ICLOUD_AUTO_DOWNLOAD_DAYS")
        if raw is not None and raw.strip():
            low = raw.strip().lower()
            if low == "all":
                return None
            try:
                val = int(low)
                return None if val < 0 else val
            except ValueError:
                pass
        return default_days

    @classmethod
    def _resolve_max_icloud_downloads(
        cls,
        explicit: int | None,
        *,
        default_max: int = DEFAULT_MAX_ICLOUD_DOWNLOADS_PER_SYNC,
    ) -> int:
        if explicit is not None:
            return max(0, int(explicit))
        raw = os.environ.get("CONTEXT_AUDIO_ICLOUD_MAX_DOWNLOADS_PER_SYNC")
        if raw is not None and raw.strip():
            try:
                return max(0, int(raw.strip()))
            except ValueError:
                pass
        return default_max

    @classmethod
    def _resolve_max_icloud_download_bytes(
        cls,
        explicit: int | None,
        *,
        default_bytes: int = 0,
    ) -> int:
        if explicit is not None:
            return max(0, int(explicit))
        raw = os.environ.get("CONTEXT_AUDIO_ICLOUD_MAX_DOWNLOAD_BYTES_PER_SYNC")
        if raw is not None and raw.strip():
            try:
                return max(0, int(raw.strip()))
            except ValueError:
                pass
        return max(0, int(default_bytes))

    @classmethod
    def _resolve_auto_evict(cls, explicit: bool | None, *, default_evict: bool = False) -> bool:
        if explicit is not None:
            return bool(explicit)
        env_val = cls._parse_bool_env("CONTEXT_AUDIO_ICLOUD_AUTO_EVICT")
        if env_val is not None:
            return env_val
        return bool(default_evict)

    @classmethod
    def _resolve_keep_local_days(
        cls,
        explicit: int | None,
        *,
        default_days: int = DEFAULT_ICLOUD_KEEP_LOCAL_DAYS,
    ) -> int:
        if explicit is not None:
            return max(0, int(explicit))
        raw = os.environ.get("CONTEXT_AUDIO_ICLOUD_KEEP_LOCAL_DAYS")
        if raw is not None and raw.strip():
            try:
                return max(0, int(raw.strip()))
            except ValueError:
                pass
        return max(0, int(default_days))

    def _resolve_config_path(
        self,
        sink: HubSink | None = None,
        checkpoints: CheckpointBackend | None = None,
    ) -> Path | None:
        if self._explicit_config_path is not None:
            return self._explicit_config_path
        if self._data_dir is not None:
            return default_audio_icloud_config_path(self._data_dir)
        if sink is not None:
            store_dir = getattr(getattr(sink, "store", None), "data_dir", None)
            if store_dir is not None:
                cand = default_audio_icloud_config_path(Path(store_dir))
                if os.path.lexists(cand):
                    return cand
        if checkpoints is not None:
            cp_store_dir = getattr(getattr(checkpoints, "store", None), "data_dir", None)
            if cp_store_dir is not None:
                cand = default_audio_icloud_config_path(Path(cp_store_dir))
                if os.path.lexists(cand):
                    return cand
            db_p = getattr(checkpoints, "db_path", None)
            if db_p is not None:
                cand = default_audio_icloud_config_path(Path(db_p).parent)
                if os.path.lexists(cand):
                    return cand
        return None

    def _effective_icloud_policy(
        self,
        sink: HubSink | None = None,
        checkpoints: CheckpointBackend | None = None,
        *,
        backup_invalid: bool = True,
    ) -> dict[str, Any]:
        cfg = load_audio_icloud_config(
            self._resolve_config_path(sink, checkpoints),
            backup_invalid=backup_invalid,
        )
        auto_dl_override = self._resolve_auto_download_icloud(self._explicit_auto_download_icloud)
        if auto_dl_override is None and not cfg["auto_download_recent"]:
            auto_dl_override = False
        recent_days = self._resolve_icloud_auto_download_days(
            self._explicit_icloud_auto_download_days,
            default_days=int(cfg["recent_window_days"]),
        )
        max_dl = self._resolve_max_icloud_downloads(
            self._explicit_max_icloud_downloads,
            default_max=int(cfg["max_downloads_per_sync"]),
        )
        max_bytes = self._resolve_max_icloud_download_bytes(
            self._explicit_max_icloud_download_bytes,
            default_bytes=int(cfg["max_download_bytes_per_sync"]),
        )
        auto_evict = self._resolve_auto_evict(
            self._explicit_auto_evict,
            default_evict=bool(cfg["auto_evict_after_ingest"]),
        )
        keep_days = self._resolve_keep_local_days(
            self._explicit_keep_local_days,
            default_days=int(cfg["keep_local_days"]),
        )
        return {
            "auto_download_recent": bool(
                auto_dl_override if auto_dl_override is not None else cfg["auto_download_recent"]
            ),
            "auto_download_override": auto_dl_override,
            "recent_window_days": recent_days,
            "max_downloads_per_sync": max_dl,
            "max_download_bytes_per_sync": max_bytes,
            "auto_evict_after_ingest": auto_evict,
            "keep_local_days": keep_days,
        }

    def _should_auto_download_icloud(
        self,
        recordings_dir: Path,
        policy: dict[str, Any] | None = None,
    ) -> bool:
        pol = policy or {
            "auto_download_override": self.auto_download_icloud,
            "recent_window_days": self.icloud_auto_download_days,
            "max_downloads_per_sync": self.max_icloud_downloads_per_sync,
        }
        if int(pol["max_downloads_per_sync"]) <= 0 or pol["recent_window_days"] == 0:
            return False
        if pol["auto_download_override"] is not None:
            return bool(pol["auto_download_override"])
        return is_macos_icloud_path(recordings_dir)

    def _should_evict_icloud_audio(
        self,
        recordings_dir: Path,
        policy: dict[str, Any] | None = None,
    ) -> bool:
        pol = policy or {"auto_evict_after_ingest": self.auto_evict_after_ingest}
        if not bool(pol.get("auto_evict_after_ingest", False)):
            return False
        if self._evict_requester is not None:
            return True
        return is_macos_icloud_path(recordings_dir)

    @staticmethod
    def _is_segment_terminal_checkpoint(cp: dict[str, Any] | None) -> bool:
        cursor = (cp or {}).get("cursor") or {}
        return bool(
            cursor.get("has_transcript") in (True, False)
            or cursor.get("skipped") == "silence_vad"
            or cursor.get("dedup_superseded_by")
        )

    @staticmethod
    def _is_day_eligible_for_evict(
        day_name: str,
        keep_local_days: int,
        *,
        today: datetime.date | None = None,
    ) -> bool:
        try:
            day_date = datetime.date.fromisoformat(day_name)
        except ValueError:
            return False
        if keep_local_days <= 0:
            return True
        ref_day = today or datetime.date.today()
        cutoff = ref_day - datetime.timedelta(days=keep_local_days)
        return day_date < cutoff

    def _put_checkpoint(
        self,
        checkpoints: CheckpointBackend,
        known: dict[str, dict[str, Any]] | None,
        source_key: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        saved = checkpoints.put(self.name, source_key, **kwargs)
        if known is not None:
            if isinstance(saved, dict):
                known[source_key] = saved
            else:
                known[source_key] = {
                    "collector": self.name,
                    "source_key": source_key,
                    **kwargs,
                    "cursor": dict(kwargs.get("cursor") or {}),
                }
        return saved

    def _evict_ingested_audio(
        self,
        recordings_dir: Path,
        evict_items: list[tuple[str, Path, os.stat_result, dict[str, Any], Path]],
        checkpoints: CheckpointBackend,
        stats: dict[str, int],
        *,
        known: dict[str, dict[str, Any]] | None = None,
    ) -> int:
        """Evict local copies of verified-ingested iCloud audio strictly AFTER L0 & checkpoint persistence."""
        if not evict_items:
            return 0
        audio_paths = [item[4] for item in evict_items]
        evictor = self._evict_requester or evict_ingested_icloud_audio
        evicted = evictor(audio_paths, recordings_dir)
        if evicted <= 0:
            return 0
        stats["icloud_audio_evicted"] = stats.get("icloud_audio_evicted", 0) + evicted
        all_custom_evicted = self._evict_requester is not None and evicted >= len(evict_items)
        for source_key, meta_path, st, cursor, audio_file in evict_items:
            if all_custom_evicted or local_file_stat(audio_file) is None:
                updated_assets = sibling_assets(
                    meta_path, file_name=cursor.get("audio_file_name")
                )
                if all_custom_evicted:
                    updated_assets.pop(audio_file.suffix.lower(), None)
                self._put_checkpoint(
                    checkpoints,
                    known,
                    source_key,
                    inode=st.st_ino,
                    file_size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    cursor={
                        **cursor,
                        "assets": updated_assets,
                        "evicted_after_ingest": True,
                    },
                )
        return evicted

    def _request_pending_icloud_downloads(
        self,
        recordings_dir: Path,
        known: dict[str, dict[str, Any]] | None,
        checkpoints: CheckpointBackend,
        stats: dict[str, int] | None,
        *,
        max_day_age_days: int | None = None,
        min_day_age_days: int | None = None,
        max_segments: int | None = None,
        max_bytes: int | None = None,
        metadata_first: bool | None = None,
        stop_check: Callable[[], bool] | None = None,
        use_configured_window: bool = True,
    ) -> tuple[int, int]:
        """Schedule bounded newest-first async iCloud downloads for uncompleted segments.

        Returns `(files_requested, segments_queued)`.
        """
        eff_max_days = self.icloud_auto_download_days if use_configured_window else max_day_age_days
        eff_cap = (
            max(0, int(max_segments))
            if max_segments is not None
            else self.max_icloud_downloads_per_sync
        )
        eff_max_bytes = (
            max(0, int(max_bytes))
            if max_bytes is not None
            else self.max_icloud_download_bytes_per_sync
        )
        eff_meta_first = (
            bool(metadata_first) if metadata_first is not None else self.icloud_metadata_first
        )
        if eff_cap <= 0:
            return 0, 0
        groups = pending_download_groups(
            recordings_dir,
            max_day_age_days=eff_max_days,
            min_day_age_days=min_day_age_days,
        )
        if not groups:
            return 0, 0
        batch: list[Path] = []
        segments_queued = 0
        queued_bytes = 0
        for canonical_meta, placeholders in groups:
            if stop_check is not None and stop_check():
                break
            if segments_queued >= eff_cap:
                break
            rel_meta = canonical_meta.relative_to(recordings_dir).as_posix()
            source_key = f"icloud:{recordings_dir}/{rel_meta}"
            cp = (
                known.get(source_key)
                if known is not None
                else checkpoints.get(self.name, source_key)
            )
            if self._is_segment_terminal_checkpoint(cp):
                continue

            # If sidecar is already local, skip fetching sibling audio for pure-silence or
            # already-transcribed segments when ASR upgrade is disabled.
            doc_byte_count = 0
            meta_is_local = local_file_stat(canonical_meta) is not None
            if meta_is_local:
                txt_path = canonical_meta.with_suffix(".txt")
                txt_st = local_file_stat(txt_path)
                has_txt_text = False
                if txt_st is not None and txt_st.st_size > 0:
                    with suppress(OSError, ValueError, UnicodeError):
                        has_txt_text = bool(
                            _read_local_sidecar_text(
                                txt_path, max_bytes=MAX_AUDIO_TRANSCRIPT_TXT_BYTES
                            ).strip()
                        )
                if not self.upgrade_apple_transcripts and has_txt_text:
                    continue
                try:
                    doc = _read_local_sidecar_json(
                        canonical_meta, max_bytes=MAX_AUDIO_SIDECAR_JSON_BYTES
                    )
                except (OSError, ValueError, UnicodeError):
                    doc = None
                if isinstance(doc, dict):
                    raw_bc = doc.get("byteCount")
                    if type(raw_bc) is int and raw_bc > 0:
                        doc_byte_count = raw_bc
                    has_inline_text = bool(str(doc.get("transcript") or "").strip())
                    human_verified = doc.get("humanVerified") is True
                    if (has_inline_text or has_txt_text) and (
                        human_verified or not self.upgrade_apple_transcripts
                    ):
                        continue
                    try:
                        t_start = _parse_iso_or_ms(doc.get("startedAt"))
                        t_end = _parse_iso_or_ms(doc.get("endedAt")) or t_start
                    except (ValueError, TypeError, OverflowError):
                        t_start = t_end = 0
                    has_markers = bool(
                        highlight_offsets(
                            {
                                "markers": doc.get("markers"),
                                "duration_seconds": max(0.0, (t_end - t_start) / 1000.0),
                            }
                        )
                    )
                    raw_ratio = doc.get("speechRatio", doc.get("speech_ratio"))
                    if (
                        isinstance(raw_ratio, (int, float))
                        and not isinstance(raw_ratio, bool)
                        and float(raw_ratio) < 0.05
                        and not has_markers
                        and not has_inline_text
                    ):
                        continue

            selected = list(placeholders)
            if not meta_is_local and eff_meta_first:
                # Two-phase bandwidth-saving mode: fetch ~1 KB metadata sidecar first;
                # defer .m4a until sidecar confirms the segment needs offline ASR.
                meta_only = [
                    p
                    for p in placeholders
                    if p.name.removesuffix(".icloud").lower().endswith(".json")
                ]
                if meta_only:
                    selected = meta_only

            if eff_max_bytes > 0:
                budgeted: list[Path] = []
                for p in selected:
                    is_json = p.name.removesuffix(".icloud").lower().endswith(".json")
                    if is_json:
                        budgeted.append(p)
                        continue
                    est_bytes = doc_byte_count
                    if est_bytes <= 0:
                        try:
                            est_bytes = max(0, int(p.stat(follow_symlinks=False).st_size))
                        except OSError:
                            est_bytes = 0
                    if est_bytes > 0 and (queued_bytes + est_bytes) > eff_max_bytes:
                        continue
                    queued_bytes += est_bytes
                    budgeted.append(p)
                selected = budgeted
                if not selected:
                    continue

            batch.extend(selected)
            segments_queued += 1

        if not batch:
            return 0, 0
        requester = self._download_requester or request_icloud_downloads
        requested = requester(batch, recordings_dir)
        if requested > 0 and stats is not None:
            stats["icloud_downloads_requested"] = (
                stats.get("icloud_downloads_requested", 0) + requested
            )
        return requested, segments_queued

    def request_icloud_download_batch(
        self,
        checkpoints: CheckpointBackend,
        *,
        mode: str = "historical",
        batch_size: int = 12,
        recent_window_days: int | None = None,
        metadata_first: bool = True,
        stop_check: Callable[[], bool] | None = None,
    ) -> dict[str, int]:
        """Explicit user-controlled download trigger for recent window or historical backlog."""
        policy = self._effective_icloud_policy(checkpoints=checkpoints)
        win_days = (
            max(1, int(recent_window_days))
            if recent_window_days is not None
            else max(1, int(policy["recent_window_days"] or self.DEFAULT_ICLOUD_AUTO_DOWNLOAD_DAYS))
        )
        remaining_quota = max(1, int(batch_size))
        total_files = 0
        total_segments = 0
        known = checkpoints.get_all(self.name) if hasattr(checkpoints, "get_all") else None
        for ic_dir in self.paths.icloud_recordings_dirs:
            if stop_check is not None and stop_check():
                break
            if remaining_quota <= 0 or not ic_dir.is_dir() or ic_dir.is_symlink():
                continue
            files_req, segs_req = self._request_pending_icloud_downloads(
                ic_dir,
                known,
                checkpoints,
                None,
                max_day_age_days=win_days if mode == "recent" else None,
                min_day_age_days=win_days if mode == "historical" else None,
                max_segments=remaining_quota,
                max_bytes=int(policy["max_download_bytes_per_sync"]),
                metadata_first=metadata_first,
                stop_check=stop_check,
                use_configured_window=False,
            )
            total_files += files_req
            total_segments += segs_req
            remaining_quota = max(0, remaining_quota - segs_req)
        return {"files_requested": total_files, "segments_requested": total_segments}

    @classmethod
    def _resolve_asr_idle_unload_seconds(cls, explicit: float | None) -> float:
        if explicit is not None:
            return max(0.0, float(explicit))
        raw_env = os.environ.get("CONTEXT_AUDIO_ASR_IDLE_UNLOAD_SECONDS")
        if raw_env is not None and raw_env.strip():
            try:
                val = float(raw_env.strip())
                if math.isfinite(val):
                    return max(0.0, val)
            except ValueError:
                pass
        return cls.DEFAULT_ASR_IDLE_UNLOAD_SECONDS

    @staticmethod
    def _audio_file_signature(audio_file: Path | None) -> list[int] | None:
        if audio_file is None:
            return None
        info = local_file_stat(audio_file)
        if info is None:
            return None
        return [info.st_ino, info.st_size, info.st_mtime_ns]

    @staticmethod
    def _asr_retry_cp_key(source_key: str) -> str:
        return f"asr-retry:{source_key}"

    @staticmethod
    def _normalize_retry_entry(
        entry: dict[str, Any] | None,
        audio_sig: list[int] | None,
    ) -> dict[str, Any]:
        if not isinstance(entry, dict) or not audio_sig:
            return {}
        if entry.get("audio_sig") != audio_sig:
            # File size/mtime/inode changed: reset failure state so repaired/replaced files retry.
            return {}
        # Older checkpoints kept only the exception class. Recheck identifiable
        # resource failures, never ambiguous decoder errors or subprocess timeouts.
        if "asr_media_fail_count" not in entry and entry.get("asr_last_error") in (
            "OSError", "FileNotFoundError", "PermissionError", "BlockingIOError",
            "ImportError", "ModuleNotFoundError", "MemoryError",
        ):
            return {**entry, "asr_media_fail_count": 0, "asr_terminal_skip": False}
        return entry

    def _get_asr_retry_state(
        self,
        checkpoints: CheckpointBackend,
        known: dict[str, dict[str, Any]] | None,
        source_key: str,
        audio_sig: list[int] | None,
    ) -> dict[str, Any]:
        retry_key = self._asr_retry_cp_key(source_key)
        cp = known.get(retry_key) if known is not None else checkpoints.get(self.name, retry_key)
        cursor = (cp or {}).get("cursor")
        return self._normalize_retry_entry(cursor if isinstance(cursor, dict) else None, audio_sig)

    @staticmethod
    def _is_asr_retry_blocked(retry_state: dict[str, Any], now_s: float) -> tuple[bool, bool]:
        """Return ``(should_skip, is_terminal_skip)`` for an active ASR failure state."""
        if not retry_state:
            return False, False
        if retry_state.get("asr_terminal_skip") is True:
            return True, True
        next_retry = retry_state.get("asr_next_retry_at")
        if (
            isinstance(next_retry, (int, float))
            and not isinstance(next_retry, bool)
            and math.isfinite(float(next_retry))
            and now_s < float(next_retry)
        ):
            return True, False
        return False, False

    def _compute_next_asr_failure_state(
        self,
        prior_state: dict[str, Any],
        recording_id: str,
        audio_sig: list[int] | None,
        exc: BaseException,
        now_s: float,
    ) -> dict[str, Any]:
        prev_count = int(prior_state.get("asr_fail_count") or 0)
        fail_count = prev_count + 1
        media_count = int(prior_state.get("asr_media_fail_count", prev_count))
        schedule = self.asr_retry_backoff_seconds
        unavailable = isinstance(exc, (
            ASRDependencyError, FileNotFoundError, PermissionError, BlockingIOError,
            ImportError, MemoryError,
        )) or (
            isinstance(exc, OSError) and (
                exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.ENOMEM, errno.EMFILE, errno.ENFILE)
                or (exc.errno is None and str(exc).startswith("Insufficient free disk space"))
            )
        )
        if unavailable:
            # A missing prerequisite must neither exhaust nor reset the media budget.
            # Continue probing at the last delay even if the file never changes.
            delay = schedule[min(fail_count, len(schedule)) - 1] if schedule else 0.0
            next_retry = round(now_s + max(300.0, delay), 3)
        else:
            media_count += 1
            next_retry = (
                round(now_s + schedule[media_count - 1], 3)
                if media_count <= len(schedule) else None
            )
        return {
            "recording_id": recording_id,
            "asr_fail_count": fail_count,
            "asr_media_fail_count": media_count,
            "asr_next_retry_at": next_retry,
            "asr_last_error": type(exc).__name__[:64],
            "asr_terminal_skip": next_retry is None,
            "audio_sig": audio_sig,
        }

    def _record_asr_failure(
        self,
        checkpoints: CheckpointBackend,
        known: dict[str, dict[str, Any]] | None,
        source_key: str,
        recording_id: str,
        audio_sig: list[int] | None,
        exc: BaseException,
        now_s: float,
    ) -> dict[str, Any]:
        prior = self._get_asr_retry_state(checkpoints, known, source_key, audio_sig)
        updated = self._compute_next_asr_failure_state(prior, recording_id, audio_sig, exc, now_s)
        retry_key = self._asr_retry_cp_key(source_key)
        self._put_checkpoint(checkpoints, known, retry_key, cursor=updated)
        return updated

    def _clear_asr_failure(
        self,
        checkpoints: CheckpointBackend,
        known: dict[str, dict[str, Any]] | None,
        source_key: str,
        recording_id: str,
        audio_sig: list[int] | None,
    ) -> None:
        retry_key = self._asr_retry_cp_key(source_key)
        existing = known.get(retry_key) if known is not None else checkpoints.get(self.name, retry_key)
        cursor = (existing or {}).get("cursor") if isinstance(existing, dict) else None
        if isinstance(cursor, dict) and int(cursor.get("asr_fail_count") or 0) > 0:
            self._put_checkpoint(
                checkpoints,
                known,
                retry_key,
                cursor={
                    "recording_id": recording_id,
                    "asr_fail_count": 0,
                    "asr_next_retry_at": None,
                    "asr_last_error": None,
                    "asr_terminal_skip": False,
                    "audio_sig": audio_sig,
                },
            )

    @staticmethod
    def _batch_delivery_accepted(receipt: Any, expected: int) -> tuple[bool, bool]:
        """Return ``(durably_accepted, l0_committed)`` for a sink ``emit_batch`` receipt.

        A batch is durably accepted ONLY when ``SyncReport.complete(receipt, expected)``
        passes, ``failed == 0``, and ``acked + spooled >= expected``.
        ``l0_committed`` is True only when ``spooled == 0`` and ``acked >= expected``.
        """
        if expected <= 0:
            return True, True
        if not SyncReport.complete(receipt, expected):
            return False, False
        failed = receipt.get("failed", 0) or 0
        if type(failed) is not int or failed != 0:
            return False, False
        spooled = int(receipt.get("spooled", 0))
        acked = (
            int(receipt.get("created", 0))
            + int(receipt.get("updated", 0))
            + int(receipt.get("existing", 0))
            + int(receipt.get("deleted_skipped", 0))
        )
        durably_accepted = (acked + spooled) >= expected and failed == 0
        l0_committed = durably_accepted and spooled == 0 and acked >= expected
        return durably_accepted, l0_committed

    def unload_idle_models(self, idle_s: float | None = None) -> bool:
        """Unload idle ONNX ASR/VAD/speaker weights from the active transcriber when idle."""
        if self._transcriber is None:
            return False
        fn = getattr(self._transcriber, "unload_idle_models", None)
        if not callable(fn):
            return False
        eff_idle = self.asr_idle_unload_seconds if idle_s is None else float(idle_s)
        return bool(fn(idle_s=eff_idle))

    @classmethod
    def _resolve_max_transcribe(cls, explicit: int | None) -> int | None:
        if explicit is not None:
            return None if explicit <= 0 else int(explicit)
        raw_env = os.environ.get("CONTEXT_AUDIO_MAX_TRANSCRIBE_PER_SYNC")
        if raw_env is not None and raw_env.strip():
            try:
                val = int(raw_env.strip())
                return None if val <= 0 else val
            except ValueError:
                pass
        return cls.DEFAULT_MAX_TRANSCRIBE_PER_SYNC

    def _get_transcriber(self) -> AudioTranscriber | None:
        if self.asr_mode == "existing_only":
            return None
        if self._transcriber is not None:
            return self._transcriber
        st = sensevoice_model_status(self.paths.models_dir)
        if st["sherpa_onnx_installed"] and st["sensevoice_ready"]:
            self._transcriber = SenseVoiceASR(self.paths.models_dir)
            return self._transcriber
        if self.asr_mode == "sensevoice":
            raise RuntimeError(
                "SenseVoice-Small model is not installed. "
                "Run `uv run context-collectors download-asr-models`."
            )
        return None

    def doctor(self, *, terminal_source_keys: set[str] | None = None) -> dict[str, Any]:
        lib_db = self.paths.library_dir / "library.sqlite3" if self.paths.library_dir else None
        lib_info: dict[str, Any] = {
            "path": str(lib_db) if lib_db else None,
            "available": bool(lib_db and lib_db.is_file()),
        }
        if lib_db and lib_db.is_file():
            try:
                with open_readonly_sqlite(lib_db) as conn:
                    lib_info["recordings"] = conn.execute(
                        "SELECT COUNT(*) FROM recordings"
                    ).fetchone()[0]
                    lib_info["existing_transcripts"] = conn.execute(
                        "SELECT COUNT(*) FROM transcripts WHERE length(trim(coalesce(search_text, ''))) > 0"
                    ).fetchone()[0]
            except Exception as exc:  # noqa: BLE001
                lib_info["error"] = str(exc)

        inbox = self.paths.inbox_dir
        inbox_files = (
            [p for p in inbox.glob("*.json") if local_file_stat(p) is not None]
            if inbox and not inbox.is_symlink() and inbox.is_dir()
            else []
        )
        icloud_info = []
        policy = self._effective_icloud_policy(backup_invalid=False)
        win_days: int | None = policy["recent_window_days"]
        for ic_dir in self.paths.icloud_recordings_dirs:
            if ic_dir.is_dir():
                _, inventory = recording_inventory(
                    ic_dir,
                    recent_window_days=win_days,
                    terminal_source_keys=terminal_source_keys,
                )
                icloud_info.append({"path": str(ic_dir), "available": True, **inventory})
        return {
            "collector": self.name,
            "library": lib_info,
            "inbox": {
                "path": str(inbox) if inbox else None,
                "available": bool(inbox and inbox.is_dir()),
                "pending_sidecars": len(inbox_files),
            },
            "icloud_recordings": icloud_info,
            "icloud_policy": {
                k: v for k, v in policy.items() if k != "auto_download_override"
            },
            "asr": sensevoice_model_status(self.paths.models_dir),
        }

    @staticmethod
    def _library_db_freshness(db_path: Path) -> tuple[int, int, int, int, int, int] | None:
        """Return fail-closed (db_ino, db_size, db_mtime_ns, wal_ino, wal_size, wal_mtime_ns) or None on stat error."""
        try:
            st = db_path.stat()
        except OSError:
            return None
        wal_ino = 0
        wal_size = 0
        wal_mtime_ns = 0
        wal_path = Path(f"{db_path}-wal")
        try:
            wst = wal_path.stat()
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            if wst.st_size > 0:
                wal_ino = wst.st_ino
                wal_size = wst.st_size
                wal_mtime_ns = wst.st_mtime_ns
        return st.st_ino, st.st_size, st.st_mtime_ns, wal_ino, wal_size, wal_mtime_ns

    def _sync_library_sqlite(
        self,
        library_dir: Path,
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: SyncReport,
        transcriber: AudioTranscriber | None,
        stats: dict[str, int],
    ) -> None:
        db_path = library_dir / "library.sqlite3"
        if not db_path.is_file():
            return
        report.sources_scanned += 1
        source_key = f"library:{db_path}"
        cp = checkpoints.get(self.name, source_key)
        cursor = dict((cp or {}).get("cursor") or {})
        processed: dict[str, str] = dict(cursor.get("processed") or {})
        revisions: dict[str, str] = dict(cursor.get("revisions") or {})
        asr_failures: dict[str, dict[str, Any]] = {
            str(k): dict(v)
            for k, v in dict(cursor.get("asr_failures") or {}).items()
            if isinstance(v, dict)
        }
        now_s = float(self._time_fn())

        fresh_before = self._library_db_freshness(db_path)
        transcriber_sig = f"asr:{transcriber.engine_name}" if transcriber is not None else "none"
        if (
            cp
            and fresh_before is not None
            and cursor.get("all_handled") is True
            and not asr_failures
            and cursor.get("transcriber_sig") == transcriber_sig
            and cursor.get("upgrade_apple_transcripts") is bool(self.upgrade_apple_transcripts)
            and int(cp.get("inode") or 0) == fresh_before[0]
            and int(cp.get("file_size") or 0) == fresh_before[1]
            and int(cp.get("mtime_ns") or 0) == fresh_before[2]
            and int(cursor.get("wal_ino") or 0) == fresh_before[3]
            and int(cursor.get("wal_size") or 0) == fresh_before[4]
            and int(cursor.get("wal_mtime_ns") or 0) == fresh_before[5]
        ):
            report.sources_unchanged += 1
            total_known = int(cursor.get("total_known") or len(processed))
            report.watermark = f"library_processed={len(processed)}/{total_known}"
            return

        with open_readonly_sqlite(db_path) as conn:
            rows = conn.execute(
                """SELECT r.id, r.session_id, r.sequence, r.started_at, r.ended_at,
                          r.manifest_json, t.transcript_json
                   FROM recordings r
                   LEFT JOIN transcripts t ON t.recording_id = r.id
                   ORDER BY r.started_at ASC, r.id ASC"""
            ).fetchall()

        events: list[RawEventIn] = []
        pending_processed: dict[str, str] = {}
        pending_revisions: dict[str, str] = {}
        handled_this_pass = 0
        all_handled = True
        for row in rows:
            if handled_this_pass >= self.max_segments_per_sync:
                all_handled = False
                break
            rid = str(row["id"])
            prior_sig = processed.get(rid)
            existing_tr = json.loads(row["transcript_json"]) if row["transcript_json"] else None
            apple_text = str((existing_tr or {}).get("text") or "").strip()

            manifest = json.loads(row["manifest_json"])
            manifest.setdefault("startedAt", row["started_at"])
            manifest.setdefault("endedAt", row["ended_at"])
            manifest.setdefault("sessionID", row["session_id"])
            manifest.setdefault("sequence", row["sequence"])
            t_start = _parse_iso_or_ms(manifest["startedAt"])
            # Engine names do not identify user edits, sharing changes or late
            # corrections. Store a one-way revision digest in the local cursor.
            revision = hashlib.sha256(
                json.dumps([manifest, existing_tr], sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            verified = bool(apple_text) and (
                (existing_tr or {}).get("humanVerified") is True or manifest.get("humanVerified") is True
            )
            want_sensevoice = transcriber is not None and not verified and (
                self.upgrade_apple_transcripts or not apple_text
            )
            desired_sig = (
                f"asr:{transcriber.engine_name}"
                if want_sensevoice and transcriber
                else (
                    f"existing:{(existing_tr or {}).get('engine') or 'apple-speech-transcriber'}"
                    if apple_text
                    else "none"
                )
            )
            if prior_sig == desired_sig and revisions.get(rid) == revision:
                continue
            if prior_sig and prior_sig.startswith("asr:") and not want_sensevoice and not verified:
                # Do not downgrade a locally upgraded transcript when ASR is
                # temporarily absent. Still process restrictions immediately.
                if revisions.get(rid) != revision:
                    _send_private_window(manifest, sink, report, rid, "record-for-agent/library")
                    all_handled = False
                continue
            if not apple_text or want_sensevoice:
                _send_private_window(manifest, sink, report, rid, "record-for-agent/library")
            audio_file = _locate_audio_file(library_dir, rid, manifest)
            check = check_audio_file(audio_file, manifest)
            if check is None:
                _unverified_audio(manifest, sink, report, stats, rid, "library",
                                  protect=bool(apple_text and not want_sensevoice))
                all_handled = False
                continue

            text = ""
            spans_out: list[dict[str, Any]] = []
            engine = "none"
            locale = "zh-CN"
            speech_s: float | None = None
            estimated_snr: float | None = None
            asr_succeeded = False

            if want_sensevoice and transcriber is not None and audio_file is not None:
                audio_sig = self._audio_file_signature(audio_file)
                retry_state = self._normalize_retry_entry(asr_failures.get(rid), audio_sig)
                if not retry_state and rid in asr_failures:
                    asr_failures.pop(rid, None)
                backoff_skip, is_terminal = self._is_asr_retry_blocked(retry_state, now_s)
                if backoff_skip:
                    stat_key = "asr_terminal_skipped" if is_terminal else "asr_backoff_skipped"
                    stats[stat_key] = stats.get(stat_key, 0) + 1
                    all_handled = False
                    if not apple_text or (prior_sig and revisions.get(rid) == revision):
                        continue
                    text = apple_text
                    engine = str(
                        (existing_tr or {}).get("engine") or "apple-speech-transcriber"
                    )
                    locale = str((existing_tr or {}).get("locale") or "zh-CN")
                else:
                    asr_attempts = stats["asr_transcribed"] + stats.get("asr_failed", 0)
                    if (
                        self.max_transcribe_per_sync is not None
                        and asr_attempts >= self.max_transcribe_per_sync
                    ):
                        stats["asr_deferred"] += 1
                        all_handled = False
                        continue
                    try:
                        asr_res: ASRResult = transcriber.transcribe_file(audio_file)
                        stats["asr_transcribed"] += 1
                        asr_succeeded = True
                        asr_failures.pop(rid, None)
                        text = asr_res.text
                        spans_out = [sp.to_dict(t_start) for sp in asr_res.spans]
                        engine = asr_res.engine
                        locale = asr_res.locale
                        speech_s = asr_res.speech_seconds
                        estimated_snr = getattr(asr_res, "snr_db", None)
                    except Exception as exc:  # noqa: BLE001
                        stats["asr_failed"] = stats.get("asr_failed", 0) + 1
                        report.skipped_errors += 1
                        report.errors.append(f"library-asr: {type(exc).__name__}")
                        asr_failures[rid] = self._compute_next_asr_failure_state(
                            retry_state, rid, audio_sig, exc, now_s
                        )
                        # Fall back to Apple transcript if available rather than losing the segment
                        if apple_text:
                            text = apple_text
                            engine = str(
                                (existing_tr or {}).get("engine") or "apple-speech-transcriber"
                            )
                            locale = str((existing_tr or {}).get("locale") or "zh-CN")
                            all_handled = False
                        else:
                            # Do not permanently checkpoint failed ASR without a fallback transcript
                            all_handled = False
                            continue
            elif apple_text:
                text = apple_text
                engine = str((existing_tr or {}).get("engine") or "apple-speech-transcriber")
                locale = str((existing_tr or {}).get("locale") or "zh-CN")
                for sp in (existing_tr or {}).get("spans") or []:
                    if isinstance(sp, dict) and sp.get("text"):
                        start_s = float(sp.get("start") or 0.0)
                        end_s = float(sp.get("end") or start_s)
                        spans_out.append(
                            {
                                "start": round(start_s, 3),
                                "end": round(end_s, 3),
                                "abs_start_ms": t_start + round(start_s * 1000),
                                "abs_end_ms": t_start + round(end_s * 1000),
                                "text": str(sp["text"]),
                            }
                        )
            else:
                # No transcript and no transcriber (or missing audio file) yet; skip without marking permanently done
                if transcriber is None:
                    stats["skipped_no_asr"] += 1
                all_handled = False
                continue

            if not check.current():
                _unverified_audio(manifest, sink, report, stats, rid, "library",
                                  protect=bool(apple_text and not want_sensevoice))
                all_handled = False
                continue
            handled_this_pass += 1
            new_sig = f"asr:{engine}" if asr_succeeded else f"existing:{engine}"
            if new_sig != desired_sig:
                all_handled = False

            if not text.strip() and apple_text:
                # An optional upgrade found no speech. Preserve the supplied
                # text and its origin while remembering the completed attempt.
                text = apple_text
                engine = str((existing_tr or {}).get("engine") or "apple-speech-transcriber")
                locale = str((existing_tr or {}).get("locale") or "zh-CN")
                spans_out = []
                speech_s = estimated_snr = None
                asr_succeeded = False
            if not text.strip():
                # Pure silence — checkpointed so we don't waste CPU re-running ASR
                processed[rid] = new_sig
                revisions[rid] = revision
                continue

            pending_processed[rid] = new_sig
            pending_revisions[rid] = revision
            events.append(
                _build_voice_event(
                    recording_id=rid,
                    manifest=manifest,
                    text=text,
                    spans=spans_out,
                    asr_engine=engine,
                    locale=locale,
                    connector="record-for-agent/library",
                    locator=f"record-for-agent://library/{rid}",
                    original_apple_transcript=apple_text if apple_text else None,
                    audio_path=audio_file,
                    audio_verified=check.verified,
                    speech_seconds=speech_s,
                    estimated_snr=estimated_snr,
                    existing_tr=None if asr_succeeded else existing_tr,
                    fresh_asr=asr_succeeded,
                )
            )

        if events:
            res = sink.emit_batch(self.name, events)
            batch_accepted, _ = self._batch_delivery_accepted(res, len(events))
            if not batch_accepted:
                report.status = "degraded"
                report.skipped_errors += 1
                report.errors.append("library: incomplete batch receipt")
                all_handled = False
            else:
                report.record_batch(res, len(events))
                processed.update(pending_processed)
                revisions.update(pending_revisions)
        elif handled_this_pass == 0:
            report.sources_unchanged += 1

        # Re-check freshness before persisting `all_handled` so a write during the pass is never missed.
        fresh_after = self._library_db_freshness(db_path)
        if all_handled and (fresh_before is None or fresh_after != fresh_before):
            all_handled = False
        st = db_path.stat()
        wal_ino_out = fresh_before[3] if fresh_before is not None else 0
        wal_size_out = fresh_before[4] if fresh_before is not None else 0
        wal_mtime_out = fresh_before[5] if fresh_before is not None else 0

        lib_cursor: dict[str, Any] = {
            "processed": processed,
            "revisions": revisions,
            "total_known": len(rows),
            "wal_ino": wal_ino_out,
            "wal_size": wal_size_out,
            "wal_mtime_ns": wal_mtime_out,
            "transcriber_sig": transcriber_sig,
            "upgrade_apple_transcripts": bool(self.upgrade_apple_transcripts),
            "all_handled": all_handled,
        }
        if asr_failures:
            lib_cursor["asr_failures"] = asr_failures

        checkpoints.put(
            self.name,
            source_key,
            inode=fresh_before[0] if fresh_before is not None else st.st_ino,
            file_size=fresh_before[1] if fresh_before is not None else st.st_size,
            mtime_ns=fresh_before[2] if fresh_before is not None else st.st_mtime_ns,
            cursor=lib_cursor,
        )
        report.watermark = f"library_processed={len(processed)}/{len(rows)}"

    @staticmethod
    def _already_upgraded_asr(cursor: dict[str, Any], recording_id: str) -> bool:
        """Return True if checkpoint already completed an offline ASR upgrade for `recording_id`."""
        if not isinstance(cursor, dict):
            return False
        if cursor.get("recording_id") != recording_id or cursor.get("has_transcript") is not True:
            return False
        return bool(
            cursor.get("asr_done") is True
            or str(cursor.get("engine") or "").startswith("asr:")
        )

    def _upgrade_due(self, cursor: dict[str, Any], transcriber: AudioTranscriber | None) -> bool:
        """A later opt-in or a newly available transcriber can upgrade a draft once."""
        assets = cursor.get("assets")
        done = cursor.get("asr_done", str(cursor.get("engine") or "").startswith("asr:"))
        return bool(
            self.upgrade_apple_transcripts and transcriber is not None
            and cursor.get("has_transcript") is True and cursor.get("human_verified") is not True
            and done is not True and isinstance(assets, dict)
            and any(ext in assets for ext in INBOX_AUDIO_SUFFIXES)
        )

    def _sync_inbox_dir(
        self,
        inbox_dir: Path,
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: SyncReport,
        transcriber: AudioTranscriber | None,
        stats: dict[str, int],
        *,
        known: dict[str, dict[str, Any]] | None = None,
        known_loader: Callable[[], dict[str, dict[str, Any]] | None] | None = None,
    ) -> None:
        """Ingest compressed `.m4a`/`.caf` + `.json` sidecars dropped by CloudKit Mac companion."""
        if inbox_dir.is_symlink() or not inbox_dir.is_dir():
            return
        # Single-pass os.scandir avoids O(N * 7) repeated lstat calls across thousands of unchanged sidecars.
        case_insensitive_fs = sys.platform in {"darwin", "win32"}
        json_entries: list[tuple[str, Path, os.stat_result]] = []
        audio_by_stem: dict[str, dict[str, list[int]]] = {}
        try:
            with os.scandir(inbox_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith("."):
                        continue
                    p = Path(entry.path)
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(info.st_mode) or is_placeholder(p, info):
                        continue
                    suf = p.suffix
                    if suf == ".json":
                        json_entries.append((name, p, info))
                    else:
                        suf_key = suf.lower() if case_insensitive_fs else suf
                        if suf_key in INBOX_AUDIO_SUFFIXES:
                            stem_key = p.stem.lower() if case_insensitive_fs else p.stem
                            audio_by_stem.setdefault(stem_key, {})[suf_key] = [
                                info.st_ino,
                                info.st_size,
                                info.st_mtime_ns,
                            ]
        except OSError as exc:
            report.skipped_errors += 1
            report.errors.append(f"inbox-scan: {type(exc).__name__}")
            return
        if not json_entries:
            return
        json_entries.sort(key=lambda item: item[0])
        report.sources_scanned += len(json_entries)
        pending: list[tuple[_StagedInput, RawEventIn | None, dict[str, Any]]] = []
        handled = migrated = 0
        if known is None:
            if known_loader is not None:
                known = known_loader()
            else:
                get_all = getattr(checkpoints, "get_all", None)
                known = dict(get_all(self.name)) if callable(get_all) else None

        for name, meta_path, st in json_entries:
            if handled >= self.max_segments_per_sync:
                break
            source_key = f"inbox:{name}"
            cp = (
                known.get(source_key)
                if known is not None
                else checkpoints.get(self.name, source_key)
            )
            cursor = (cp or {}).get("cursor") or {}
            same_sidecar = bool(
                cp
                and int(cp.get("inode") or 0) == st.st_ino
                and int(cp.get("file_size") or 0) == st.st_size
                and int(cp.get("mtime_ns") or 0) == st.st_mtime_ns
            )
            complete = same_sidecar and inbox_outcome(cursor) is not None
            previous = cursor.get("assets")
            reusable = complete and not self._upgrade_due(cursor, transcriber)
            # Limit one-time fingerprint upgrades independently of new audio.
            upgrade = complete and "assets" not in cursor
            if upgrade and migrated >= self.max_segments_per_sync:
                continue
            stem_key = meta_path.stem.lower() if case_insensitive_fs else meta_path.stem
            cp_fname = str(cursor.get("audio_file_name") or "").strip() or None
            custom_stem = bool(
                cp_fname
                and (
                    Path(cp_fname).stem.lower() != stem_key
                    if case_insensitive_fs
                    else Path(cp_fname).stem != stem_key
                )
            )
            if reusable and not custom_stem and previous == audio_by_stem.get(stem_key, {}):
                report.sources_unchanged += 1
                continue
            # Confirm case and extension matching before doing any decoding.
            assets = sibling_assets(meta_path, inbox=True, file_name=cp_fname)
            if reusable and previous == assets:
                report.sources_unchanged += 1
                continue
            try:
                manifest = _read_local_sidecar_json(
                    meta_path, max_bytes=MAX_AUDIO_SIDECAR_JSON_BYTES
                )
                if not isinstance(manifest, dict):
                    raise ValueError("invalid inbox sidecar manifest")
                rid = str(manifest.get("id") or meta_path.stem)
                manifest_fname = str(manifest.get("fileName") or "").strip() or None
                if manifest_fname and manifest_fname != cp_fname:
                    assets = sibling_assets(meta_path, inbox=True, file_name=manifest_fname)
                    if reusable and previous == assets:
                        report.sources_unchanged += 1
                        continue
                t_start = _parse_iso_or_ms(manifest.get("startedAt"))
                if not str(manifest.get("transcript") or "").strip():
                    _send_private_window(manifest, sink, report, rid, "record-for-agent/cloudkit-inbox")
                audio_file: Path | None = None
                for cand_name in (
                    manifest.get("fileName"),
                    f"{meta_path.stem}.m4a",
                    f"{meta_path.stem}.caf",
                    f"{meta_path.stem}.wav",
                ):
                    if cand_name:
                        c = inbox_dir / Path(str(cand_name)).name
                        if (not c.name.startswith(".") and c.suffix.lower() in INBOX_AUDIO_SUFFIXES
                                and local_file_stat(c)):
                            audio_file = c
                            break

                text = str(manifest.get("transcript") or "").strip()
                spans_out: list[dict[str, Any]] = []
                check = check_audio_file(audio_file, manifest)
                if check is None:
                    _unverified_audio(manifest, sink, report, stats, rid, "cloudkit-inbox", protect=bool(text))
                    continue
                original_apple = text or None
                verified = bool(text) and manifest.get("humanVerified") is True
                prior_upgraded = self._already_upgraded_asr(cursor, rid)
                upgrade_draft = self.upgrade_apple_transcripts and transcriber is not None and not verified
                # A completed legacy result can be reused only when the unchanged
                # sidecar authenticates this very audio and recording identity.
                if (upgrade and check.verified and cursor.get("recording_id") == rid
                        and (cursor.get("asr_done") is True or (text and not upgrade_draft))):
                    checkpoint = dict(
                        source_key=source_key, inode=st.st_ino, file_size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        cursor={
                            **cursor,
                            "assets": assets,
                            "human_verified": verified,
                            **({"audio_file_name": manifest_fname} if manifest_fname else {}),
                        },
                    )
                    staged = _StagedInput(meta_path, st, check, assets, manifest, rid, "cloudkit-inbox")
                    pending.append((staged, None, checkpoint))
                    migrated += 1
                    continue
                engine = str(manifest.get("asr_engine") or "inbox-metadata")
                locale = str(manifest.get("locale") or "zh-CN")
                speech_s: float | None = None
                estimated_snr: float | None = None
                ran_asr = False
                audio_unchanged = bool(
                    audio_file is not None
                    and prior_upgraded
                    and isinstance(previous, dict)
                    and previous.get(audio_file.suffix.lower()) == assets.get(audio_file.suffix.lower())
                )

                needs_asr = bool(
                    audio_file is not None
                    and not audio_unchanged
                    and (not text or (
                        self.upgrade_apple_transcripts and manifest.get("humanVerified") is not True
                    ))
                )
                if needs_asr and transcriber is None:
                    if not text or prior_upgraded:
                        # No transcript (or an already-completed ASR upgrade that must not be
                        # downgraded back to a draft) and no transcriber available yet.
                        stats["skipped_no_asr"] += 1
                        continue
                elif needs_asr and transcriber is not None and audio_file is not None:
                    now_s = float(self._time_fn())
                    audio_sig = self._audio_file_signature(audio_file)
                    retry_state = self._get_asr_retry_state(
                        checkpoints, known, source_key, audio_sig
                    )
                    backoff_skip, is_terminal = self._is_asr_retry_blocked(retry_state, now_s)
                    if backoff_skip:
                        stat_key = "asr_terminal_skipped" if is_terminal else "asr_backoff_skipped"
                        stats[stat_key] = stats.get(stat_key, 0) + 1
                        if not text or prior_upgraded or (complete and previous == assets):
                            report.sources_unchanged += 1
                            continue
                    else:
                        asr_attempts = stats["asr_transcribed"] + stats.get("asr_failed", 0)
                        if (
                            self.max_transcribe_per_sync is not None
                            and asr_attempts >= self.max_transcribe_per_sync
                        ):
                            stats["asr_deferred"] += 1
                            continue
                        try:
                            asr_res = transcriber.transcribe_file(audio_file)
                            stats["asr_transcribed"] += 1
                            ran_asr = True
                            self._clear_asr_failure(checkpoints, known, source_key, rid, audio_sig)
                            # Keep an existing draft if the optional upgrade is empty.
                            if not text or asr_res.text.strip():
                                text = asr_res.text
                                spans_out = [sp.to_dict(t_start) for sp in asr_res.spans]
                                engine = asr_res.engine
                                locale = asr_res.locale
                                speech_s = asr_res.speech_seconds
                                estimated_snr = getattr(asr_res, "snr_db", None)
                            if not manifest.get("endedAt") and asr_res.audio_seconds > 0:
                                manifest["endedAt"] = t_start + round(asr_res.audio_seconds * 1000)
                        except Exception as exc:  # noqa: BLE001
                            stats["asr_failed"] = stats.get("asr_failed", 0) + 1
                            report.skipped_errors += 1
                            report.errors.append(f"inbox-asr: {type(exc).__name__}")
                            self._record_asr_failure(
                                checkpoints, known, source_key, rid, audio_sig, exc, now_s
                            )
                            if not text or prior_upgraded or (complete and previous == assets):
                                # ASR failed without fallback transcript (or would downgrade an existing ASR upgrade)
                                continue

                # Never downgrade an already-completed SenseVoice/ASR upgrade back to an Apple draft
                # when audio is removed/evicted, sidecar mtime shifts, or ASR is unavailable.
                if prior_upgraded and not ran_asr and not verified:
                    if _check_sidecar(meta_path, st, sink, report, "cloudkit-inbox"):
                        self._put_checkpoint(
                            checkpoints,
                            known,
                            source_key,
                            inode=st.st_ino,
                            file_size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                            cursor={
                                **cursor,
                                "assets": assets,
                                **({"audio_file_name": manifest_fname} if manifest_fname else {}),
                            },
                        )
                    report.sources_unchanged += 1
                    continue

                if not text.strip() and not ran_asr:
                    # Neither metadata transcript nor completed ASR (e.g., sidecar landed before audio file)
                    continue

                handled += 1
                ev = None
                if text.strip():
                    ev = _build_voice_event(
                        recording_id=rid,
                        manifest=manifest,
                        text=text,
                        spans=spans_out,
                        asr_engine=engine,
                        locale=locale,
                        connector="record-for-agent/cloudkit-inbox",
                        locator=f"record-for-agent://inbox/{rid}",
                        original_apple_transcript=original_apple if ran_asr else None,
                        audio_path=audio_file,
                        audio_verified=check.verified,
                        fresh_asr=ran_asr,
                        speech_seconds=speech_s,
                        estimated_snr=estimated_snr,
                    )
                    # Old unconfirmed inbox gaps enter owner review locally.
                    if same_sidecar and ran_asr and (not complete or not isinstance(previous, dict)):
                        ev.privacy = Privacy(tier="local_only", locked=True)
                checkpoint = dict(
                    source_key=source_key,
                    inode=st.st_ino,
                    file_size=st.st_size,
                    mtime_ns=st.st_mtime_ns,
                    cursor={
                        "recording_id": rid,
                        "engine": f"asr:{asr_res.engine}" if ran_asr else engine,
                        "assets": assets,
                        "asr_done": ran_asr,
                        "human_verified": verified,
                        "has_transcript": bool(text.strip()),
                        **({"audio_file_name": manifest_fname} if manifest_fname else {}),
                    },
                )
                staged = _StagedInput(meta_path, st, check, assets, manifest, rid, "cloudkit-inbox")
                pending.append((staged, ev, checkpoint))
            except Exception as exc:  # noqa: BLE001
                report.skipped_errors += 1
                report.errors.append(f"inbox: {type(exc).__name__}")

        ready = [(ev, cp) for staged, ev, cp in pending if staged.ready(sink, report, stats)]
        events = [ev for ev, _ in ready if ev is not None]
        batch_accepted = True
        if events:
            res = sink.emit_batch(self.name, events)
            batch_accepted, _ = self._batch_delivery_accepted(res, len(events))
            if not batch_accepted:
                report.status = "degraded"
                report.skipped_errors += 1
                report.errors.append("inbox: incomplete batch receipt")
            else:
                report.record_batch(res, len(events))
        # Failed or partially-acknowledged sends must never write terminal checkpoints.
        for ev, checkpoint in ready:
            if ev is not None and not batch_accepted:
                continue
            cp_kwargs = dict(checkpoint)
            cp_key = cp_kwargs.pop("source_key")
            self._put_checkpoint(checkpoints, known, cp_key, **cp_kwargs)

    def _sync_icloud_recordings_dir(
        self,
        recordings_dir: Path,
        sink: HubSink,
        checkpoints: CheckpointBackend,
        report: SyncReport,
        transcriber: AudioTranscriber | None,
        stats: dict[str, int],
        *,
        policy: dict[str, Any] | None = None,
        known: dict[str, dict[str, Any]] | None = None,
        known_loader: Callable[[], dict[str, dict[str, Any]] | None] | None = None,
    ) -> None:
        """Scan native iCloud Drive `Documents/Recordings/YYYY-MM-DD/` without forcing materialization.

        Supports dual-device (iPhone Always-on + Apple Watch) overlap arbitration using wall-clock
        windows and quality scores persisted across incremental sync passes.
        """
        if not recordings_dir.is_dir() or recordings_dir.is_symlink():
            return

        eff_policy = policy or self._effective_icloud_policy(sink=sink, checkpoints=checkpoints)
        win_days: int | None = eff_policy["recent_window_days"]
        if known is None:
            if known_loader is not None:
                known = known_loader()
            else:
                get_all = getattr(checkpoints, "get_all", None)
                known = dict(get_all(self.name)) if callable(get_all) else None
        terminal_keys = (
            {sk for sk, cp_val in known.items() if self._is_segment_terminal_checkpoint(cp_val)}
            if known is not None
            else None
        )
        sidecars, inventory = recording_inventory(
            recordings_dir,
            recent_window_days=win_days,
            terminal_source_keys=terminal_keys,
        )
        recent_meta = inventory.get("recent_metadata_pending_download", 0)
        recent_audio = inventory.get("recent_audio_pending_download", 0)
        report.sources_scanned += recent_meta
        stats["icloud_pending_download"] = stats.get("icloud_pending_download", 0) + recent_meta
        stats["icloud_local_metadata"] = stats.get("icloud_local_metadata", 0) + len(sidecars)
        stats["icloud_audio_pending"] = stats.get("icloud_audio_pending", 0) + recent_audio
        stats["icloud_recent_pending"] = (
            stats.get("icloud_recent_pending", 0) + inventory.get("recent_pending_download", 0)
        )
        stats["icloud_historical_pending"] = (
            stats.get("icloud_historical_pending", 0)
            + inventory.get("historical_pending_download", 0)
        )
        report.skipped_errors += inventory.get("unreadable", 0)

        if recent_meta > 0:
            recent_groups = pending_download_groups(recordings_dir, max_day_age_days=win_days)
            uncp_recent_meta = 0
            for canonical_meta, placeholders in recent_groups:
                if not is_day_in_recent_window(canonical_meta.parent.name, win_days):
                    continue
                has_meta_stub = any(
                    p.name.removesuffix(".icloud").lower().endswith(".json") for p in placeholders
                )
                if not has_meta_stub:
                    continue
                rel_meta = canonical_meta.relative_to(recordings_dir).as_posix()
                source_key = f"icloud:{recordings_dir}/{rel_meta}"
                cp_item = (
                    known.get(source_key)
                    if known is not None
                    else checkpoints.get(self.name, source_key)
                )
                if not self._is_segment_terminal_checkpoint(cp_item):
                    uncp_recent_meta += 1
            if uncp_recent_meta > 0:
                stats["icloud_recent_meta_waiting"] = (
                    stats.get("icloud_recent_meta_waiting", 0) + uncp_recent_meta
                )

        if (
            self._should_auto_download_icloud(recordings_dir, eff_policy)
            and (recent_meta > 0 or recent_audio > 0)
        ):
            self._request_pending_icloud_downloads(
                recordings_dir,
                known,
                checkpoints,
                stats,
                max_day_age_days=win_days,
                max_segments=eff_policy["max_downloads_per_sync"],
                max_bytes=eff_policy["max_download_bytes_per_sync"],
                use_configured_window=False,
            )
        if not sidecars:
            return
        report.sources_scanned += len(sidecars)

        auto_evict_enabled = self._should_evict_icloud_audio(recordings_dir, eff_policy)
        keep_local_days = int(eff_policy.get("keep_local_days", self.DEFAULT_ICLOUD_KEEP_LOCAL_DAYS))
        deferred_evict_items: list[tuple[str, Path, os.stat_result, dict[str, Any], Path]] = []

        dedup_cp_key = f"icloud-dedup:{recordings_dir}"
        dedup_cp = (
            known.get(dedup_cp_key)
            if known is not None
            else checkpoints.get(self.name, dedup_cp_key)
        )
        prior_windows = [
            {**w, "_from_prior_pass": True}
            for w in list(((dedup_cp or {}).get("cursor") or {}).get("recent_windows") or [])
            if isinstance(w, dict)
        ]

        candidates: list[dict[str, Any]] = []
        handled = 0

        for meta_path in sidecars:
            if handled >= self.max_segments_per_sync:
                break
            rel_meta = meta_path.relative_to(recordings_dir).as_posix()
            source_key = f"icloud:{recordings_dir}/{rel_meta}"
            cp = (
                known.get(source_key)
                if known is not None
                else checkpoints.get(self.name, source_key)
            )
            st = local_file_stat(meta_path)
            if st is None:
                continue
            prior_cursor = (cp or {}).get("cursor") or {}
            cp_fname = str(prior_cursor.get("audio_file_name") or "").strip() or None
            assets = sibling_assets(meta_path, file_name=cp_fname)
            if (
                cp
                and prior_cursor.get("assets") == assets
                and not self._upgrade_due(prior_cursor, transcriber)
                and not (
                    (prior_cursor.get("skipped") == "silence_vad"
                     or prior_cursor.get("has_transcript") is False)
                    and not prior_cursor.get("privacy_checked")
                )
                and int(cp.get("inode") or 0) == st.st_ino
                and int(cp.get("file_size") or 0) == st.st_size
                and int(cp.get("mtime_ns") or 0) == st.st_mtime_ns
            ):
                # Upgrade a formerly suppressed checkpoint once, without replaying
                # ASR, touching the audio, or creating an extra observation.
                cursor = prior_cursor
                if not cursor.get("coverage_checked") and (
                    cursor.get("dedup_superseded_by") or cursor.get("skipped") == "silence_vad"
                    or cursor.get("has_transcript") is False
                ):
                    try:
                        doc = _read_local_sidecar_json(
                            meta_path, max_bytes=MAX_AUDIO_SIDECAR_JSON_BYTES
                        )
                        if not isinstance(doc, dict) or not _check_sidecar(meta_path, st, sink, report, "icloud-drive"):
                            continue
                        rid = str(doc.get("id") or "").strip()
                        if not rid or rid != cursor.get("recording_id"):
                            continue
                        _send_coverage(sink, report, [_coverage_receipt(
                            rid, _parse_iso_or_ms(doc.get("startedAt")), _parse_iso_or_ms(doc.get("endedAt")),
                            private=_manifest_private(doc),
                        )])
                        self._put_checkpoint(
                            checkpoints,
                            known,
                            source_key,
                            inode=st.st_ino,
                            file_size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                            cursor={**cursor, "coverage_checked": True},
                        )
                        handled += 1
                    except (ValueError, OSError, TypeError):
                        report.skipped_errors += 1
                    continue
                if (
                    auto_evict_enabled
                    and cursor.get("has_transcript") is True
                    and cursor.get("audio_verified") is True
                    and cursor.get("l0_committed") is True
                    and not cursor.get("evicted_after_ingest")
                    and self._is_day_eligible_for_evict(meta_path.parent.name, keep_local_days)
                ):
                    evict_candidates = [meta_path.with_suffix(".m4a"), meta_path.with_suffix(".caf")]
                    if cp_fname:
                        evict_candidates.append(meta_path.parent / Path(cp_fname).name)
                    for cand_audio in evict_candidates:
                        if (
                            cand_audio.suffix.lower() in (".m4a", ".caf")
                            and not cand_audio.is_symlink()
                            and local_file_stat(cand_audio) is not None
                        ):
                            deferred_evict_items.append(
                                (source_key, meta_path, st, dict(cursor), cand_audio)
                            )
                            break
                report.sources_unchanged += 1
                continue

            try:
                manifest = _read_local_sidecar_json(
                    meta_path, max_bytes=MAX_AUDIO_SIDECAR_JSON_BYTES
                )
                if (
                    not isinstance(manifest, dict)
                    or not isinstance(manifest.get("id"), str)
                    or not manifest["id"].strip()
                ):
                    raise ValueError("missing segment identity")
                rid = manifest["id"].strip()
                manifest_fname = str(manifest.get("fileName") or "").strip() or None
                if manifest_fname and manifest_fname != cp_fname:
                    assets = sibling_assets(meta_path, file_name=manifest_fname)
                t_start = _parse_iso_or_ms(manifest.get("startedAt"))
                t_end = _parse_iso_or_ms(manifest.get("endedAt")) or t_start
                if t_start <= 0 or t_end < t_start:
                    raise ValueError("invalid recording interval")
                source_device = _normalize_source_device(manifest)
                has_markers = bool(highlight_offsets(
                    {"markers": manifest.get("markers"), "duration_seconds": (t_end - t_start) / 1000.0}
                ))

                # Skip pure-silence always-on segments early (saves ASR CPU & noise)
                raw_ratio = manifest.get("speechRatio", manifest.get("speech_ratio"))
                text = str(manifest.get("transcript") or "").strip()
                if not text:
                    txt_path = meta_path.with_suffix(".txt")
                    if ".txt" in assets and local_file_stat(txt_path):
                        text = _read_local_sidecar_text(
                            txt_path, max_bytes=MAX_AUDIO_TRANSCRIPT_TXT_BYTES
                        ).strip()

                if not text:
                    _send_private_window(manifest, sink, report, rid, "record-for-agent/icloud-drive")
                if (
                    isinstance(raw_ratio, (int, float))
                    and not isinstance(raw_ratio, bool)
                    and float(raw_ratio) < 0.05
                    and not has_markers
                    and not text
                ):
                    handled += 1
                    stats["silence_skipped"] = stats.get("silence_skipped", 0) + 1
                    if not _check_sidecar(meta_path, st, sink, report, "icloud-drive"):
                        continue
                    if not _manifest_private(manifest):
                        _send_coverage(sink, report, [_coverage_receipt(rid, t_start, t_end)])
                    self._put_checkpoint(
                        checkpoints,
                        known,
                        source_key,
                        inode=st.st_ino,
                        file_size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        cursor={"assets": assets, "recording_id": rid, "skipped": "silence_vad", "privacy_checked": True, "coverage_checked": True},
                    )
                    continue

                # Locate locally-materialized sibling audio (skip `.icloud` stubs safely)
                audio_file: Path | None = None
                for cand_name in (
                    f"{meta_path.stem}.m4a",
                    f"{meta_path.stem}.caf",
                    manifest.get("fileName"),
                ):
                    if not cand_name:
                        continue
                    c = meta_path.parent / Path(str(cand_name)).name
                    if c.name.startswith(".") or c.name.endswith(".icloud") or c.is_symlink():
                        continue
                    if c.suffix.lower() in (".m4a", ".caf") and local_file_stat(c):
                        audio_file = c
                        break
                check = check_audio_file(audio_file, manifest)
                if check is None:
                    _unverified_audio(manifest, sink, report, stats, rid, "icloud-drive", protect=bool(text))
                    continue

                spans_out: list[dict[str, Any]] = []
                engine = str(
                    manifest.get("asr_engine") or ("apple-speech" if text else "icloud-metadata")
                )
                locale = str(manifest.get("locale") or "zh-CN")
                speech_s: float | None = None
                estimated_snr: float | None = None
                ran_asr = False
                original_apple = text or None
                verified = bool(original_apple) and manifest.get("humanVerified") is True
                prior_upgraded = self._already_upgraded_asr(prior_cursor, rid)
                prev_assets = prior_cursor.get("assets")
                audio_unchanged = bool(
                    audio_file is not None
                    and prior_upgraded
                    and isinstance(prev_assets, dict)
                    and prev_assets.get(audio_file.suffix.lower()) == assets.get(audio_file.suffix.lower())
                )

                needs_asr = bool(
                    audio_file is not None
                    and not audio_unchanged
                    and (not text or (
                        self.upgrade_apple_transcripts and manifest.get("humanVerified") is not True
                    ))
                )
                if needs_asr and transcriber is None:
                    if not text or prior_upgraded:
                        stats["skipped_no_asr"] += 1
                        continue
                elif needs_asr and transcriber is not None and audio_file is not None:
                    now_s = float(self._time_fn())
                    audio_sig = self._audio_file_signature(audio_file)
                    retry_state = self._get_asr_retry_state(
                        checkpoints, known, source_key, audio_sig
                    )
                    backoff_skip, is_terminal = self._is_asr_retry_blocked(retry_state, now_s)
                    same_prior_draft = bool(
                        cp
                        and prior_cursor.get("has_transcript") is True
                        and prior_cursor.get("assets") == assets
                        and int(cp.get("inode") or 0) == st.st_ino
                        and int(cp.get("file_size") or 0) == st.st_size
                        and int(cp.get("mtime_ns") or 0) == st.st_mtime_ns
                    )
                    if backoff_skip:
                        stat_key = "asr_terminal_skipped" if is_terminal else "asr_backoff_skipped"
                        stats[stat_key] = stats.get(stat_key, 0) + 1
                        if not text or prior_upgraded or same_prior_draft:
                            report.sources_unchanged += 1
                            continue
                    else:
                        asr_attempts = stats["asr_transcribed"] + stats.get("asr_failed", 0)
                        if (
                            self.max_transcribe_per_sync is not None
                            and asr_attempts >= self.max_transcribe_per_sync
                        ):
                            stats["asr_deferred"] += 1
                            continue
                        try:
                            asr_res = transcriber.transcribe_file(audio_file)
                            stats["asr_transcribed"] += 1
                            ran_asr = True
                            self._clear_asr_failure(checkpoints, known, source_key, rid, audio_sig)
                            # Keep an existing draft if the optional upgrade is empty.
                            if not text or asr_res.text.strip():
                                text = asr_res.text
                                spans_out = [sp.to_dict(t_start) for sp in asr_res.spans]
                                engine = asr_res.engine
                                locale = asr_res.locale
                                speech_s = asr_res.speech_seconds
                                estimated_snr = getattr(asr_res, "snr_db", None)
                            if not manifest.get("endedAt") and asr_res.audio_seconds > 0:
                                manifest["endedAt"] = t_start + round(asr_res.audio_seconds * 1000)
                        except Exception as exc:  # noqa: BLE001
                            stats["asr_failed"] = stats.get("asr_failed", 0) + 1
                            report.skipped_errors += 1
                            report.errors.append(f"icloud-asr: {type(exc).__name__}")
                            self._record_asr_failure(
                                checkpoints, known, source_key, rid, audio_sig, exc, now_s
                            )
                            if not text or prior_upgraded or same_prior_draft:
                                continue

                # Never downgrade an already-completed SenseVoice/ASR upgrade back to an Apple draft
                # when audio is evicted (Optimize Mac Storage / Remove Download / async brctl evict),
                # sidecar mtime updates, or ASR is unavailable.
                if prior_upgraded and not ran_asr and not verified:
                    if _check_sidecar(meta_path, st, sink, report, "icloud-drive"):
                        self._put_checkpoint(
                            checkpoints,
                            known,
                            source_key,
                            inode=st.st_ino,
                            file_size=st.st_size,
                            mtime_ns=st.st_mtime_ns,
                            cursor={
                                **prior_cursor,
                                "assets": assets,
                                **({"audio_file_name": manifest_fname} if manifest_fname else {}),
                            },
                        )
                    report.sources_unchanged += 1
                    continue

                staged = _StagedInput(meta_path, st, check, assets, manifest, rid, "icloud-drive")
                if not text.strip() and not ran_asr:
                    prior_cursor = (cp or {}).get("cursor") or {}
                    terminal_cp = self._is_segment_terminal_checkpoint(cp)
                    already_done = bool(
                        cp
                        and terminal_cp
                        and (
                            (
                                int(cp.get("inode") or 0) == st.st_ino
                                and int(cp.get("file_size") or 0) == st.st_size
                                and int(cp.get("mtime_ns") or 0) == st.st_mtime_ns
                            )
                            or (audio_file is None and prior_cursor.get("recording_id") == rid)
                        )
                    )
                    if already_done:
                        report.sources_unchanged += 1
                    elif audio_file is None and has_pending_sibling_audio(meta_path):
                        if is_day_in_recent_window(meta_path.parent.name, win_days):
                            stats["icloud_audio_waiting"] = stats.get("icloud_audio_waiting", 0) + 1
                        else:
                            stats["icloud_historical_audio_waiting"] = (
                                stats.get("icloud_historical_audio_waiting", 0) + 1
                            )
                    continue

                handled += 1
                manifest_ext = Path(str(manifest.get("fileName") or "")).suffix.lstrip(".") or "m4a"
                audio_rel = (
                    f"Recordings/{audio_file.relative_to(recordings_dir).as_posix()}"
                    if audio_file is not None
                    else f"Recordings/{meta_path.parent.name}/{meta_path.stem}.{manifest_ext}"
                )
                if not text.strip():
                    if not staged.ready(sink, report, stats):
                        continue
                    _send_coverage(sink, report, [_coverage_receipt(
                        rid, t_start, _parse_iso_or_ms(manifest.get("endedAt")), private=_manifest_private(manifest),
                    )])
                    self._put_checkpoint(
                        checkpoints,
                        known,
                        source_key,
                        inode=st.st_ino,
                        file_size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        cursor={
                            "assets": assets,
                            "recording_id": rid,
                            "engine": f"asr:{engine}",
                            "has_transcript": False,
                            "privacy_checked": True,
                            "coverage_checked": True,
                        },
                    )
                    continue

                ev = _build_voice_event(
                    recording_id=rid,
                    manifest=manifest,
                    text=text,
                    spans=spans_out,
                    asr_engine=engine,
                    locale=locale,
                    connector="record-for-agent/icloud-drive",
                    locator=f"record-for-agent://icloud/{rid}",
                    original_apple_transcript=original_apple if ran_asr else None,
                    fresh_asr=ran_asr,
                    audio_path=audio_file,
                    audio_verified=check.verified,
                    speech_seconds=speech_s,
                    estimated_snr=estimated_snr,
                    audio_relative_path=audio_rel,
                )
                candidates.append(
                    {
                        "recording_id": rid,
                        "source_device": source_device,
                        "t_start": t_start,
                        "t_end": ev.t_end or t_end,
                        "is_local_only": ev.privacy.tier == "local_only",
                        "score": capture_score(ev.context, len(text.strip())),
                        "event": ev,
                        "input": staged,
                        "source_key": source_key,
                        "meta_path": meta_path,
                        "audio_file": audio_file,
                        "audio_verified": bool(check.verified),
                        "stat": st,
                        "assets": assets,
                        "engine": f"asr:{asr_res.engine}" if ran_asr else engine,
                        "asr_done": ran_asr,
                        "human_verified": verified,
                        "audio_file_name": manifest_fname,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                report.skipped_errors += 1
                report.errors.append(f"icloud: {type(exc).__name__}")

        candidates = [c for c in candidates if c.pop("input").ready(sink, report, stats)]
        if not candidates:
            if auto_evict_enabled and deferred_evict_items:
                self._evict_ingested_audio(
                    recordings_dir, deferred_evict_items, checkpoints, stats, known=known
                )
            return

        winners, superseded, updated_windows = deduplicate_overlapping_device_segments(
            candidates, prior_windows=prior_windows
        )

        # Send before winners so earlier phone withdrawals also protect the
        # first publication of a better microphone or a different partition.
        _send_coverage(sink, report, [
            _coverage_receipt(d["recording_id"], d["t_start"], d["t_end"], private=d["is_local_only"])
            for d in superseded
        ])
        winner_events = [w["event"] for w in winners]
        l0_committed = False
        batch_accepted = True
        if winner_events:
            res = sink.emit_batch(self.name, winner_events)
            batch_accepted, l0_committed = self._batch_delivery_accepted(res, len(winner_events))
            if not batch_accepted:
                report.status = "degraded"
                report.skipped_errors += 1
                report.errors.append("icloud: incomplete batch receipt")
                return
            report.record_batch(res, len(winner_events))

        # Record superseded overlap segments in checkpoints so they never re-trigger duplicates
        for dup in superseded:
            stats["dedup_skipped"] = stats.get("dedup_skipped", 0) + 1
            st = dup["stat"]
            self._put_checkpoint(
                checkpoints,
                known,
                dup["source_key"],
                inode=st.st_ino,
                file_size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                cursor={
                    "assets": dup["assets"],
                    "recording_id": dup["recording_id"],
                    "coverage_checked": True,
                    "dedup_superseded_by": dup["superseded_by"],
                    "dedup_superseded_by_device": dup["superseded_by_device"],
                },
            )

        winner_evict_items: list[tuple[str, Path, os.stat_result, dict[str, Any], Path]] = []
        for win in winners:
            st = win["stat"]
            win_cursor = {
                "assets": win["assets"],
                "recording_id": win["recording_id"],
                "source_device": win["source_device"],
                "engine": win["engine"],
                "asr_done": win["asr_done"],
                "human_verified": win["human_verified"],
                "has_transcript": True,
                "audio_verified": bool(win.get("audio_verified")),
                "l0_committed": bool(l0_committed),
                **({"audio_file_name": win["audio_file_name"]} if win.get("audio_file_name") else {}),
            }
            self._put_checkpoint(
                checkpoints,
                known,
                win["source_key"],
                inode=st.st_ino,
                file_size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                cursor=win_cursor,
            )
            af = win.get("audio_file")
            if (
                auto_evict_enabled
                and l0_committed
                and win.get("audio_verified") is True
                and isinstance(af, Path)
                and af.suffix.lower() in {".m4a", ".caf"}
                and self._is_day_eligible_for_evict(af.parent.name, keep_local_days)
            ):
                winner_evict_items.append((win["source_key"], win["meta_path"], st, win_cursor, af))

        self._put_checkpoint(
            checkpoints,
            known,
            dedup_cp_key,
            cursor={"recent_windows": updated_windows},
        )

        # HARD RED LINE: Local space eviction runs ONLY after SHA-256/byteCount verification,
        # durable L0 commit (zero spool), AND durable checkpoint persistence have all succeeded.
        if auto_evict_enabled and (winner_evict_items or deferred_evict_items):
            self._evict_ingested_audio(
                recordings_dir,
                [*winner_evict_items, *deferred_evict_items],
                checkpoints,
                stats,
                known=known,
            )

    def sync(self, sink: HubSink, checkpoints: CheckpointBackend) -> SyncReport:
        report = SyncReport(collector=self.name, source=self.source)
        transcriber = self._get_transcriber()
        found_any = False
        stats = {
            "skipped_no_asr": 0,
            "asr_transcribed": 0,
            "asr_failed": 0,
            "asr_deferred": 0,
            "asr_backoff_skipped": 0,
            "asr_terminal_skipped": 0,
            "dedup_skipped": 0,
            "silence_skipped": 0,
        }

        try:
            if self.paths.library_dir and (self.paths.library_dir / "library.sqlite3").is_file():
                found_any = True
                self._sync_library_sqlite(
                    self.paths.library_dir, sink, checkpoints, report, transcriber, stats
                )

            known_loaded = False
            shared_known: dict[str, dict[str, Any]] | None = None

            def _load_known() -> dict[str, dict[str, Any]] | None:
                nonlocal known_loaded, shared_known
                if not known_loaded:
                    known_loaded = True
                    get_all = getattr(checkpoints, "get_all", None)
                    if callable(get_all):
                        shared_known = dict(get_all(self.name))
                return shared_known

            if self.paths.inbox_dir and self.paths.inbox_dir.is_dir():
                found_any = True
                self._sync_inbox_dir(
                    self.paths.inbox_dir,
                    sink,
                    checkpoints,
                    report,
                    transcriber,
                    stats,
                    known_loader=_load_known,
                )

            icloud_policy = self._effective_icloud_policy(sink=sink, checkpoints=checkpoints)
            for icloud_dir in self.paths.icloud_recordings_dirs:
                if icloud_dir.is_dir() and not icloud_dir.is_symlink():
                    found_any = True
                    self._sync_icloud_recordings_dir(
                        icloud_dir,
                        sink,
                        checkpoints,
                        report,
                        transcriber,
                        stats,
                        policy=icloud_policy,
                        known_loader=_load_known,
                    )
        finally:
            if (
                stats["asr_transcribed"] == 0
                and stats["asr_failed"] == 0
                and self.asr_idle_unload_seconds > 0
            ):
                with suppress(Exception):
                    self.unload_idle_models()

        if not found_any:
            report.status = "idle"
            report.message = (
                "No RecordForAgent library, CloudKit inbox, or iCloud Recordings found yet."
            )
        else:
            asr_label = transcriber.engine_name if transcriber else "existing-transcripts-only"
            extras: list[str] = []
            if stats["skipped_no_asr"] > 0:
                extras.append(f"skipped_no_asr={stats['skipped_no_asr']}")
            if stats["asr_deferred"] > 0:
                extras.append(f"asr_deferred={stats['asr_deferred']}")
            if stats["asr_backoff_skipped"] > 0:
                extras.append(f"asr_backoff_skipped={stats['asr_backoff_skipped']}")
            if stats["asr_terminal_skipped"] > 0:
                extras.append(f"asr_terminal_skipped={stats['asr_terminal_skipped']}")
            if stats["dedup_skipped"] > 0:
                extras.append(f"dedup_skipped={stats['dedup_skipped']}")
            if stats["silence_skipped"] > 0:
                extras.append(f"silence_skipped={stats['silence_skipped']}")
            for label in (
                "icloud_pending_download",
                "icloud_audio_pending",
                "icloud_audio_waiting",
                "icloud_historical_pending",
                "icloud_downloads_requested",
                "icloud_audio_evicted",
                "icloud_unverified",
                "audio_unverified",
            ):
                if stats.get(label):
                    extras.append(f"{label}={stats[label]}")
            extra_str = (", " + ", ".join(extras)) if extras else ""
            waiting_meta = bool(
                stats.get("icloud_recent_meta_waiting")
                and (not stats.get("icloud_local_metadata") or report.created == 0)
            )
            waiting_audio = bool(stats.get("icloud_audio_waiting") and report.created == 0)
            waiting = waiting_meta or waiting_audio
            if waiting:
                report.status = "degraded"
            if waiting_meta:
                state = "Audio waiting for iCloud metadata"
            elif waiting_audio:
                state = "Audio waiting for iCloud audio"
            else:
                state = "Audio synced"
            report.message = (
                f"{state} ({asr_label}): created={report.created}, "
                f"existing={report.existing}, skipped_errors={report.skipped_errors}{extra_str}"
            )
            pure_icloud_wait = bool(waiting and report.skipped_errors == 0 and not report.errors)
            wm_extras: list[str] = []
            if pure_icloud_wait:
                wait_state = (
                    "syncing"
                    if stats.get("icloud_downloads_requested", 0) > 0
                    else "waiting_download"
                )
                wm_extras.append(f"icloud_wait_state={wait_state}")
            wm_extras.extend(extras)
            if wm_extras:
                wm_parts = [p for p in (report.watermark, *wm_extras) if p]
                report.watermark = " ".join(wm_parts)
        return report
