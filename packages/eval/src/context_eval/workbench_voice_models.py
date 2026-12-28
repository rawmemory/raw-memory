"""Local, explicit and cancellable model installation. Never reads recordings."""

from __future__ import annotations

import errno
import threading
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict

from context_collectors.audio import asr


class ModelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Literal["transcription", "speaker"] = "transcription"


class _Cancelled(Exception):
    pass


class VoiceModels:
    def __init__(self, router: APIRouter, root: Path):
        self.root = asr.default_models_dir(root)
        self.lock = threading.Lock()
        self.worker: threading.Thread | None = None
        self.cancel = threading.Event()
        self.stage = "idle"
        self.done = self.total = 0
        self.error = ""
        self.model = "transcription"
        base = "/api/channels/voice/asr-models"
        router.get(base)(self.snapshot)
        router.post(base + "/download")(self.start)
        router.post(base + "/cancel")(self.stop)

    @staticmethod
    def _remaining(status: dict[str, Any]) -> int:
        return (0 if status["sensevoice_ready"] else asr.SENSEVOICE_BYTES) + (
            0 if status["silero_vad_ready"] else asr.VAD_BYTES
        )

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            status = asr.sensevoice_model_status(self.root)
            remaining = self._remaining(status)
            ready = status["sherpa_onnx_installed"] and not remaining
            return {
                **status,
                "ready": ready,
                "estimated_bytes": remaining,
                "installed_bytes": asr.SENSEVOICE_INSTALLED_BYTES + asr.VAD_BYTES,
                "temporary_bytes": remaining + (
                    0 if status["sensevoice_ready"] else asr.SENSEVOICE_INSTALLED_BYTES
                ),
                "speaker_bytes": asr.SPEAKER_BYTES,
                "model": self.model,
                "running": self.worker is not None,
                "stage": self.stage,
                "bytes_downloaded": self.done,
                "total_bytes": self.total,
                "percent": 100 if self.stage == "complete" else min(99, 100 * self.done // max(1, self.total)),
                "error": self.error,
            }

    def start(self, body: ModelRequest | None = None) -> dict[str, Any]:
        with self.lock:
            if self.worker is None:
                status = asr.sensevoice_model_status(self.root)
                self.total = self._remaining(status)
                self.done = 0
                self.model = body.model if body else "transcription"
                self.cancel.clear()
                self.error = ""
                if self.model == "speaker" and self.total:
                    self.stage, self.error = "failed", "请先下载离线转写模型。"
                elif self.model == "speaker" and status["speaker_model_present"] or self.model == "transcription" and not self.total:
                    self.stage = "complete"
                else:
                    if self.model == "speaker":
                        self.total = asr.SPEAKER_BYTES
                    self.stage = "starting"
                    self.worker = threading.Thread(target=self._run, daemon=True, name="voice-models")
                    try:
                        self.worker.start()
                    except RuntimeError:
                        self.worker = None
                        self.stage, self.error = "failed", "暂时无法启动下载，请重试。"
        return self.snapshot()

    def shutdown(self) -> threading.Thread | None:
        with self.lock:
            if self.worker and self.stage != "install":
                self.cancel.set()
                self.stage = "cancelling"
            return self.worker

    def stop(self) -> dict[str, Any]:
        self.shutdown()
        return self.snapshot()

    def _progress(self, stage: str, done: int) -> None:
        with self.lock:
            if self.cancel.is_set():
                raise _Cancelled
            self.stage, self.done = stage, done

    def _run(self) -> None:
        stage, error = "complete", ""
        try:
            asr.ensure_sensevoice_models(
                self.root, speaker_model=self.model == "speaker", progress=self._progress,
            )
        except _Cancelled:
            stage = "cancelled"
        except ValueError:
            stage, error = "failed", "模型来源或文件校验未通过，请检查网络后重试。"
        except OSError as exc:
            stage = "failed"
            error = {
                errno.ENOSPC: "磁盘空间不足，请腾出空间后重试。",
                errno.EACCES: "模型目录无法写入，请检查权限。",
            }.get(exc.errno, "下载未完成，请检查网络后重试。")
        except Exception:
            stage, error = "failed", "无法安装模型，请重试。"
        finally:
            with self.lock:
                if self.cancel.is_set():
                    stage, error = "cancelled", ""
                self.stage, self.error = stage, error
                self.worker = None
