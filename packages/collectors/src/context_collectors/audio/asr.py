"""Local offline ASR engine using `sherpa-onnx` + `SenseVoice-Small` (int8) + `Silero-VAD`.

Design goals:
- Zero cloud API keys, zero network calls during transcription.
- Decodes macOS CoreAudio `.caf`, `.m4a`, `.aac`, `.wav`, `.opus` cleanly via built-in
  `afconvert` (macOS) or `ffmpeg` fallback into 16 kHz mono PCM float32.
- Uses Silero-VAD to skip silence and slice 60s+ recordings into natural utterances
  with sub-second relative timestamps so SenseVoice stays accurate and fast.
"""

from __future__ import annotations

import errno
import gc
import hashlib
import ipaddress
import math
import os
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from context_hub.atomic_io import ensure_valid_tempdir

from . import speaker_turns

SENSEVOICE_DIR_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
SENSEVOICE_FALLBACK_DIR_NAMES = (
    SENSEVOICE_DIR_NAME,
    "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
)
SENSEVOICE_ARCHIVE_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    f"{SENSEVOICE_DIR_NAME}.tar.bz2"
)
SILERO_VAD_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx"
)

DEFAULT_MODEL_DOWNLOAD_MAX_BYTES = 512 * 1024 * 1024  # 512 MiB
_SENSEVOICE_ARCHIVE_MAX_BYTES = 512 * 1024 * 1024  # 512 MiB
_SILERO_VAD_MAX_BYTES = 32 * 1024 * 1024  # 32 MiB
_SPEAKER_MODEL_MAX_BYTES = 128 * 1024 * 1024  # 128 MiB
_DOWNLOAD_CHUNK_BYTES = 256 * 1024

DEFAULT_MAX_AUDIO_INPUT_BYTES = 256 * 1024 * 1024  # 256 MiB input file cap
DEFAULT_MAX_DECODED_WAV_BYTES = 128 * 1024 * 1024  # 128 MiB (~69 min @ 16kHz 16-bit mono)
DEFAULT_MAX_AUDIO_DURATION_SECONDS = 3600.0  # 1 hour max per single recording segment
DEFAULT_MIN_FREE_DISK_BYTES = 512 * 1024 * 1024  # 512 MiB minimum free disk headroom
DEFAULT_MODEL_IDLE_UNLOAD_SECONDS = 900.0  # 15 minutes idle ONNX unload

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_ALIBABA_METADATA_IP = ipaddress.ip_address("100.100.100.200")
_BLOCKED_METADATA_HOSTS = frozenset(
    {
        "localhost",
        "localhost.",
        "metadata.google.internal",
        "metadata.goog",
        "metadata.azure.internal",
        "instance-data",
    }
)
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie"})
_ORIG_URLOPEN = urllib.request.urlopen


def _is_unsafe_model_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        isinstance(ip_obj, ipaddress.IPv6Address)
        and ip_obj.ipv4_mapped is not None
        and _is_unsafe_model_ip(ip_obj.ipv4_mapped)
    ):
        return True
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    return isinstance(ip_obj, ipaddress.IPv4Address) and (
        ip_obj in _CGNAT_NET or ip_obj == _ALIBABA_METADATA_IP
    )


def _validate_model_download_url(url: str, *, resolve_dns: bool = False) -> str:
    """Enforce HTTPS-only, non-private/non-loopback model download URLs."""
    if not isinstance(url, str) or not url:
        raise ValueError("Model download URL must be a non-empty string")
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        raise ValueError("Model download URL contains whitespace or control characters")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Model download requires https:// scheme (got {parsed.scheme or 'none'})")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Model download URL must not contain userinfo credentials")
    host = (parsed.hostname or "").strip().lower()
    if not host or "%" in host:
        raise ValueError("Model download URL has invalid host")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Model download URL has invalid port") from exc
    if host in _BLOCKED_METADATA_HOSTS or host.endswith(".localhost"):
        raise ValueError(f"Blocked untrusted model download host: {host}")
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if _is_unsafe_model_ip(literal_ip):
            raise ValueError(f"Blocked private/loopback/link-local model download IP: {host}")
    elif resolve_dns:
        try:
            infos = socket.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
        except OSError:
            infos = []
        for info in infos:
            addr = info[4][0]
            try:
                resolved_ip = ipaddress.ip_address(addr.split("%", 1)[0])
            except ValueError:
                continue
            if _is_unsafe_model_ip(resolved_ip):
                raise ValueError(f"Blocked model download host resolving to unsafe IP: {host}")
    return url


class _ModelDownloadRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP downgrade, non-HTTPS schemes, private/loopback/link-local targets, and auth leaks."""

    max_redirections = 5

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_model_download_url(resolved, resolve_dns=True)
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is not None:
            for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_map.keys()):
                    if key.lower() in _SENSITIVE_REDIRECT_HEADERS:
                        hdr_map.pop(key, None)
        return new_req


def _build_model_download_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_ModelDownloadRedirectHandler())


def default_models_dir(data_dir: Path | None = None) -> Path:
    if env := os.environ.get("CONTEXT_HUB_MODELS_DIR"):
        return Path(env).expanduser()
    if data_dir is not None:
        return data_dir / "models"
    return Path.home() / ".local" / "share" / "context-hub-v2" / "models"


@dataclass
class ASRSpan:
    start: float  # seconds relative to segment start
    end: float
    text: str
    speaker_slot: int | None = None

    def to_dict(self, segment_started_at_ms: int | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "text": self.text,
        }
        if self.speaker_slot is not None:
            out["speaker_slot"] = self.speaker_slot
        if segment_started_at_ms is not None:
            out["abs_start_ms"] = segment_started_at_ms + round(self.start * 1000)
            out["abs_end_ms"] = segment_started_at_ms + round(self.end * 1000)
        return out


@dataclass
class ASRResult:
    text: str
    spans: list[ASRSpan] = field(default_factory=list)
    engine: str = "sensevoice-small"
    locale: str = "zh-en"
    audio_seconds: float = 0.0
    speech_seconds: float = 0.0
    elapsed_ms: int = 0
    snr_db: float | None = None

    @property
    def rtf(self) -> float:
        if self.audio_seconds <= 0:
            return 0.0
        return round((self.elapsed_ms / 1000.0) / self.audio_seconds, 4)


class ASRDependencyError(RuntimeError):
    """The model or decoder is unavailable before any audio is processed."""


class AudioTranscriber(Protocol):
    engine_name: str

    def transcribe_file(self, audio_path: Path) -> ASRResult: ...


def _model_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def sensevoice_model_status(models_dir: Path | None = None) -> dict[str, Any]:
    root = Path(models_dir) if models_dir else default_models_dir()
    chosen_model: Path | None = None
    tokens: Path | None = None
    for dname in SENSEVOICE_FALLBACK_DIR_NAMES:
        sv_dir = root / dname
        cand_tokens = sv_dir / "tokens.txt"
        cand_int8 = sv_dir / "model.int8.onnx"
        cand_fp32 = sv_dir / "model.onnx"
        cand_model = cand_int8 if _model_file(cand_int8) else (cand_fp32 if _model_file(cand_fp32) else None)
        if cand_model and _model_file(cand_tokens):
            chosen_model = cand_model
            tokens = cand_tokens
            break
    vad = root / "silero_vad.onnx"
    try:
        import numpy  # noqa: F401
        import sherpa_onnx  # noqa: F401

        runtime_ok = True
    except (ImportError, OSError):
        runtime_ok = False
    return {
        "models_dir": str(root),
        "sherpa_onnx_installed": runtime_ok,
        "sensevoice_ready": bool(chosen_model and tokens),
        "model_path": str(chosen_model) if chosen_model else None,
        "tokens_path": str(tokens) if tokens else None,
        "silero_vad_ready": _model_file(vad),
        "speaker_model_present": _model_file(root / speaker_turns.MODEL_NAME),
        "vad_path": str(vad) if _model_file(vad) else None,
    }


def _download_file(
    url: str,
    dest: Path,
    *,
    sha256: str,
    max_bytes: int = DEFAULT_MODEL_DOWNLOAD_MAX_BYTES,
    progress: Callable[[int], None] | None = None,
) -> None:
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    validated_url = _validate_model_download_url(url, resolve_dns=urllib.request.urlopen is _ORIG_URLOPEN)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".dl-", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        req = urllib.request.Request(validated_url, headers={"User-Agent": "context-hub-v2/0.2"})
        if urllib.request.urlopen is _ORIG_URLOPEN:
            ctx_resp = _build_model_download_opener().open(req, timeout=20 if progress else 180)
        else:
            ctx_resp = urllib.request.urlopen(req, timeout=20 if progress else 180)
        hasher = hashlib.sha256()
        total = 0
        with ctx_resp as resp, tmp_path.open("wb") as out:
            geturl = getattr(resp, "geturl", None)
            if callable(geturl):
                final_url = geturl()
                if isinstance(final_url, str) and final_url:
                    _validate_model_download_url(final_url)
            headers = getattr(resp, "headers", None)
            if headers is not None:
                raw_cl = headers.get("Content-Length")
                if raw_cl:
                    try:
                        if int(raw_cl) > max_bytes:
                            raise ValueError(
                                f"Model download exceeds maximum allowed size ({max_bytes} bytes)"
                            )
                    except ValueError as exc:
                        if "exceeds maximum allowed size" in str(exc):
                            raise
            while True:
                if progress:
                    progress(total)
                to_read = min(_DOWNLOAD_CHUNK_BYTES, max_bytes - total + 1)
                chunk = resp.read(to_read)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(
                        f"Model download exceeded maximum allowed size ({max_bytes} bytes)"
                    )
                hasher.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if hasher.hexdigest() != sha256.lower():
            raise ValueError("Unexpected model digest")
        os.replace(tmp_path, dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


# Exact byte counts for the three pinned release assets. Never accept URLs or
# digests from a Workbench client.
SENSEVOICE_BYTES = 163_002_883
SENSEVOICE_INSTALLED_BYTES = 239_233_841 + 315_894
VAD_BYTES = 643_854
SPEAKER_BYTES = 39_593_762
SENSEVOICE_SHA256 = "7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e"
VAD_SHA256 = "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6"


def ensure_sensevoice_models(
    models_dir: Path | None = None,
    *,
    speaker_model: bool = False,
    progress: Callable[[str, int], None] | None = None,
) -> dict[str, Any]:
    """Stage all missing assets together. Never extract over a working installation."""
    root = Path(models_dir) if models_dir else default_models_dir()
    if root.is_symlink():
        raise ValueError("Model directory must not be a symlink")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    status = sensevoice_model_status(root)
    done = 0

    def report(stage: str, count: int = 0) -> None:
        if progress:
            progress(stage, done + count)

    with tempfile.TemporaryDirectory(dir=root, prefix=".asr-") as staging:
        stage = Path(staging)

        def fetch(name: str, url: str, target: Path, digest: str, limit: int) -> None:
            nonlocal done
            report(name)
            _download_file(
                url, target, sha256=digest, max_bytes=limit,
                progress=lambda n: report(name, n),
            )
            done += target.stat().st_size

        if not status["sensevoice_ready"]:
            archive = stage / "model.tar.bz2"
            fetch("sensevoice", SENSEVOICE_ARCHIVE_URL, archive, SENSEVOICE_SHA256,
                  _SENSEVOICE_ARCHIVE_MAX_BYTES)
            report("extract")
            # Extract only the two runtime files, no archive-owned paths, links or scripts.
            model = stage / SENSEVOICE_DIR_NAME
            model.mkdir(mode=0o700)
            with tarfile.open(archive, "r|bz2") as tar:
                for member in tar:
                    report("extract")
                    path = Path(member.name)
                    if path.parent != Path(SENSEVOICE_DIR_NAME) or path.name not in {
                        "model.int8.onnx", "model.onnx", "tokens.txt",
                    }:
                        continue
                    if not member.isfile() or not (0 < member.size <= _SENSEVOICE_ARCHIVE_MAX_BYTES):
                        raise ValueError("Invalid speech model entry")
                    stream = tar.extractfile(member)
                    if stream is None:
                        raise ValueError("Missing speech model entry")
                    with stream, (model / path.name).open("xb") as out:
                        while chunk := stream.read(_DOWNLOAD_CHUNK_BYTES):
                            report("extract")
                            out.write(chunk)
                        out.flush()
                        os.fsync(out.fileno())
            if not sensevoice_model_status(stage)["sensevoice_ready"]:
                raise ValueError("Incomplete speech model archive")
        if not status["silero_vad_ready"]:
            fetch("silero", SILERO_VAD_URL, stage / "silero_vad.onnx", VAD_SHA256,
                  _SILERO_VAD_MAX_BYTES)
        if speaker_model and not speaker_turns.model_verified(root):
            if status["speaker_model_present"]:
                raise ValueError("Existing speaker model does not match its pinned SHA-256")
            fetch("speaker", speaker_turns.MODEL_URL, stage / speaker_turns.MODEL_NAME,
                  speaker_turns.MODEL_SHA256, _SPEAKER_MODEL_MAX_BYTES)
        report("install")
        for name in ("silero_vad.onnx", speaker_turns.MODEL_NAME, SENSEVOICE_DIR_NAME):
            src = stage / name
            if not src.exists():
                continue
            dest = root / name
            if dest.is_symlink():
                raise ValueError("Model destination must not be a symlink")
            if src.is_dir() and dest.is_dir():
                # A previous CLI installation may have left a partial directory.
                # Keep it intact on failure, and never discard a newly working model.
                if sensevoice_model_status(root)["sensevoice_ready"]:
                    continue
                old = root / (stage.name + "-previous")
                dest.rename(old)
                try:
                    src.rename(dest)
                except BaseException:
                    old.rename(dest)
                    raise
            elif not dest.exists() or (dest.is_file() and not dest.stat().st_size):
                src.replace(dest)
            elif not dest.is_file() or src.is_dir():
                raise ValueError("Model destination has an unexpected type")
    return sensevoice_model_status(root)


def decode_audio_to_pcm16k(
    audio_path: Path,
    *,
    max_input_bytes: int = DEFAULT_MAX_AUDIO_INPUT_BYTES,
    max_decoded_wav_bytes: int = DEFAULT_MAX_DECODED_WAV_BYTES,
    max_duration_seconds: float = DEFAULT_MAX_AUDIO_DURATION_SECONDS,
    min_free_disk_bytes: int = DEFAULT_MIN_FREE_DISK_BYTES,
) -> tuple[Any, int]:
    """Decode any supported audio file (`.caf`, `.m4a`, `.wav`, `.opus`, ...) to 16 kHz mono float32 numpy array."""
    import numpy as np

    if not audio_path.is_file():
        raise FileNotFoundError(f"Audio file not found: {audio_path}")

    input_size = audio_path.stat().st_size
    if input_size <= 0:
        raise ValueError(f"Audio file is empty: {audio_path}")
    if max_input_bytes > 0 and input_size > max_input_bytes:
        raise ValueError(
            f"Audio file size ({input_size} bytes) exceeds cap ({max_input_bytes} bytes)"
        )

    # Fast path if already 16kHz 16-bit mono WAV
    if audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                nch = wf.getnchannels()
                sw = wf.getsampwidth()
                sr = wf.getframerate()
                if nch == 1 and sw == 2 and sr == 16000:
                    nframes = wf.getnframes()
                    dur_s = nframes / float(sr)
                    pcm_bytes = nframes * sw
                    if max_duration_seconds > 0 and dur_s > max_duration_seconds:
                        raise ValueError(
                            f"Audio duration ({dur_s:.1f}s) exceeds cap ({max_duration_seconds:.1f}s)"
                        )
                    if max_decoded_wav_bytes > 0 and pcm_bytes > max_decoded_wav_bytes:
                        raise ValueError(
                            f"Decoded audio size ({pcm_bytes} bytes) exceeds cap ({max_decoded_wav_bytes} bytes)"
                        )
                    raw = wf.readframes(nframes)
                    if max_decoded_wav_bytes > 0 and len(raw) > max_decoded_wav_bytes:
                        raise ValueError(
                            f"Decoded audio size ({len(raw)} bytes) exceeds cap ({max_decoded_wav_bytes} bytes)"
                        )
                    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
                    del raw
                    samples /= 32768.0
                    return samples, 16000
        except wave.Error:
            pass

    tmp_dir = Path(ensure_valid_tempdir())
    if min_free_disk_bytes > 0:
        free_bytes = shutil.disk_usage(tmp_dir).free
        est_wav_bytes = max(input_size * 12, 1024 * 1024)
        if max_decoded_wav_bytes > 0:
            est_wav_bytes = min(max_decoded_wav_bytes, est_wav_bytes)
        if free_bytes < min_free_disk_bytes or (free_bytes - est_wav_bytes) < min_free_disk_bytes:
            raise OSError(
                errno.ENOSPC,
                f"Insufficient free disk space for audio decode "
                f"(free={free_bytes} bytes, estimated_wav={est_wav_bytes} bytes, "
                f"required_headroom={min_free_disk_bytes} bytes)"
            )

    wav_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=tmp_dir, suffix=".wav", prefix="ctx-pcm-", delete=False
        ) as tmp:
            wav_path = Path(tmp.name)

        afconvert = shutil.which("afconvert")
        ffmpeg = shutil.which("ffmpeg")
        if afconvert:
            cmd = [
                afconvert,
                "-f",
                "WAVE",
                "-d",
                "LEI16@16000",
                "-c",
                "1",
                str(audio_path),
                str(wav_path),
            ]
        elif ffmpeg:
            cmd = [
                ffmpeg,
                "-y",
                "-v",
                "error",
                "-i",
                str(audio_path),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-f",
                "wav",
            ]
            if max_decoded_wav_bytes > 0:
                cmd.extend(["-fs", str(max_decoded_wav_bytes + 4096)])
            cmd.append(str(wav_path))
        else:
            raise ASRDependencyError("Neither macOS `afconvert` nor `ffmpeg` is available to decode audio.")

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"Audio decode failed ({proc.returncode}): {proc.stderr.strip()[:240]}")

        wav_size = wav_path.stat().st_size
        if max_decoded_wav_bytes > 0 and wav_size > max_decoded_wav_bytes:
            raise ValueError(
                f"Decoded WAV size ({wav_size} bytes) exceeds cap ({max_decoded_wav_bytes} bytes)"
            )

        with wave.open(str(wav_path), "rb") as wf:
            sr = wf.getframerate()
            if sr <= 0:
                raise ValueError("Decoded WAV has invalid sample rate")
            nframes = wf.getnframes()
            dur_s = nframes / float(sr)
            if max_duration_seconds > 0 and dur_s > max_duration_seconds:
                raise ValueError(
                    f"Decoded audio duration ({dur_s:.1f}s) exceeds cap ({max_duration_seconds:.1f}s)"
                )
            pcm_bytes = nframes * wf.getnchannels() * wf.getsampwidth()
            if max_decoded_wav_bytes > 0 and pcm_bytes > max_decoded_wav_bytes:
                raise ValueError(
                    f"Decoded PCM size ({pcm_bytes} bytes) exceeds cap ({max_decoded_wav_bytes} bytes)"
                )
            raw = wf.readframes(nframes)
            if max_decoded_wav_bytes > 0 and len(raw) > max_decoded_wav_bytes:
                raise ValueError(
                    f"Decoded PCM size ({len(raw)} bytes) exceeds cap ({max_decoded_wav_bytes} bytes)"
                )
            samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
            del raw
            samples /= 32768.0
            return samples, sr
    finally:
        if wav_path is not None:
            wav_path.unlink(missing_ok=True)


def estimate_snr_db(samples: Any, sr: int, speech: list[tuple[float, float, Any]]) -> float | None:
    """Approximate SNR from speech and background in the same decoded recording.

    Use 20 ms median frame powers to reduce sensitivity to individual clicks.
    No noise reference, insufficient voice, invalid data or digital silence
    means there is no estimate, rather than an artificially perfect recording.
    """
    if not speech or sr <= 0:
        return None
    import numpy as np

    size = max(1, sr // 50)
    n = len(samples) // size
    if n < 20:
        return None
    frames = np.asarray(samples[: n * size], dtype=np.float32).reshape(n, size)
    powers = np.einsum("ij,ij->i", frames, frames, dtype=np.float64) / size
    if not np.isfinite(powers).all():
        return None
    active = np.zeros(n, dtype=bool)
    background = np.ones(n, dtype=bool)
    for start_s, end_s, _ in speech:
        if not math.isfinite(start_s) or not math.isfinite(end_s) or end_s <= start_s:
            return None
        left = min(n, max(0, math.ceil(start_s * sr / size)))
        right = max(0, min(n, int(end_s * sr / size)))
        active[left:right] = True
        # Exclude 60 ms on both sides of an uncertain VAD boundary.
        background[max(0, left - 3):right + 3] = False
    if int(active.sum()) < 10 or int(background.sum()) < 10:
        return None
    noise = float(np.median(powers[background]))
    signal = float(np.median(powers[active])) - noise
    if noise < 1e-10 or signal <= 0.0:
        return None
    return round(min(60.0, max(-20.0, 10.0 * math.log10(signal / noise))), 2)


class SenseVoiceASR:
    """Offline multilingual ASR powered by `sherpa-onnx` SenseVoice-Small + Silero-VAD."""

    engine_name = "sensevoice-small"

    def __init__(
        self,
        models_dir: Path | None = None,
        *,
        num_threads: int = 4,
        language: str = "",
        use_itn: bool = True,
        vad_threshold: float = 0.45,
        min_silence_duration: float = 0.45,
        min_speech_duration: float = 0.25,
        max_speech_duration: float = 22.0,
        monotonic_fn: Callable[[], float] | None = None,
    ):
        self.models_dir = Path(models_dir) if models_dir else default_models_dir()
        self.num_threads = max(1, num_threads)
        self.language = language
        self.use_itn = use_itn
        self.vad_threshold = vad_threshold
        self.min_silence_duration = min_silence_duration
        self.min_speech_duration = min_speech_duration
        self.max_speech_duration = max_speech_duration
        self._recognizer: Any = None
        self._vad_config: Any = None
        self._speaker_extractor: Any = None
        self._monotonic: Callable[[], float] = monotonic_fn or time.monotonic
        self._last_used_monotonic: float | None = None

    @property
    def is_loaded(self) -> bool:
        return (
            self._recognizer is not None
            or self._vad_config is not None
            or self._speaker_extractor is not None
        )

    def unload_models(self) -> bool:
        """Release loaded ONNX ASR, VAD, and speaker embedding sessions from RAM."""
        if not self.is_loaded:
            return False
        self._recognizer = None
        self._vad_config = None
        self._speaker_extractor = None
        self._last_used_monotonic = None
        gc.collect()
        return True

    def unload_idle_models(self, idle_s: float = DEFAULT_MODEL_IDLE_UNLOAD_SECONDS) -> bool:
        """Unload ONNX models if they have been idle for at least `idle_s` seconds."""
        if not self.is_loaded or idle_s < 0:
            return False
        last = self._last_used_monotonic
        if last is None or (float(self._monotonic()) - last) >= float(idle_s):
            return self.unload_models()
        return False

    def _ensure_loaded(self) -> None:
        if self._recognizer is not None:
            self._last_used_monotonic = float(self._monotonic())
            return
        import sherpa_onnx

        status = sensevoice_model_status(self.models_dir)
        if not status["sensevoice_ready"]:
            raise FileNotFoundError(
                f"SenseVoice-Small model not found under {self.models_dir}. "
                "Run `uv run context-collectors download-asr-models` first."
            )
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=status["model_path"],
            tokens=status["tokens_path"],
            num_threads=self.num_threads,
            sample_rate=16000,
            language=self.language,
            use_itn=self.use_itn,
            provider="cpu",
        )
        if status["silero_vad_ready"]:
            cfg = sherpa_onnx.VadModelConfig()
            cfg.silero_vad.model = status["vad_path"]
            cfg.silero_vad.threshold = self.vad_threshold
            cfg.silero_vad.min_silence_duration = self.min_silence_duration
            cfg.silero_vad.min_speech_duration = self.min_speech_duration
            cfg.silero_vad.max_speech_duration = self.max_speech_duration
            cfg.silero_vad.window_size = 512
            cfg.sample_rate = 16000
            cfg.num_threads = 1
            self._vad_config = cfg
            self._speaker_extractor = speaker_turns.load_extractor(self.models_dir, self.num_threads)
        self._last_used_monotonic = float(self._monotonic())

    def _segment_with_vad(self, samples: Any, sr: int) -> list[tuple[float, float, Any]]:
        """Slice waveform into speech chunks via Silero-VAD, or fixed 20s windows if VAD absent."""
        if self._vad_config is None:
            win = 20 * sr
            out = []
            for start_i in range(0, len(samples), win):
                chunk = samples[start_i : start_i + win]
                if len(chunk) >= sr // 4:
                    out.append((start_i / sr, (start_i + len(chunk)) / sr, chunk))
            return out

        import sherpa_onnx

        vad = sherpa_onnx.VoiceActivityDetector(self._vad_config, buffer_size_in_seconds=120)
        window = self._vad_config.silero_vad.window_size
        segments: list[tuple[float, float, Any]] = []
        total = len(samples)
        for idx in range(0, total, window):
            chunk = samples[idx : idx + window]
            if len(chunk) < window:
                import numpy as np

                padded = np.zeros(window, dtype=np.float32)
                padded[: len(chunk)] = chunk
                vad.accept_waveform(padded)
            else:
                vad.accept_waveform(chunk)
            while not vad.empty():
                seg = vad.front
                seg_samples = seg.samples
                start_s = seg.start / sr
                end_s = (seg.start + len(seg_samples)) / sr
                segments.append((start_s, end_s, seg_samples))
                vad.pop()
        vad.flush()
        while not vad.empty():
            seg = vad.front
            seg_samples = seg.samples
            start_s = seg.start / sr
            end_s = (seg.start + len(seg_samples)) / sr
            segments.append((start_s, end_s, seg_samples))
            vad.pop()
        return segments

    def transcribe_file(self, audio_path: Path) -> ASRResult:
        t0 = time.perf_counter()
        try:
            self._ensure_loaded()
        except Exception as exc:
            # No input file has been opened. Even a partial native library load
            # is a dependency failure, not evidence of damaged audio.
            self.unload_models()
            if isinstance(exc, (FileNotFoundError, PermissionError, ImportError, MemoryError)):
                raise
            raise ASRDependencyError("Local ASR model initialization failed") from exc
        try:
            samples, sr = decode_audio_to_pcm16k(audio_path)
            audio_seconds = len(samples) / float(sr) if sr > 0 else 0.0

            # Skip near-zero digital silence immediately
            if len(samples) < sr // 5 or float(max(abs(samples.min()), abs(samples.max()))) < 1e-4:
                del samples
                return ASRResult(
                    text="",
                    spans=[],
                    engine=self.engine_name,
                    audio_seconds=round(audio_seconds, 2),
                    speech_seconds=0.0,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000),
                )

            vad_segments = self._segment_with_vad(samples, sr)
            snr_db = estimate_snr_db(samples, sr, vad_segments) if self._vad_config is not None else None
            # Release the full raw float32 waveform immediately once VAD slices and SNR are computed.
            del samples
            vad_queue: deque[tuple[float, float, Any]] = deque(vad_segments)
            del vad_segments

            spans: list[ASRSpan] = []
            speech_seconds = 0.0
            detected_langs: set[str] = set()
            turns = speaker_turns.AnonymousTurns(self._speaker_extractor)

            while vad_queue:
                start_s, end_s, seg_samples = vad_queue.popleft()
                dur = max(0.0, end_s - start_s)
                speech_seconds += dur
                stream = self._recognizer.create_stream()
                stream.accept_waveform(sr, seg_samples)
                self._recognizer.decode_stream(stream)
                res = stream.result
                txt = str(getattr(res, "text", "") or "").strip()
                lang = str(getattr(res, "lang", "") or "").strip()
                if lang:
                    detected_langs.add(lang.strip("<>|"))
                if txt:
                    slot = turns.identify(seg_samples, sr)
                    spans.append(ASRSpan(start=start_s, end=end_s, text=txt, speaker_slot=slot))
                del seg_samples

            full_text = " ".join(s.text for s in spans).strip()
            locale = ",".join(sorted(detected_langs)) if detected_langs else (self.language or "auto")
            return ASRResult(
                text=full_text,
                spans=spans,
                engine=self.engine_name,
                locale=locale,
                audio_seconds=round(audio_seconds, 2),
                speech_seconds=round(speech_seconds, 2),
                snr_db=snr_db,
                elapsed_ms=round((time.perf_counter() - t0) * 1000),
            )
        finally:
            if self.is_loaded:
                self._last_used_monotonic = float(self._monotonic())
