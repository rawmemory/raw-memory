"""Ephemeral within-file speaker clustering for optional 3D-Speaker installations.

The only output is anonymous turn numbers. No voiceprint database is loaded,
created or consulted. A number has meaning only within the current recording.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any

MODEL_NAME = "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx"
MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    + MODEL_NAME
)
MODEL_SHA256 = "f1ee61be04000b50392a63442e5dd9feaea7e81dddd494d3647cf1c3d88a1498"


def model_verified(root: Path) -> bool:
    path = root / MODEL_NAME
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest() == MODEL_SHA256
    except OSError:
        return False


def load_extractor(root: Path, threads: int) -> Any:
    if not model_verified(root):
        return None
    try:
        import sherpa_onnx

        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(root / MODEL_NAME), num_threads=threads, provider="cpu"
        )
        return sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _unit(vector: Any) -> list[float] | None:
    if not 1 <= len(vector) <= 4096:
        return None
    magnitude = math.sqrt(sum(float(v) ** 2 for v in vector))
    if not math.isfinite(magnitude) or magnitude <= 1e-9:
        return None
    return [float(v) / magnitude for v in vector]


class AnonymousTurns:
    """Use conservative cosine thresholds and abstain in the ambiguous band."""

    def __init__(self, extractor: Any):
        self._extractor = extractor
        self._centers: list[list[float]] = []

    def identify(self, samples: Any, sample_rate: int) -> int | None:
        if not self._extractor or sample_rate != 16_000 or len(samples) < sample_rate * 0.8:
            return None
        try:
            stream = self._extractor.create_stream()
            stream.accept_waveform(sample_rate, samples)
            stream.input_finished()
            if not self._extractor.is_ready(stream):
                return None
            vector = _unit(self._extractor.compute(stream))
            if vector is None or any(len(c) != len(vector) for c in self._centers):
                return None
            similarities = sorted(
                (
                    (sum(v * c for v, c in zip(vector, center, strict=True)), idx)
                    for idx, center in enumerate(self._centers)
                ),
                reverse=True,
            )
            if not similarities or similarities[0][0] < 0.28:
                if len(self._centers) >= 16:
                    return None
                self._centers.append(vector)
                return len(self._centers)
            similarity, idx = similarities[0]
            if similarity < 0.45 or (
                len(similarities) > 1 and similarity - similarities[1][0] < 0.08
            ):
                return None
            center = _unit([a + b for a, b in zip(self._centers[idx], vector, strict=True)])
            if center is not None:
                self._centers[idx] = center
            return idx + 1
        except (AttributeError, ValueError, TypeError, RuntimeError, ArithmeticError, OSError):
            # Missing speaker evidence should withhold identity, never the ASR.
            return None
