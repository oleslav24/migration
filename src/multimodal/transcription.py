from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Protocol


DEFAULT_MAX_UPLOAD_BYTES = 500 * 1024 * 1024
SUPPORTED_VIDEO_EXTENSIONS = frozenset({".avi", ".m4v", ".mkv", ".mov", ".mp4", ".webm"})


class VideoTranscriptionError(RuntimeError):
    """A user-facing error while accepting or transcribing a media upload."""


class VideoTranscriptionUnavailable(VideoTranscriptionError):
    """The optional local transcription runtime is not installed or configured."""


class Transcriber(Protocol):
    def transcribe(self, video_path: Path, language: str | None = None) -> str:
        """Return the speech transcript for a saved video file."""


class WhisperTranscriber:
    """Lazy Faster-Whisper adapter so the base project has no model startup cost."""

    def __init__(self, model_name: str | None = None, device: str | None = None, compute_type: str | None = None) -> None:
        self.model_name = model_name or os.environ.get("MIGRATION_WHISPER_MODEL", "base")
        self.device = device or os.environ.get("MIGRATION_WHISPER_DEVICE", "auto")
        self.compute_type = compute_type or os.environ.get("MIGRATION_WHISPER_COMPUTE_TYPE", "int8")
        self._model: Any | None = None
        self._lock = threading.Lock()

    def transcribe(self, video_path: Path, language: str | None = None) -> str:
        model = self._get_model()
        try:
            segments, _ = model.transcribe(str(video_path), language=language or None)
            transcript = " ".join(str(segment.text).strip() for segment in segments).strip()
        except Exception as exc:  # pragma: no cover - depends on local decoder/model runtime
            raise VideoTranscriptionError(f"Unable to transcribe the video: {exc}") from exc
        if not transcript:
            raise VideoTranscriptionError("No speech was detected in the uploaded video.")
        return transcript

    def _get_model(self) -> Any:
        with self._lock:
            if self._model is not None:
                return self._model
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise VideoTranscriptionUnavailable(
                    "Video transcription is not installed. Run 'pip install -r requirements-multimodal.txt'."
                ) from exc
            try:
                self._model = WhisperModel(
                    self.model_name,
                    device=self.device,
                    compute_type=self.compute_type,
                )
            except Exception as exc:  # pragma: no cover - depends on local model runtime
                raise VideoTranscriptionUnavailable(
                    f"Could not load Faster-Whisper model '{self.model_name}': {exc}"
                ) from exc
            return self._model


def configured_max_upload_bytes() -> int:
    raw = os.environ.get("MIGRATION_VIDEO_MAX_BYTES", str(DEFAULT_MAX_UPLOAD_BYTES))
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_UPLOAD_BYTES
    return max(1, value)


class VideoTranscriptionService:
    """Persist a video, transcribe it locally, and run project-native text analysis."""

    def __init__(
        self,
        runtime_root: Path,
        text_analyzer: Callable[[str], dict[str, Any]],
        transcriber: Transcriber | None = None,
        max_upload_bytes: int | None = None,
    ) -> None:
        self.runtime_root = runtime_root.resolve()
        self.text_analyzer = text_analyzer
        self.transcriber = transcriber or WhisperTranscriber()
        self.max_upload_bytes = max_upload_bytes if max_upload_bytes is not None else configured_max_upload_bytes()

    def process_upload(
        self,
        content: bytes,
        original_filename: str,
        media_type: str = "",
        language: str | None = None,
    ) -> dict[str, Any]:
        if not content:
            raise VideoTranscriptionError("The uploaded video is empty.")
        if len(content) > self.max_upload_bytes:
            raise VideoTranscriptionError(
                f"The uploaded video exceeds the {self.max_upload_bytes // (1024 * 1024)} MiB limit."
            )

        filename = _safe_filename(original_filename)
        suffix = Path(filename).suffix.lower()
        if suffix not in SUPPORTED_VIDEO_EXTENSIONS:
            extensions = ", ".join(sorted(SUPPORTED_VIDEO_EXTENSIONS))
            raise VideoTranscriptionError(f"Unsupported video format '{suffix or 'unknown'}'. Use: {extensions}.")

        upload_id = uuid.uuid4().hex
        upload_dir = self.runtime_root / "multimodal" / "uploads"
        artifact_dir = self.runtime_root / "multimodal" / "artifacts"
        upload_dir.mkdir(parents=True, exist_ok=True)
        artifact_dir.mkdir(parents=True, exist_ok=True)

        video_path = upload_dir / f"{upload_id}_{filename}"
        video_path.write_bytes(content)
        transcript = self.transcriber.transcribe(video_path, language=_normalize_language(language))
        migration_analysis = self.text_analyzer(transcript)

        transcript_path = artifact_dir / f"{upload_id}.txt"
        metadata_path = artifact_dir / f"{upload_id}.json"
        transcript_path.write_text(transcript, encoding="utf-8")
        metadata = {
            "id": upload_id,
            "filename": filename,
            "media_type": media_type or "application/octet-stream",
            "language": _normalize_language(language),
            "created_at": datetime.now(UTC).isoformat(),
            "video_path": str(video_path),
            "transcript_path": str(transcript_path),
            "bytes": len(content),
            "migration_analysis": migration_analysis,
        }
        metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")

        return {
            "id": upload_id,
            "filename": filename,
            "language": metadata["language"],
            "transcript": transcript,
            "migration_analysis": migration_analysis,
            "artifacts": {
                "transcript": str(transcript_path),
                "metadata": str(metadata_path),
            },
        }


def _safe_filename(value: str) -> str:
    basename = Path(value or "video.mp4").name.strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", basename).strip("._")
    if not cleaned:
        return "video.mp4"
    return cleaned[:180]


def _normalize_language(value: str | None) -> str | None:
    language = (value or "").strip().lower()
    if not language or language == "auto":
        return None
    if not re.fullmatch(r"[a-z]{2,3}", language):
        raise VideoTranscriptionError("Language must be 'auto' or a two/three-letter code.")
    return language
