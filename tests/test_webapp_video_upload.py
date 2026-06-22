from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import src.webapp.app as webapp_module


class StubVideoService:
    max_upload_bytes = 1024

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def process_upload(self, content: bytes, original_filename: str, media_type: str, language: str) -> dict:
        self.calls.append(
            {
                "content": content,
                "original_filename": original_filename,
                "media_type": media_type,
                "language": language,
            }
        )
        return {"filename": original_filename, "transcript": "Bangkok visa discussion", "migration_analysis": {"results": []}}


def test_video_upload_route_passes_bytes_and_metadata(monkeypatch):
    service = StubVideoService()
    monkeypatch.setattr(webapp_module, "VIDEO_TRANSCRIPTIONS", service)
    server = ThreadingHTTPServer(("127.0.0.1", 0), webapp_module.WebHandler)
    thread = threading.Thread(target=server.handle_request)
    thread.start()

    connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    connection.request(
        "POST",
        "/api/video-transcript",
        body=b"video bytes",
        headers={
            "Content-Type": "video/mp4",
            "X-File-Name": "Interview%2001.mp4",
            "X-Transcript-Language": "ru",
        },
    )
    response = connection.getresponse()
    payload = json.loads(response.read().decode("utf-8"))
    connection.close()
    thread.join(timeout=5)
    server.server_close()

    assert response.status == 201
    assert payload["filename"] == "Interview 01.mp4"
    assert service.calls == [
        {
            "content": b"video bytes",
            "original_filename": "Interview 01.mp4",
            "media_type": "video/mp4",
            "language": "ru",
        }
    ]
