from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.multimodal.transcription import VideoTranscriptionError, VideoTranscriptionService


class FakeTranscriber:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, str | None]] = []

    def transcribe(self, video_path: Path, language: str | None = None) -> str:
        self.calls.append((video_path, language))
        assert video_path.read_bytes() == b"video bytes"
        return "Bangkok rent is expensive, but visa processing is convenient."


def test_video_transcription_persists_artifacts_and_runs_migration_analysis(tmp_path: Path):
    transcriber = FakeTranscriber()
    received: list[str] = []

    def analyze(text: str) -> dict:
        received.append(text)
        return {"normalized_text": text.lower(), "results": [{"method": "sentiment", "label": "neutral"}]}

    service = VideoTranscriptionService(tmp_path, analyze, transcriber=transcriber, max_upload_bytes=100)
    payload = service.process_upload(
        b"video bytes",
        "../../Interview 01.MP4",
        media_type="video/mp4",
        language="ru",
    )

    assert payload["filename"] == "Interview_01.MP4"
    assert payload["language"] == "ru"
    assert payload["transcript"].startswith("Bangkok")
    assert payload["migration_analysis"]["results"][0]["method"] == "sentiment"
    assert received == [payload["transcript"]]
    assert transcriber.calls[0][1] == "ru"

    transcript_path = Path(payload["artifacts"]["transcript"])
    metadata_path = Path(payload["artifacts"]["metadata"])
    assert transcript_path.read_text(encoding="utf-8") == payload["transcript"]
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    assert metadata["filename"] == payload["filename"]
    assert metadata["bytes"] == len(b"video bytes")


@pytest.mark.parametrize("filename", ["notes.txt", "program.exe", "no-extension"])
def test_video_transcription_rejects_unsupported_formats(tmp_path: Path, filename: str):
    service = VideoTranscriptionService(tmp_path, lambda text: {}, transcriber=FakeTranscriber(), max_upload_bytes=100)

    with pytest.raises(VideoTranscriptionError, match="Unsupported video format"):
        service.process_upload(b"video bytes", filename)


def test_video_transcription_rejects_oversized_upload_before_writing(tmp_path: Path):
    service = VideoTranscriptionService(tmp_path, lambda text: {}, transcriber=FakeTranscriber(), max_upload_bytes=3)

    with pytest.raises(VideoTranscriptionError, match="exceeds"):
        service.process_upload(b"video bytes", "clip.mp4")

    assert not (tmp_path / "multimodal").exists()
