from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pandas as pd
import yaml

from src.data_loader import _load_line_parsed_csv, _needs_line_parser
from src.agents.experiment_registry import load_registry
from src.agents.place_perception_agent import classify_place_perception
from src.language import detect_language
from src.migration_drivers import classify_migration_driver
from src.multimodal import VideoTranscriptionError, VideoTranscriptionService, VideoTranscriptionUnavailable
from src.preprocess import clean_text, fix_encoding
from src.sentiment import classify_sentiment
from src.toponyms import TOPONYM_META, extract_toponyms


ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = Path(__file__).resolve().parent / "static"
RUNTIME_ROOT = Path(os.environ.get("MIGRATION_RUNTIME_ROOT", str(ROOT / "tmp_write_check"))).resolve()
RUNS_DIR = RUNTIME_ROOT / "web_runs"
RUNS: dict[str, dict] = {}
VIDEO_TRANSCRIPTIONS = VideoTranscriptionService(
    RUNTIME_ROOT,
    text_analyzer=lambda text: method_sample_payload(text),
)


def _allowed_roots() -> list[Path]:
    roots = [
        (ROOT / "data").resolve(),
        (ROOT / "DS").resolve(),
        (ROOT / "queries").resolve(),
        (ROOT / "docs").resolve(),
        (ROOT / "experiments").resolve(),
        RUNTIME_ROOT,
    ]
    unique: list[Path] = []
    seen: set[str] = set()
    for item in roots:
        key = str(item)
        if key not in seen:
            unique.append(item)
            seen.add(key)
    return unique

PRESET_COMMANDS = {
    "pipeline_default": {
        "label": "Run full pipeline",
        "command": ["python", "-B", "-m", "src.webapp.runner", "pipeline-full"],
        "description": "Runs the full Telegram + YouTube corpus with local hash embeddings into a run-specific output directory.",
    },
    "pipeline_smoke": {
        "label": "Run smoke pipeline",
        "command": ["python", "-B", "-m", "src.webapp.runner", "pipeline-smoke"],
        "description": "Fast hash-backend smoke run for pipeline export validation.",
    },
    "youtube_sample": {
        "label": "Run YouTube sample",
        "command": ["python", "-B", "-m", "src.webapp.runner", "youtube-sample"],
        "description": "Runs 2,000 YouTube comments through the pipeline with hash embeddings.",
    },
    "discovery_search": {
        "label": "Run article discovery",
        "command": [
            "python",
            "-B",
            "-m",
            "src.discovery.cli",
            "search",
            "--config",
            "config.yaml",
            "--queries",
            "queries/article_discovery_queries.yaml",
        ],
        "description": "Queries Crossref/OpenAlex/arXiv/Semantic Scholar and refreshes data/discovery outputs.",
    },
    "literature_summarize_all": {
        "label": "Run literature summaries",
        "command": ["python", "-B", "-m", "src.webapp.runner", "literature-summaries"],
        "description": "Builds extractive summaries from the local literature index if it exists.",
    },
}

AGENT_RUNNERS = {"analyze-corpus", "toponym-agent", "place-perception", "sampling-coding", "migration-narrative", "literature-bridge", "research-story-e2e"}


class WebHandler(SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        super().end_headers()

    def translate_path(self, path: str) -> str:
        parsed = urlparse(path)
        if parsed.path == "/":
            return str(STATIC_DIR / "index.html")
        return str(STATIC_DIR / parsed.path.lstrip("/"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/summary":
            self._json(summary_payload())
        elif parsed.path == "/api/table":
            params = parse_qs(parsed.query)
            self._json(table_payload(
                params.get("path", [""])[0],
                params.get("q", [""])[0],
                _safe_int(params.get("limit", ["100"])[0], default=100, minimum=1, maximum=500),
            ))
        elif parsed.path == "/api/runs":
            self._json({"runs": sorted(RUNS.values(), key=lambda item: item["created_at"], reverse=True)})
        elif parsed.path == "/api/run-compare":
            params = parse_qs(parsed.query)
            self._json(compare_run_manifests(params.get("a", [""])[0], params.get("b", [""])[0]))
        elif parsed.path == "/api/run-comparison-candidates":
            params = parse_qs(parsed.query)
            self._json(
                run_comparison_candidates(
                    params.get("experiment_id", [""])[0],
                    params.get("run_id", [""])[0],
                    _safe_int(params.get("limit", ["6"])[0], default=6, minimum=1, maximum=30),
                )
            )
        elif parsed.path == "/api/run-series":
            params = parse_qs(parsed.query)
            self._json(
                run_series_snapshot(
                    params.get("experiment_id", [""])[0],
                    params.get("run_id", [""])[0],
                    _safe_int(params.get("limit", ["5"])[0], default=5, minimum=1, maximum=10),
                )
            )
        elif parsed.path == "/api/hypothesis-sessions":
            params = parse_qs(parsed.query)
            self._json(
                hypothesis_sessions_snapshot(
                    params.get("experiment_id", [""])[0],
                    params.get("run_id", [""])[0],
                    _safe_int(params.get("session_limit", ["6"])[0], default=6, minimum=1, maximum=20),
                    _safe_int(params.get("run_limit", ["5"])[0], default=5, minimum=1, maximum=10),
                )
            )
        elif parsed.path == "/api/hypothesis-matrix":
            params = parse_qs(parsed.query)
            self._json(
                hypothesis_matrix_snapshot(
                    params.get("experiment_id", [""])[0],
                    params.get("run_id", [""])[0],
                    _safe_int(params.get("session_limit", ["8"])[0], default=8, minimum=1, maximum=20),
                    _safe_int(params.get("run_limit", ["5"])[0], default=5, minimum=1, maximum=10),
                )
            )
        elif parsed.path == "/api/hypothesis-compare":
            params = parse_qs(parsed.query)
            self._json(
                hypothesis_compare_snapshot(
                    params.get("experiment_id", [""])[0],
                    params.get("a", [""])[0],
                    params.get("b", [""])[0],
                    params.get("run_id", [""])[0],
                    _safe_int(params.get("run_limit", ["5"])[0], default=5, minimum=1, maximum=10),
                )
            )
        elif parsed.path == "/api/hypothesis-outcomes":
            params = parse_qs(parsed.query)
            self._json(
                hypothesis_outcomes_snapshot(
                    params.get("experiment_id", [""])[0],
                    params.get("run_id", [""])[0],
                    _safe_int(params.get("session_limit", ["8"])[0], default=8, minimum=1, maximum=20),
                    _safe_int(params.get("run_limit", ["5"])[0], default=5, minimum=1, maximum=10),
                    _safe_int(params.get("top_n", ["5"])[0], default=5, minimum=1, maximum=20),
                )
            )
        elif parsed.path == "/api/run-log":
            params = parse_qs(parsed.query)
            self._text(read_run_log(params.get("id", [""])[0]))
        elif parsed.path == "/api/report":
            params = parse_qs(parsed.query)
            self._text(read_report(params.get("path", [""])[0]))
        elif parsed.path == "/api/evidence":
            params = parse_qs(parsed.query)
            self._json(evidence_payload(
                params.get("path", [""])[0],
                {
                    "source": params.get("source", [""])[0],
                    "toponym": params.get("toponym", [""])[0],
                    "sentiment": params.get("sentiment", [""])[0],
                    "driver": params.get("driver", [""])[0],
                    "topic": params.get("topic", [""])[0],
                    "text": params.get("text", [""])[0],
                },
                _safe_int(params.get("limit", ["100"])[0], default=100, minimum=1, maximum=500),
            ))
        else:
            super().do_GET()

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/video-transcript":
            try:
                content = self._read_video_upload()
                payload = VIDEO_TRANSCRIPTIONS.process_upload(
                    content,
                    original_filename=unquote(self.headers.get("X-File-Name", "video.mp4")),
                    media_type=self.headers.get("Content-Type", "").split(";", maxsplit=1)[0],
                    language=self.headers.get("X-Transcript-Language", ""),
                )
            except VideoTranscriptionUnavailable as exc:
                self._json({"error": str(exc)}, status=503)
            except VideoTranscriptionError as exc:
                self._json({"error": str(exc)}, status=422)
            except ValueError as exc:
                self._json({"error": str(exc)}, status=400)
            except OSError as exc:
                self._json({"error": f"Unable to save video artifacts: {exc}"}, status=500)
            else:
                self._json(payload, status=201)
            return
        if parsed.path == "/api/method-sample":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(method_sample_payload(str(payload.get("text") or "")))
            return
        if parsed.path == "/api/report-bundle":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_report_bundle(payload))
            return
        if parsed.path == "/api/run-packet":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_run_packet(payload))
            return
        if parsed.path == "/api/research-brief":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_research_brief(payload))
            return
        if parsed.path == "/api/run-comparison":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_run_comparison(payload))
            return
        if parsed.path == "/api/run-series":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_run_series(payload))
            return
        if parsed.path == "/api/hypothesis-session":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_hypothesis_session_packet(payload))
            return
        if parsed.path == "/api/hypothesis-matrix":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_hypothesis_matrix_packet(payload))
            return
        if parsed.path == "/api/hypothesis-compare":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_hypothesis_compare_packet(payload))
            return
        if parsed.path == "/api/hypothesis-outcomes":
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            self._json(build_hypothesis_outcomes_packet(payload))
            return
        if parsed.path != "/api/run":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        experiment = payload.get("experiment")
        params = payload.get("params") or {}
        if experiment:
            try:
                self._json(start_experiment_run(experiment, params), status=202)
            except Exception as exc:
                self._json({"error": str(exc)}, status=500)
            return
        self.send_error(400, "Registry experiment is required")

    def _json(self, payload: dict, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_video_upload(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ValueError("Content-Length header is required for video uploads.")
        try:
            content_length = int(raw_length)
        except ValueError as exc:
            raise ValueError("Content-Length must be an integer.") from exc
        if content_length < 1:
            raise ValueError("The uploaded video is empty.")
        if content_length > VIDEO_TRANSCRIPTIONS.max_upload_bytes:
            limit_mib = VIDEO_TRANSCRIPTIONS.max_upload_bytes // (1024 * 1024)
            raise ValueError(f"The uploaded video exceeds the {limit_mib} MiB limit.")
        content = self.rfile.read(content_length)
        if len(content) != content_length:
            raise ValueError("The video upload ended before all bytes were received.")
        return content

    def _text(self, value: str, status: int = 200) -> None:
        data = value.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def summary_payload() -> dict:
    config = _read_yaml(ROOT / "config.yaml")
    experiments = _registry_payload()
    files = {
        "pipeline": _csv_info(ROOT / "data" / "output"),
        "discovery": _csv_info(ROOT / "data" / "discovery"),
        "literature_summaries": _file_info(ROOT / "data" / "output" / "literature_summaries", {".md", ".json"}),
    }
    coding_workflow = _coding_workflow_payload()
    charts = {
        "topics": _chart_from_csv(ROOT / "data" / "output" / "topic_distribution.csv", "topic_id", "count"),
        "drivers": _chart_from_csv(ROOT / "data" / "output" / "migration_driver_distribution.csv", "migration_driver", "count"),
        "toponyms": _chart_from_csv(ROOT / "data" / "output" / "toponym_frequency.csv", "toponym", "count", limit=10),
        "discovery_sources": _value_counts(ROOT / "data" / "discovery" / "candidates.csv", "source"),
        "selected_sources": _value_counts(ROOT / "data" / "discovery" / "selected_articles.csv", "source"),
    }
    return {
        "config": {
            "input_path": config.get("input_path"),
            "input_paths": config.get("input_paths", []),
            "output_dir": config.get("output_dir"),
            "literature_index_dir": config.get("literature", {}).get("index_dir"),
            "discovery_output_dir": config.get("discovery", {}).get("output_dir"),
        },
        "files": files,
        "agent_files": _agent_file_info(),
        "experiment_outputs": _experiment_outputs_payload(experiments),
        "project_state": _project_state(config, files, experiments),
        "methods": _methods_payload(config),
        "coding_workflow": coding_workflow,
        "run_manifests": _run_manifests_payload(),
        "safety": _safety_payload(),
        "charts": charts,
        "presets": {},
        "experiments": experiments,
    }


def table_payload(path_value: str, query: str = "", limit: int = 100) -> dict:
    path = _safe_data_path(path_value)
    if path is None or not path.exists() or path.suffix.lower() != ".csv":
        return {"columns": [], "rows": [], "error": "CSV not found or path is not allowed"}
    try:
        frame, scanned_rows = _read_preview_csv(path, query, limit)
    except Exception as exc:
        return {"columns": [], "rows": [], "error": str(exc)}
    return {
        "columns": frame.columns.tolist(),
        "rows": frame.fillna("").astype(str).to_dict(orient="records"),
        "path": str(path.relative_to(ROOT)),
        "query": query,
        "limit": limit,
        "returned_rows": len(frame),
        "scanned_rows": scanned_rows,
        "size": path.stat().st_size,
    }


def _read_preview_csv(path: Path, query: str, limit: int) -> tuple[pd.DataFrame, int]:
    value = query.strip().lower()
    if _needs_line_parser(path):
        return _read_line_parsed_preview(path, value, limit)
    if not value:
        frame = pd.read_csv(path, nrows=limit)
        return frame, len(frame)

    frames: list[pd.DataFrame] = []
    scanned_rows = 0
    for chunk in pd.read_csv(path, chunksize=5000):
        scanned_rows += len(chunk)
        mask = chunk.fillna("").astype(str).apply(lambda column: column.str.lower().str.contains(value, regex=False)).any(axis=1)
        matched = chunk.loc[mask]
        if not matched.empty:
            frames.append(matched)
        if sum(len(frame) for frame in frames) >= limit:
            break
    if not frames:
        columns = pd.read_csv(path, nrows=0).columns
        return pd.DataFrame(columns=columns), scanned_rows
    return pd.concat(frames, ignore_index=True).head(limit), scanned_rows


def _read_line_parsed_preview(path: Path, query: str, limit: int) -> tuple[pd.DataFrame, int]:
    frames: list[pd.DataFrame] = []
    scanned_rows = 0
    source = _source_from_name(path.name)
    for chunk in _load_line_parsed_csv(path, source, chunk_size=5000):
        scanned_rows += len(chunk)
        if query:
            mask = chunk.fillna("").astype(str).apply(lambda column: column.str.lower().str.contains(query, regex=False)).any(axis=1)
            chunk = chunk.loc[mask]
        if not chunk.empty:
            frames.append(chunk)
        if sum(len(frame) for frame in frames) >= limit:
            break
    if not frames:
        return pd.DataFrame(), scanned_rows
    return pd.concat(frames, ignore_index=True).head(limit), scanned_rows


def method_sample_payload(text: str) -> dict:
    config = _read_yaml(ROOT / "config.yaml")
    normalized = clean_text(fix_encoding(text)).lower()
    if not normalized:
        return {"error": "Text is empty.", "input": text, "normalized_text": ""}
    toponyms = extract_toponyms(normalized)
    return {
        "input": text,
        "normalized_text": normalized,
        "results": [
            {
                "method": "language_detection",
                "label": detect_language(normalized, config.get("language_detection", {})),
                "confidence": "heuristic",
                "evidence": normalized[:240],
            },
            {
                "method": "sentiment",
                "label": classify_sentiment(normalized),
                "confidence": "heuristic",
                "evidence": normalized[:240],
            },
            {
                "method": "migration_drivers",
                "label": classify_migration_driver(normalized),
                "confidence": "keyword-match",
                "evidence": normalized[:240],
            },
            {
                "method": "toponyms",
                "label": ", ".join(toponyms) if toponyms else "none",
                "confidence": "dictionary-match",
                "evidence": [
                    {"toponym": item, "type": TOPONYM_META.get(item, {}).get("type"), "parent_city": TOPONYM_META.get(item, {}).get("parent_city")}
                    for item in toponyms
                ],
            },
            {
                "method": "place_perception",
                "label": classify_place_perception(normalized),
                "confidence": "keyword-match",
                "evidence": normalized[:240],
            },
        ],
    }


def evidence_payload(path_value: str, filters: dict[str, str] | None = None, limit: int = 100) -> dict:
    path = _safe_artifact_path(path_value)
    if path is None or not path.exists() or path.suffix.lower() not in {".csv", ".json"}:
        return {"columns": [], "rows": [], "error": "Evidence file not found or path is not allowed"}
    try:
        frame = _evidence_frame(path)
        filtered = _filter_evidence_frame(frame, filters or {}).head(limit)
    except Exception as exc:
        return {"columns": [], "rows": [], "error": str(exc)}
    return {
        "columns": filtered.columns.tolist(),
        "rows": filtered.fillna("").astype(str).to_dict(orient="records"),
        "path": str(path.relative_to(ROOT)),
        "total_rows": len(frame),
        "returned_rows": len(filtered),
        "filters": filters or {},
    }


def _evidence_frame(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        return pd.read_csv(path)
    data = json.loads(path.read_text(encoding="utf-8", errors="replace") or "{}")
    if isinstance(data, dict):
        items = data.get("evidence_items") or data.get("evidence") or data.get("items") or []
    elif isinstance(data, list):
        items = data
    else:
        items = []
    frame = pd.DataFrame(items)
    for column in frame.columns:
        frame[column] = frame[column].map(lambda value: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value)
    return frame


def _filter_evidence_frame(frame: pd.DataFrame, filters: dict[str, str]) -> pd.DataFrame:
    result = frame.copy()
    filter_columns = {
        "source": ["source", "source_path", "filename", "path"],
        "toponym": ["toponym", "toponyms", "parent_city"],
        "sentiment": ["sentiment"],
        "driver": ["migration_driver", "driver"],
        "topic": ["topic_id", "topic"],
        "text": ["text", "excerpt", "summary", "query"],
    }
    for key, columns in filter_columns.items():
        value = (filters.get(key) or "").strip().lower()
        if not value:
            continue
        existing = [column for column in columns if column in result]
        if not existing:
            result = result.iloc[0:0]
            break
        mask = result[existing].fillna("").astype(str).apply(lambda column: column.str.lower().str.contains(value, regex=False)).any(axis=1)
        result = result.loc[mask]
    return result


def start_run(preset: str) -> dict:
    runs_dir = _runs_dir()
    run_id = f"{int(time.time())}_{preset}"
    log_path = runs_dir / f"{run_id}.log"
    item = {
        "id": run_id,
        "preset": preset,
        "label": PRESET_COMMANDS[preset]["label"],
        "status": "running",
        "created_at": time.time(),
        "finished_at": None,
        "log_path": str(log_path.relative_to(ROOT)),
    }
    RUNS[run_id] = item
    thread = threading.Thread(target=_run_command, args=(run_id, PRESET_COMMANDS[preset]["command"], log_path), daemon=True)
    thread.start()
    return item


def start_experiment_run(experiment_id: str, params: dict | None = None) -> dict:
    experiment = _experiment_by_id(experiment_id)
    run_id = f"{int(time.time())}_{experiment_id}"
    log_path = _runs_dir() / f"{run_id}.log"
    item = {
        "id": run_id,
        "preset": experiment_id,
        "label": experiment["title"],
        "status": "running",
        "created_at": time.time(),
        "finished_at": None,
        "log_path": str(log_path.relative_to(ROOT)),
    }
    RUNS[run_id] = item
    command = ["python", "-B", "-m", "src.agents.cli", "run-experiment", "--id", experiment_id, "--params", json.dumps(params or {})]
    thread = threading.Thread(target=_run_command, args=(run_id, command, log_path), daemon=True)
    thread.start()
    return item


def _run_command(run_id: str, command: list[str], log_path: Path) -> None:
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    with log_path.open("w", encoding="utf-8", errors="replace") as handle:
        completed = subprocess.run(command, cwd=ROOT, stdout=handle, stderr=subprocess.STDOUT, text=True, env=env)
        code = completed.returncode
    RUNS[run_id]["status"] = "completed" if code == 0 else f"failed:{code}"
    RUNS[run_id]["finished_at"] = time.time()
    _snapshot_run_manifest(run_id)


def _snapshot_run_manifest(run_id: str) -> None:
    item = RUNS.get(run_id)
    if not item:
        return
    experiment_id = str(item.get("preset") or "").strip()
    if not experiment_id:
        return
    source = ROOT / "tmp_write_check" / "agent_experiments" / experiment_id / "run_manifest.json"
    if not source.exists() or source.name != "run_manifest.json":
        return
    try:
        data = json.loads(source.read_text(encoding="utf-8-sig", errors="replace") or "{}")
    except json.JSONDecodeError:
        return
    if not isinstance(data, dict):
        return
    data["_web_run"] = {
        "run_id": run_id,
        "status": item.get("status"),
        "created_at": item.get("created_at"),
        "finished_at": item.get("finished_at"),
        "captured_at": time.time(),
    }
    snapshot_dir = _runs_dir() / "manifests" / run_id
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    target = snapshot_dir / "run_manifest.json"
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    item["manifest_path"] = str(target.relative_to(ROOT))


def _runs_dir() -> Path:
    preferred = ROOT / "data" / "web_runs"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / ".write_check"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return preferred
    except OSError:
        fallback = ROOT / "tmp_write_check" / "web_runs"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def read_run_log(run_id: str) -> str:
    item = RUNS.get(run_id)
    if not item:
        return ""
    path = ROOT / item["log_path"]
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def read_report(path_value: str) -> str:
    path = _safe_report_path(path_value)
    if path is None or not path.exists() or path.suffix.lower() not in {".md", ".json"}:
        return "Report not found or path is not allowed."
    return path.read_text(encoding="utf-8", errors="replace")


def compare_run_manifests(path_a: str, path_b: str) -> dict:
    return _run_comparison(path_a, path_b)


def run_comparison_candidates(experiment_id: str, run_id: str = "", limit: int = 6) -> dict:
    exp_id = str(experiment_id or "").strip()
    if not exp_id:
        return {"error": "experiment_id is required", "experiment_id": "", "current": None, "baselines": []}
    manifests_all = [
        item
        for item in _run_manifests_payload()
        if item.get("experiment_id") == exp_id and not item.get("error")
    ]
    manifests_all.sort(key=lambda item: item.get("manifest_mtime") or 0.0, reverse=True)
    manifests_with_run = [item for item in manifests_all if str(item.get("run_id") or "").strip()]
    manifests = manifests_with_run if manifests_with_run else manifests_all
    if not manifests:
        return {"experiment_id": exp_id, "current": None, "baselines": [], "limit": max(limit, 1)}
    current = next((item for item in manifests if item.get("run_id") == run_id), manifests[0])
    baselines = [item for item in manifests if item.get("path") != current.get("path")]
    return {
        "experiment_id": exp_id,
        "current": _comparison_candidate_entry(current),
        "baselines": [_comparison_candidate_entry(item) for item in baselines[: max(limit, 1)]],
        "limit": max(limit, 1),
    }


RUN_SERIES_TABLES = [
    {"key": "toponym_frequency", "table": "toponym_frequency.csv", "label": "Toponym frequency"},
    {"key": "migration_drivers", "table": "migration_driver_distribution.csv", "label": "Migration drivers"},
    {"key": "sentiment_per_toponym", "table": "sentiment_per_toponym.csv", "label": "Sentiment per toponym"},
    {"key": "topics_per_toponym", "table": "topics_per_toponym.csv", "label": "Topics per toponym"},
]


def run_series_snapshot(experiment_id: str, run_id: str = "", limit: int = 5) -> dict:
    exp_id = str(experiment_id or "").strip()
    if not exp_id:
        return {"error": "experiment_id is required", "experiment_id": "", "rows": []}
    selected_limit = max(1, min(limit, 10))
    manifests_all = [
        item
        for item in _run_manifests_payload()
        if item.get("experiment_id") == exp_id and not item.get("error")
    ]
    manifests_all.sort(key=lambda item: item.get("manifest_mtime") or 0.0, reverse=True)
    manifests = _select_series_manifests(manifests_all, run_id=run_id, limit=selected_limit)
    rows = _build_run_series_rows(manifests)
    warning = ""
    if len(rows) < 3:
        warning = "Less than 3 runs are available for a stable trend view."
    return {
        "experiment_id": exp_id,
        "requested_limit": selected_limit,
        "available_runs": len(manifests_all),
        "selected_count": len(rows),
        "current_run_id": run_id or (rows[-1]["run_id"] if rows else ""),
        "metrics": [{"key": item["key"], "table": item["table"], "label": item["label"]} for item in RUN_SERIES_TABLES],
        "rows": rows,
        "warning": warning,
    }


def build_run_series(payload: dict) -> dict:
    experiment_id = str(payload.get("experiment_id") or "").strip()
    run_id = str(payload.get("run_id") or "").strip()
    limit = _safe_int(payload.get("limit"), default=5, minimum=1, maximum=10)
    snapshot = run_series_snapshot(experiment_id, run_id=run_id, limit=limit)
    if snapshot.get("error"):
        return {"error": snapshot["error"]}
    output_dir = _run_comparison_output_dir(str(payload.get("output_dir") or ""))
    stem = _run_series_filename(snapshot)
    markdown_path = output_dir / f"{stem}.md"
    json_path = output_dir / f"{stem}.json"
    csv_path = output_dir / f"{stem}.csv"
    exports = {
        "markdown": str(markdown_path.relative_to(ROOT)),
        "json": str(json_path.relative_to(ROOT)),
        "csv": str(csv_path.relative_to(ROOT)),
    }
    markdown_path.write_text("\n".join(_run_series_markdown(snapshot)), encoding="utf-8")
    json_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
    pd.DataFrame(_run_series_csv_rows(snapshot)).to_csv(csv_path, index=False, encoding="utf-8")
    return {
        "paths": exports,
        "series": snapshot,
        "row_count": len(snapshot.get("rows") or []),
    }


def hypothesis_sessions_snapshot(
    experiment_id: str,
    run_id: str = "",
    session_limit: int = 6,
    run_limit: int = 5,
) -> dict:
    exp_id = str(experiment_id or "").strip()
    if not exp_id:
        return {"error": "experiment_id is required", "experiment_id": "", "sessions": []}
    selected_session_limit = max(1, min(session_limit, 20))
    selected_run_limit = max(1, min(run_limit, 10))
    manifests_all = [
        item
        for item in _run_manifests_payload()
        if item.get("experiment_id") == exp_id and not item.get("error")
    ]
    manifests_all.sort(key=lambda item: item.get("manifest_mtime") or 0.0, reverse=True)
    groups: dict[str, list[dict]] = {}
    labels: dict[str, str] = {}
    for item in manifests_all:
        params = item.get("params") if isinstance(item.get("params"), dict) else {}
        hypothesis = str(params.get("hypothesis") or "").strip()
        key = _normalize_hypothesis_key(hypothesis)
        groups.setdefault(key, []).append(item)
        labels[key] = hypothesis or "No hypothesis"
    session_keys = sorted(groups, key=lambda key: (groups[key][0].get("manifest_mtime") or 0.0), reverse=True)
    current_key = _current_hypothesis_key(groups, run_id)
    sessions: list[dict] = []
    for key in session_keys[:selected_session_limit]:
        manifests_desc = groups.get(key) or []
        selected = manifests_desc[:selected_run_limit]
        selected.sort(key=lambda item: item.get("manifest_mtime") or 0.0)
        rows = _build_run_series_rows(selected)
        latest = manifests_desc[0] if manifests_desc else {}
        latest_artifacts = _run_artifacts_summary(latest) if latest else {}
        sessions.append(
            {
                "hypothesis_key": key,
                "hypothesis": labels.get(key) or "No hypothesis",
                "run_count": len(manifests_desc),
                "current": bool(current_key and key == current_key),
                "latest_run_id": str(latest.get("run_id") or ""),
                "latest_manifest_path": latest.get("path"),
                "latest_report_path": latest.get("report_path"),
                "latest_run_at": latest.get("manifest_mtime"),
                "changed_params": sorted({name for row in rows for name in row.get("changed_params", [])}),
                "latest_metrics": _series_metric_profiles((latest_artifacts.get("tables") or [])),
                "key_tables": _session_key_tables(latest_artifacts),
                "evidence_paths": _session_evidence_paths(latest_artifacts, limit=6),
                "rows": rows,
            }
        )
    warning = ""
    if len(sessions) <= 1:
        warning = "Less than 2 hypothesis sessions are available for comparison."
    return {
        "experiment_id": exp_id,
        "available_runs": len(manifests_all),
        "session_limit": selected_session_limit,
        "run_limit": selected_run_limit,
        "session_count": len(sessions),
        "current_session_key": current_key or (sessions[0]["hypothesis_key"] if sessions else ""),
        "sessions": sessions,
        "warning": warning,
    }


def build_hypothesis_session_packet(payload: dict) -> dict:
    experiment_id = str(payload.get("experiment_id") or "").strip()
    run_id = str(payload.get("run_id") or "").strip()
    hypothesis_key = str(payload.get("hypothesis_key") or "").strip()
    session_limit = _safe_int(payload.get("session_limit"), default=6, minimum=1, maximum=20)
    run_limit = _safe_int(payload.get("run_limit"), default=5, minimum=1, maximum=10)
    snapshot = hypothesis_sessions_snapshot(experiment_id, run_id=run_id, session_limit=session_limit, run_limit=run_limit)
    if snapshot.get("error"):
        return {"error": snapshot["error"]}
    sessions = snapshot.get("sessions") or []
    if not sessions:
        return {"error": "No hypothesis sessions available for export"}
    selected = next((item for item in sessions if str(item.get("hypothesis_key")) == hypothesis_key), None)
    if selected is None:
        selected = next((item for item in sessions if item.get("current")), sessions[0])
    output_dir = _run_comparison_output_dir(str(payload.get("output_dir") or ""))
    filename = _hypothesis_session_filename(snapshot.get("experiment_id"), selected.get("hypothesis_key"))
    markdown_path = output_dir / f"{filename}.md"
    json_path = output_dir / f"{filename}.json"
    csv_path = output_dir / f"{filename}.csv"
    exports = {
        "markdown": str(markdown_path.relative_to(ROOT)),
        "json": str(json_path.relative_to(ROOT)),
        "csv": str(csv_path.relative_to(ROOT)),
    }
    markdown_path.write_text("\n".join(_hypothesis_session_markdown(snapshot, selected)), encoding="utf-8")
    json_path.write_text(json.dumps({"snapshot": snapshot, "session": selected}, ensure_ascii=False, indent=2), encoding="utf-8")
    pd.DataFrame(_run_series_csv_rows({"rows": selected.get("rows") or []})).to_csv(csv_path, index=False, encoding="utf-8")
    return {
        "paths": exports,
        "experiment_id": snapshot.get("experiment_id"),
        "hypothesis_key": selected.get("hypothesis_key"),
        "run_count": selected.get("run_count"),
    }


def hypothesis_matrix_snapshot(
    experiment_id: str,
    run_id: str = "",
    session_limit: int = 8,
    run_limit: int = 5,
) -> dict:
    snapshot = hypothesis_sessions_snapshot(
        str(experiment_id or "").strip(),
        run_id=str(run_id or "").strip(),
        session_limit=max(1, min(session_limit, 20)),
        run_limit=max(1, min(run_limit, 10)),
    )
    if snapshot.get("error"):
        return {"error": snapshot["error"], "experiment_id": str(experiment_id or "").strip(), "rows": []}
    rows: list[dict] = []
    for index, session in enumerate(snapshot.get("sessions") or [], start=1):
        metrics = session.get("latest_metrics") if isinstance(session.get("latest_metrics"), dict) else {}
        toponym = metrics.get("toponym_frequency") if isinstance(metrics.get("toponym_frequency"), dict) else {}
        drivers = metrics.get("migration_drivers") if isinstance(metrics.get("migration_drivers"), dict) else {}
        sentiment = metrics.get("sentiment_per_toponym") if isinstance(metrics.get("sentiment_per_toponym"), dict) else {}
        topics = metrics.get("topics_per_toponym") if isinstance(metrics.get("topics_per_toponym"), dict) else {}
        rows.append(
            {
                "rank": index,
                "experiment_id": snapshot.get("experiment_id"),
                "hypothesis_key": session.get("hypothesis_key"),
                "hypothesis": session.get("hypothesis"),
                "run_count": session.get("run_count") or 0,
                "current": bool(session.get("current")),
                "latest_run_id": session.get("latest_run_id") or "",
                "latest_run_at": session.get("latest_run_at"),
                "changed_params_count": len(session.get("changed_params") or []),
                "changed_params": ", ".join(session.get("changed_params") or []),
                "report_path": session.get("latest_report_path") or "",
                "key_table_count": len(session.get("key_tables") or []),
                "evidence_count": len(session.get("evidence_paths") or []),
                "toponym_label": toponym.get("top_label") or "",
                "toponym_value": toponym.get("top_value"),
                "driver_label": drivers.get("top_label") or "",
                "driver_value": drivers.get("top_value"),
                "sentiment_label": sentiment.get("top_label") or "",
                "sentiment_value": sentiment.get("top_value"),
                "topic_label": topics.get("top_label") or "",
                "topic_value": topics.get("top_value"),
            }
        )
    warning = ""
    if len(rows) <= 1:
        warning = "Less than 2 hypothesis sessions are available for matrix comparison."
    return {
        "experiment_id": snapshot.get("experiment_id"),
        "available_runs": snapshot.get("available_runs"),
        "session_count": snapshot.get("session_count"),
        "rows": rows,
        "current_session_key": snapshot.get("current_session_key") or "",
        "warning": warning or snapshot.get("warning") or "",
    }


def build_hypothesis_matrix_packet(payload: dict) -> dict:
    experiment_id = str(payload.get("experiment_id") or "").strip()
    run_id = str(payload.get("run_id") or "").strip()
    session_limit = _safe_int(payload.get("session_limit"), default=8, minimum=1, maximum=20)
    run_limit = _safe_int(payload.get("run_limit"), default=5, minimum=1, maximum=10)
    matrix = hypothesis_matrix_snapshot(experiment_id, run_id=run_id, session_limit=session_limit, run_limit=run_limit)
    if matrix.get("error"):
        return {"error": matrix["error"]}
    output_dir = _run_comparison_output_dir(str(payload.get("output_dir") or ""))
    stem = _hypothesis_matrix_filename(matrix.get("experiment_id"))
    markdown_path = output_dir / f"{stem}.md"
    json_path = output_dir / f"{stem}.json"
    csv_path = output_dir / f"{stem}.csv"
    exports = {
        "markdown": str(markdown_path.relative_to(ROOT)),
        "json": str(json_path.relative_to(ROOT)),
        "csv": str(csv_path.relative_to(ROOT)),
    }
    markdown_path.write_text("\n".join(_hypothesis_matrix_markdown(matrix)), encoding="utf-8")
    json_path.write_text(json.dumps(matrix, ensure_ascii=False, indent=2), encoding="utf-8")
    pd.DataFrame(matrix.get("rows") or []).to_csv(csv_path, index=False, encoding="utf-8")
    return {
        "paths": exports,
        "experiment_id": matrix.get("experiment_id"),
        "row_count": len(matrix.get("rows") or []),
    }


def hypothesis_compare_snapshot(
    experiment_id: str,
    hypothesis_key_a: str,
    hypothesis_key_b: str,
    run_id: str = "",
    run_limit: int = 5,
) -> dict:
    exp_id = str(experiment_id or "").strip()
    key_a = str(hypothesis_key_a or "").strip()
    key_b = str(hypothesis_key_b or "").strip()
    if not exp_id:
        return {"error": "experiment_id is required"}
    if not key_a or not key_b:
        return {"error": "Both hypothesis keys are required"}
    snapshot = hypothesis_sessions_snapshot(exp_id, run_id=run_id, session_limit=20, run_limit=max(1, min(run_limit, 10)))
    if snapshot.get("error"):
        return {"error": snapshot["error"]}
    by_key = {str(item.get("hypothesis_key") or ""): item for item in snapshot.get("sessions") or []}
    session_a = by_key.get(key_a)
    session_b = by_key.get(key_b)
    if session_a is None or session_b is None:
        return {"error": "Requested hypothesis keys are not available in current snapshot"}
    metrics_a = session_a.get("latest_metrics") if isinstance(session_a.get("latest_metrics"), dict) else {}
    metrics_b = session_b.get("latest_metrics") if isinstance(session_b.get("latest_metrics"), dict) else {}
    metric_rows = _hypothesis_compare_metric_rows(metrics_a, metrics_b)
    delta_counts = {
        "run_count": (session_a.get("run_count") or 0) - (session_b.get("run_count") or 0),
        "changed_params_count": len(session_a.get("changed_params") or []) - len(session_b.get("changed_params") or []),
        "key_table_count": len(session_a.get("key_tables") or []) - len(session_b.get("key_tables") or []),
        "evidence_count": len(session_a.get("evidence_paths") or []) - len(session_b.get("evidence_paths") or []),
    }
    return {
        "experiment_id": exp_id,
        "run_id": str(run_id or ""),
        "hypothesis_a": {
            "key": key_a,
            "title": session_a.get("hypothesis") or "No hypothesis",
            "latest_run_id": session_a.get("latest_run_id") or "",
            "run_count": session_a.get("run_count") or 0,
            "changed_params": session_a.get("changed_params") or [],
            "report_path": session_a.get("latest_report_path") or "",
            "key_tables": session_a.get("key_tables") or [],
            "evidence_paths": session_a.get("evidence_paths") or [],
            "metrics": metrics_a,
        },
        "hypothesis_b": {
            "key": key_b,
            "title": session_b.get("hypothesis") or "No hypothesis",
            "latest_run_id": session_b.get("latest_run_id") or "",
            "run_count": session_b.get("run_count") or 0,
            "changed_params": session_b.get("changed_params") or [],
            "report_path": session_b.get("latest_report_path") or "",
            "key_tables": session_b.get("key_tables") or [],
            "evidence_paths": session_b.get("evidence_paths") or [],
            "metrics": metrics_b,
        },
        "metric_rows": metric_rows,
        "delta_counts": delta_counts,
    }


def build_hypothesis_compare_packet(payload: dict) -> dict:
    comparison = hypothesis_compare_snapshot(
        str(payload.get("experiment_id") or "").strip(),
        str(payload.get("hypothesis_key_a") or payload.get("a") or "").strip(),
        str(payload.get("hypothesis_key_b") or payload.get("b") or "").strip(),
        run_id=str(payload.get("run_id") or "").strip(),
        run_limit=_safe_int(payload.get("run_limit"), default=5, minimum=1, maximum=10),
    )
    if comparison.get("error"):
        return {"error": comparison["error"]}
    output_dir = _run_comparison_output_dir(str(payload.get("output_dir") or ""))
    stem = _hypothesis_compare_filename(
        comparison.get("experiment_id"),
        comparison.get("hypothesis_a", {}).get("key"),
        comparison.get("hypothesis_b", {}).get("key"),
    )
    markdown_path = output_dir / f"{stem}.md"
    json_path = output_dir / f"{stem}.json"
    csv_path = output_dir / f"{stem}.csv"
    exports = {
        "markdown": str(markdown_path.relative_to(ROOT)),
        "json": str(json_path.relative_to(ROOT)),
        "csv": str(csv_path.relative_to(ROOT)),
    }
    markdown_path.write_text("\n".join(_hypothesis_compare_markdown(comparison)), encoding="utf-8")
    json_path.write_text(json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8")
    pd.DataFrame(comparison.get("metric_rows") or []).to_csv(csv_path, index=False, encoding="utf-8")
    return {
        "paths": exports,
        "experiment_id": comparison.get("experiment_id"),
        "metric_count": len(comparison.get("metric_rows") or []),
    }


def hypothesis_outcomes_snapshot(
    experiment_id: str,
    run_id: str = "",
    session_limit: int = 8,
    run_limit: int = 5,
    top_n: int = 5,
) -> dict:
    exp_id = str(experiment_id or "").strip()
    if not exp_id:
        return {"error": "experiment_id is required", "rows": []}
    matrix = hypothesis_matrix_snapshot(
        exp_id,
        run_id=str(run_id or "").strip(),
        session_limit=max(1, min(session_limit, 20)),
        run_limit=max(1, min(run_limit, 10)),
    )
    if matrix.get("error"):
        return {"error": matrix["error"], "rows": []}
    max_rows = max(1, min(top_n, 20))
    rows: list[dict] = []
    for item in matrix.get("rows") or []:
        score = _hypothesis_outcome_score(item, run_limit=max(1, min(run_limit, 10)))
        coverage_ratio = _hypothesis_coverage_ratio(item)
        status = "stable" if score >= 0.65 else ("candidate" if score >= 0.45 else "needs_review")
        rows.append(
            {
                **item,
                "coverage_ratio": round(coverage_ratio, 3),
                "outcome_score": round(score, 3),
                "status": status,
                "reason": _hypothesis_outcome_reason(item, score, coverage_ratio),
            }
        )
    rows.sort(key=lambda item: (item.get("outcome_score") or 0.0, item.get("run_count") or 0, item.get("coverage_ratio") or 0.0), reverse=True)
    selected = rows[:max_rows]
    return {
        "experiment_id": exp_id,
        "run_id": str(run_id or ""),
        "session_count": matrix.get("session_count") or len(rows),
        "row_count": len(selected),
        "rows": selected,
        "winner": selected[0] if selected else None,
        "warning": matrix.get("warning") or ("No hypothesis sessions available." if not selected else ""),
    }


def build_hypothesis_outcomes_packet(payload: dict) -> dict:
    outcomes = hypothesis_outcomes_snapshot(
        str(payload.get("experiment_id") or "").strip(),
        run_id=str(payload.get("run_id") or "").strip(),
        session_limit=_safe_int(payload.get("session_limit"), default=8, minimum=1, maximum=20),
        run_limit=_safe_int(payload.get("run_limit"), default=5, minimum=1, maximum=10),
        top_n=_safe_int(payload.get("top_n"), default=5, minimum=1, maximum=20),
    )
    if outcomes.get("error"):
        return {"error": outcomes["error"]}
    output_dir = _run_comparison_output_dir(str(payload.get("output_dir") or ""))
    stem = _hypothesis_outcomes_filename(outcomes.get("experiment_id"))
    markdown_path = output_dir / f"{stem}.md"
    json_path = output_dir / f"{stem}.json"
    csv_path = output_dir / f"{stem}.csv"
    exports = {
        "markdown": str(markdown_path.relative_to(ROOT)),
        "json": str(json_path.relative_to(ROOT)),
        "csv": str(csv_path.relative_to(ROOT)),
    }
    markdown_path.write_text("\n".join(_hypothesis_outcomes_markdown(outcomes)), encoding="utf-8")
    json_path.write_text(json.dumps(outcomes, ensure_ascii=False, indent=2), encoding="utf-8")
    pd.DataFrame(outcomes.get("rows") or []).to_csv(csv_path, index=False, encoding="utf-8")
    return {
        "paths": exports,
        "experiment_id": outcomes.get("experiment_id"),
        "row_count": len(outcomes.get("rows") or []),
        "winner_key": (outcomes.get("winner") or {}).get("hypothesis_key"),
    }


def build_run_comparison(payload: dict) -> dict:
    comparison = _run_comparison(str(payload.get("a") or payload.get("manifest_a") or ""), str(payload.get("b") or payload.get("manifest_b") or ""))
    if comparison.get("error"):
        return {"error": comparison["error"]}
    output_dir = _run_comparison_output_dir(str(payload.get("output_dir") or ""))
    filename_stem = _run_comparison_filename(comparison)
    markdown_path = output_dir / f"{filename_stem}.md"
    json_path = output_dir / f"{filename_stem}.json"
    csv_path = output_dir / f"{filename_stem}.csv"
    exports = {
        "markdown": str(markdown_path.relative_to(ROOT)),
        "json": str(json_path.relative_to(ROOT)),
        "csv": str(csv_path.relative_to(ROOT)),
    }
    comparison["exports"] = exports
    markdown_path.write_text("\n".join(_run_comparison_markdown(comparison)), encoding="utf-8")
    json_path.write_text(json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8")
    pd.DataFrame(comparison.get("differences") or []).to_csv(csv_path, index=False, encoding="utf-8")
    return {
        "paths": exports,
        "difference_count": len(comparison.get("differences") or []),
        "table_count": len(comparison.get("table_comparisons") or []),
        "comparison": comparison,
    }


def _run_comparison(path_a: str, path_b: str) -> dict:
    manifest_a = _load_manifest_summary(path_a)
    manifest_b = _load_manifest_summary(path_b)
    if manifest_a.get("error") or manifest_b.get("error"):
        return {"error": manifest_a.get("error") or manifest_b.get("error"), "differences": []}
    artifacts_a = _run_artifacts_summary(manifest_a)
    artifacts_b = _run_artifacts_summary(manifest_b)
    differences = _manifest_differences(manifest_a, manifest_b)
    differences.extend(_artifact_count_differences(artifacts_a, artifacts_b))
    table_comparisons = _table_comparisons(artifacts_a.get("tables", []), artifacts_b.get("tables", []))
    differences.extend(_table_differences(table_comparisons))
    return {
        "a": manifest_a,
        "b": manifest_b,
        "artifacts": {"a": artifacts_a, "b": artifacts_b},
        "table_comparisons": table_comparisons,
        "differences": differences,
    }


def _comparison_candidate_entry(manifest: dict) -> dict:
    params = manifest.get("params") if isinstance(manifest.get("params"), dict) else {}
    hypothesis = str(params.get("hypothesis") or "").strip()
    run_id = str(manifest.get("run_id") or "")
    label_parts = [run_id] if run_id else []
    if hypothesis:
        label_parts.append(hypothesis[:80])
    return {
        "path": manifest.get("path"),
        "run_id": run_id,
        "manifest_mtime": manifest.get("manifest_mtime"),
        "report_path": manifest.get("report_path"),
        "label": " | ".join(part for part in label_parts if part),
        "hypothesis": hypothesis,
    }


def _select_series_manifests(manifests: list[dict], run_id: str = "", limit: int = 5) -> list[dict]:
    if not manifests:
        return []
    max_items = max(1, min(limit, 10))
    if not run_id:
        selected = manifests[:max_items]
        return sorted(selected, key=lambda item: item.get("manifest_mtime") or 0.0)
    index = next((idx for idx, item in enumerate(manifests) if item.get("run_id") == run_id), 0)
    selected = manifests[index : index + max_items]
    if len(selected) < max_items and index > 0:
        remaining = max_items - len(selected)
        selected = manifests[max(0, index - remaining) : index] + selected
    selected = selected[:max_items]
    return sorted(selected, key=lambda item: item.get("manifest_mtime") or 0.0)


def _build_run_series_rows(manifests: list[dict]) -> list[dict]:
    rows: list[dict] = []
    previous_params: dict = {}
    for item in manifests:
        artifacts = _run_artifacts_summary(item)
        params = item.get("params") if isinstance(item.get("params"), dict) else {}
        row = {
            "run_id": str(item.get("run_id") or ""),
            "manifest_path": item.get("path"),
            "report_path": item.get("report_path"),
            "manifest_mtime": item.get("manifest_mtime"),
            "hypothesis": str(params.get("hypothesis") or "").strip(),
            "params": params,
            "changed_params": _changed_param_keys(previous_params, params) if rows else [],
            "artifact_counts": artifacts.get("counts") or {},
            "metrics": _series_metric_profiles(artifacts.get("tables") or []),
        }
        rows.append(row)
        previous_params = params
    return rows


def _series_metric_profiles(tables: list[dict]) -> dict:
    by_name = {item.get("name"): item for item in tables if item.get("name")}
    result: dict[str, dict] = {}
    for metric in RUN_SERIES_TABLES:
        profile = _table_profile(by_name.get(metric["table"]))
        result[metric["key"]] = {
            "table": metric["table"],
            "label": metric["label"],
            "path": (profile or {}).get("path"),
            "top_label": (profile or {}).get("top_label"),
            "top_value": (profile or {}).get("top_value"),
            "rows_sampled": (profile or {}).get("rows_sampled"),
            "error": (profile or {}).get("error"),
        }
    return result


def _changed_param_keys(previous: dict, current: dict) -> list[str]:
    rows: list[str] = []
    for key in sorted(set(previous) | set(current)):
        if previous.get(key) != current.get(key):
            rows.append(str(key))
    return rows


def _run_series_filename(snapshot: dict) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    experiment = str(snapshot.get("experiment_id") or "experiment")
    safe = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in experiment)[:100]
    return f"{stamp}_{safe}_run_series"


def _run_series_csv_rows(snapshot: dict) -> list[dict]:
    rows: list[dict] = []
    for item in snapshot.get("rows") or []:
        metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
        row = {
            "run_id": item.get("run_id"),
            "manifest_path": item.get("manifest_path"),
            "manifest_mtime": item.get("manifest_mtime"),
            "hypothesis": item.get("hypothesis"),
            "changed_params": ", ".join(item.get("changed_params") or []),
            "reports": (item.get("artifact_counts") or {}).get("reports"),
            "tables": (item.get("artifact_counts") or {}).get("tables"),
            "evidence": (item.get("artifact_counts") or {}).get("evidence"),
            "configs": (item.get("artifact_counts") or {}).get("configs"),
        }
        for metric in RUN_SERIES_TABLES:
            profile = metrics.get(metric["key"]) if isinstance(metrics, dict) else {}
            prefix = metric["key"]
            row[f"{prefix}_top_label"] = (profile or {}).get("top_label")
            row[f"{prefix}_top_value"] = (profile or {}).get("top_value")
        rows.append(row)
    return rows


def _run_series_markdown(snapshot: dict) -> list[str]:
    lines = [
        f"# Run Series: {snapshot.get('experiment_id') or 'experiment'}",
        "",
        "Generated from local run manifests and output artifacts. Use this as a trend aid for iterative runs.",
        "",
        f"- Available runs: `{snapshot.get('available_runs')}`",
        f"- Selected runs: `{snapshot.get('selected_count')}`",
        f"- Requested limit: `{snapshot.get('requested_limit')}`",
    ]
    warning = str(snapshot.get("warning") or "").strip()
    if warning:
        lines.extend(["", f"> {warning}"])
    lines.extend(["", "## Run timeline", ""])
    rows = snapshot.get("rows") or []
    if not rows:
        lines.append("No run rows available.")
        return lines
    frame = pd.DataFrame(_run_series_csv_rows(snapshot))
    preferred = [
        "run_id",
        "hypothesis",
        "changed_params",
        "toponym_frequency_top_label",
        "toponym_frequency_top_value",
        "migration_drivers_top_label",
        "migration_drivers_top_value",
        "sentiment_per_toponym_top_label",
        "sentiment_per_toponym_top_value",
        "topics_per_toponym_top_label",
        "topics_per_toponym_top_value",
        "reports",
        "tables",
        "evidence",
    ]
    columns = [column for column in preferred if column in frame.columns]
    lines.extend(_markdown_table(frame[columns] if columns else frame))
    lines.extend([
        "",
        "## Notes",
        "",
        "- `changed_params` is calculated against the previous run in this selected series order.",
        "- Missing metrics indicate absent or non-readable table artifacts for that run.",
        "",
    ])
    return lines


def _normalize_hypothesis_key(value: str) -> str:
    normalized = " ".join(str(value or "").strip().lower().split())
    return normalized or "__no_hypothesis__"


def _current_hypothesis_key(groups: dict[str, list[dict]], run_id: str) -> str:
    run = str(run_id or "").strip()
    if not run:
        return ""
    for key, items in groups.items():
        if any(str(item.get("run_id") or "") == run for item in items):
            return key
    return ""


def _session_key_tables(artifacts: dict) -> list[dict]:
    tables = artifacts.get("tables") if isinstance(artifacts, dict) else []
    by_name = {item.get("name"): item for item in tables if item.get("name")}
    rows: list[dict] = []
    for metric in RUN_SERIES_TABLES:
        item = by_name.get(metric["table"])
        if item:
            rows.append({"name": item.get("name"), "path": item.get("path"), "label": metric["label"]})
    return rows


def _session_evidence_paths(artifacts: dict, limit: int = 6) -> list[str]:
    evidence = artifacts.get("evidence") if isinstance(artifacts, dict) else []
    return [str(item.get("path")) for item in evidence if item.get("path")][: max(1, limit)]


def _hypothesis_session_filename(experiment_id: object, hypothesis_key: object) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    exp = str(experiment_id or "experiment")
    key = str(hypothesis_key or "session")
    raw = f"{exp}_{key}"
    safe = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in raw)[:120]
    return f"{stamp}_{safe}_hypothesis_session"


def _hypothesis_matrix_filename(experiment_id: object) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    exp = str(experiment_id or "experiment")
    safe = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in exp)[:80]
    return f"{stamp}_{safe}_hypothesis_matrix"


def _hypothesis_session_markdown(snapshot: dict, session: dict) -> list[str]:
    lines = [
        f"# Hypothesis Session: {snapshot.get('experiment_id') or 'experiment'}",
        "",
        f"- Hypothesis: `{session.get('hypothesis') or 'No hypothesis'}`",
        f"- Hypothesis key: `{session.get('hypothesis_key') or ''}`",
        f"- Runs in session: `{session.get('run_count')}`",
        f"- Latest run id: `{session.get('latest_run_id') or ''}`",
        "",
        "## Changed parameters in this session",
        "",
    ]
    changed = session.get("changed_params") or []
    if changed:
        for value in changed:
            lines.append(f"- `{value}`")
    else:
        lines.append("- none")
    lines.extend(["", "## Key tables", ""])
    tables = session.get("key_tables") or []
    if tables:
        lines.extend(["| Label | File | Path |", "| --- | --- | --- |"])
        for item in tables:
            lines.append(f"| {item.get('label') or ''} | {item.get('name') or ''} | `{item.get('path') or ''}` |")
    else:
        lines.append("No key tables detected for latest run in this hypothesis session.")
    lines.extend(["", "## Evidence links", ""])
    evidence_paths = session.get("evidence_paths") or []
    if evidence_paths:
        for path in evidence_paths:
            lines.append(f"- `{path}`")
    else:
        lines.append("No evidence files detected for latest run in this hypothesis session.")
    lines.extend(["", "## Run timeline", ""])
    frame = pd.DataFrame(_run_series_csv_rows({"rows": session.get("rows") or []}))
    if frame.empty:
        lines.append("No run rows available.")
    else:
        preferred = [
            "run_id",
            "hypothesis",
            "changed_params",
            "toponym_frequency_top_label",
            "toponym_frequency_top_value",
            "migration_drivers_top_label",
            "migration_drivers_top_value",
            "sentiment_per_toponym_top_label",
            "sentiment_per_toponym_top_value",
            "topics_per_toponym_top_label",
            "topics_per_toponym_top_value",
        ]
        columns = [column for column in preferred if column in frame.columns]
        lines.extend(_markdown_table(frame[columns] if columns else frame))
    lines.extend([
        "",
        "## Notes",
        "",
        "- This packet is traceability support for one hypothesis session; final interpretation requires manual review of linked reports/evidence.",
        "",
    ])
    return lines


def _hypothesis_matrix_markdown(matrix: dict) -> list[str]:
    lines = [
        f"# Hypothesis Matrix: {matrix.get('experiment_id') or 'experiment'}",
        "",
        f"- Sessions: `{matrix.get('session_count')}`",
        f"- Available runs: `{matrix.get('available_runs')}`",
    ]
    warning = str(matrix.get("warning") or "").strip()
    if warning:
        lines.append(f"- Warning: {warning}")
    lines.extend(["", "## Session Rows", ""])
    frame = pd.DataFrame(matrix.get("rows") or [])
    if frame.empty:
        lines.append("No hypothesis sessions are available.")
        return lines
    preferred = [
        "rank",
        "hypothesis",
        "run_count",
        "latest_run_id",
        "changed_params_count",
        "toponym_label",
        "toponym_value",
        "driver_label",
        "driver_value",
        "sentiment_label",
        "sentiment_value",
        "topic_label",
        "topic_value",
    ]
    columns = [column for column in preferred if column in frame.columns]
    lines.extend(_markdown_table(frame[columns] if columns else frame))
    lines.extend([
        "",
        "## Notes",
        "",
        "- This matrix is an evidence-navigation artifact for iterative hypothesis checks.",
        "- Final interpretation should rely on linked reports and evidence packs.",
        "",
    ])
    return lines


def _hypothesis_compare_metric_rows(metrics_a: dict, metrics_b: dict) -> list[dict]:
    rows: list[dict] = []
    for key, label in [
        ("toponym_frequency", "Toponym frequency"),
        ("migration_drivers", "Migration drivers"),
        ("sentiment_per_toponym", "Sentiment per toponym"),
        ("topics_per_toponym", "Topics per toponym"),
    ]:
        left = metrics_a.get(key) if isinstance(metrics_a, dict) else {}
        right = metrics_b.get(key) if isinstance(metrics_b, dict) else {}
        value_a = _metric_top_value(left)
        value_b = _metric_top_value(right)
        delta = None
        if value_a is not None and value_b is not None:
            delta = value_a - value_b
        rows.append(
            {
                "metric_key": key,
                "metric_label": label,
                "a_label": left.get("top_label") if isinstance(left, dict) else "",
                "a_value": value_a,
                "b_label": right.get("top_label") if isinstance(right, dict) else "",
                "b_value": value_b,
                "delta": delta,
            }
        )
    return rows


def _metric_top_value(metric: object) -> float | None:
    if not isinstance(metric, dict):
        return None
    value = metric.get("top_value")
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _hypothesis_compare_filename(experiment_id: object, key_a: object, key_b: object) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    exp = str(experiment_id or "experiment")
    left = str(key_a or "a")
    right = str(key_b or "b")
    raw = f"{exp}_{left}_vs_{right}"
    safe = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in raw)[:120]
    return f"{stamp}_{safe}_hypothesis_compare"


def _hypothesis_compare_markdown(payload: dict) -> list[str]:
    left = payload.get("hypothesis_a") if isinstance(payload.get("hypothesis_a"), dict) else {}
    right = payload.get("hypothesis_b") if isinstance(payload.get("hypothesis_b"), dict) else {}
    lines = [
        f"# Hypothesis Compare: {payload.get('experiment_id') or 'experiment'}",
        "",
        f"- A: `{left.get('title') or 'No hypothesis'}` ({left.get('key') or ''})",
        f"- B: `{right.get('title') or 'No hypothesis'}` ({right.get('key') or ''})",
        f"- Latest runs: A=`{left.get('latest_run_id') or ''}`; B=`{right.get('latest_run_id') or ''}`",
        "",
        "## Session Counts",
        "",
        f"- Run count delta (A-B): `{(payload.get('delta_counts') or {}).get('run_count')}`",
        f"- Changed params delta (A-B): `{(payload.get('delta_counts') or {}).get('changed_params_count')}`",
        f"- Key table count delta (A-B): `{(payload.get('delta_counts') or {}).get('key_table_count')}`",
        f"- Evidence count delta (A-B): `{(payload.get('delta_counts') or {}).get('evidence_count')}`",
        "",
        "## Metric Deltas",
        "",
    ]
    frame = pd.DataFrame(payload.get("metric_rows") or [])
    if frame.empty:
        lines.append("No comparable metric rows are available.")
    else:
        columns = [column for column in ["metric_label", "a_label", "a_value", "b_label", "b_value", "delta"] if column in frame.columns]
        lines.extend(_markdown_table(frame[columns] if columns else frame))
    lines.extend([
        "",
        "## Notes",
        "",
        "- This artifact compares session-level metric tops and traceability counts only.",
        "- Use linked reports/evidence before drawing research conclusions.",
        "",
    ])
    return lines


def _hypothesis_coverage_ratio(row: dict) -> float:
    key_tables = min(max(int(row.get("key_table_count") or 0), 0), 4) / 4.0
    evidence = min(max(int(row.get("evidence_count") or 0), 0), 6) / 6.0
    return (key_tables + evidence) / 2.0


def _hypothesis_outcome_score(row: dict, run_limit: int = 5) -> float:
    coverage = _hypothesis_coverage_ratio(row)
    runs = min(max(int(row.get("run_count") or 0), 0), max(1, run_limit)) / float(max(1, run_limit))
    changed = min(max(int(row.get("changed_params_count") or 0), 0), 8) / 8.0
    score = (0.5 * coverage) + (0.4 * runs) - (0.1 * changed)
    return max(0.0, min(score, 1.0))


def _hypothesis_outcome_reason(row: dict, score: float, coverage_ratio: float) -> str:
    parts = [
        f"score={round(score, 3)}",
        f"coverage={round(coverage_ratio, 3)}",
        f"runs={row.get('run_count') or 0}",
        f"changed_params={row.get('changed_params_count') or 0}",
    ]
    toponym = str(row.get("toponym_label") or "").strip()
    if toponym:
        parts.append(f"toponym={toponym}")
    driver = str(row.get("driver_label") or "").strip()
    if driver:
        parts.append(f"driver={driver}")
    return "; ".join(parts)


def _hypothesis_outcomes_filename(experiment_id: object) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    exp = str(experiment_id or "experiment")
    safe = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in exp)[:80]
    return f"{stamp}_{safe}_hypothesis_outcomes"


def _hypothesis_outcomes_markdown(payload: dict) -> list[str]:
    winner = payload.get("winner") if isinstance(payload.get("winner"), dict) else {}
    lines = [
        f"# Hypothesis Outcomes: {payload.get('experiment_id') or 'experiment'}",
        "",
        f"- Sessions considered: `{payload.get('session_count')}`",
        f"- Rows exported: `{payload.get('row_count')}`",
    ]
    if winner:
        lines.append(f"- Winner candidate: `{winner.get('hypothesis') or winner.get('hypothesis_key')}` with score `{winner.get('outcome_score')}`")
    warning = str(payload.get("warning") or "").strip()
    if warning:
        lines.append(f"- Warning: {warning}")
    lines.extend(["", "## Ranked Outcomes", ""])
    frame = pd.DataFrame(payload.get("rows") or [])
    if frame.empty:
        lines.append("No hypothesis outcomes are available.")
        return lines
    preferred = [
        "hypothesis",
        "outcome_score",
        "status",
        "run_count",
        "coverage_ratio",
        "changed_params_count",
        "toponym_label",
        "driver_label",
        "sentiment_label",
        "topic_label",
        "latest_run_id",
    ]
    columns = [column for column in preferred if column in frame.columns]
    lines.extend(_markdown_table(frame[columns] if columns else frame))
    lines.extend([
        "",
        "## Notes",
        "",
        "- Outcome score is a heuristic ranking for research navigation, not a final claim.",
        "- Validate winner candidates via linked reports and evidence before interpretation.",
        "",
    ])
    return lines


def _manifest_differences(manifest_a: dict, manifest_b: dict) -> list[dict]:
    rows: list[dict] = []

    def add(field: str, value_a: object, value_b: object, section: str = "manifest") -> None:
        if value_a != value_b:
            rows.append({"section": section, "field": field, "a": value_a, "b": value_b})

    for key in ["experiment_id", "title", "runner", "contract", "output_dir", "report_path", "evidence_items", "sample_size"]:
        add(key, manifest_a.get(key), manifest_b.get(key))
    params_a = manifest_a.get("params") if isinstance(manifest_a.get("params"), dict) else {}
    params_b = manifest_b.get("params") if isinstance(manifest_b.get("params"), dict) else {}
    for key in sorted(set(params_a) | set(params_b)):
        add(f"params.{key}", params_a.get(key), params_b.get(key), "params")
    add("limitations", manifest_a.get("limitations"), manifest_b.get("limitations"), "result")
    return rows


def _artifact_count_differences(artifacts_a: dict, artifacts_b: dict) -> list[dict]:
    rows: list[dict] = []
    counts_a = artifacts_a.get("counts") or {}
    counts_b = artifacts_b.get("counts") or {}
    for key in sorted(set(counts_a) | set(counts_b)):
        if counts_a.get(key) != counts_b.get(key):
            rows.append({"section": "artifacts", "field": f"artifact_counts.{key}", "a": counts_a.get(key), "b": counts_b.get(key)})
    return rows


KEY_COMPARISON_TABLES = {
    "toponym_frequency.csv",
    "migration_driver_distribution.csv",
    "city_level_stats.csv",
    "district_level_stats.csv",
    "source_comparison.csv",
    "topics_per_toponym.csv",
    "sentiment_per_toponym.csv",
    "drivers_per_toponym.csv",
    "place_perception_distribution.csv",
    "place_perception_by_toponym.csv",
    "place_perception_by_source.csv",
    "migration_narrative_matrix.csv",
    "coding_sample.csv",
    "coding_sample_by_toponym.csv",
}


def _run_artifacts_summary(manifest: dict) -> dict:
    files = _artifact_files_for_output(manifest.get("output_dir"))
    reports = [item for item in files if item["kind"] == "report"]
    tables = [item for item in files if item["kind"] == "table"]
    evidence = [item for item in files if item["kind"] == "evidence"]
    configs = [item for item in files if item["kind"] == "config"]
    primary_report = _primary_report(manifest, reports)
    return {
        "output_dir": manifest.get("output_dir"),
        "primary_report": primary_report,
        "reports": reports,
        "tables": tables,
        "evidence": evidence,
        "configs": configs,
        "counts": {"reports": len(reports), "tables": len(tables), "evidence": len(evidence), "configs": len(configs)},
    }


def _table_comparisons(tables_a: list[dict], tables_b: list[dict]) -> list[dict]:
    by_name_a = {item.get("name"): item for item in tables_a if item.get("name") in KEY_COMPARISON_TABLES}
    by_name_b = {item.get("name"): item for item in tables_b if item.get("name") in KEY_COMPARISON_TABLES}
    rows: list[dict] = []
    for name in sorted(set(by_name_a) | set(by_name_b)):
        profile_a = _table_profile(by_name_a.get(name))
        profile_b = _table_profile(by_name_b.get(name))
        rows.append({
            "table": name,
            "a": profile_a,
            "b": profile_b,
            "changed": _table_profile_signature(profile_a) != _table_profile_signature(profile_b),
        })
    return rows


def _table_profile(item: dict | None) -> dict | None:
    if not item or not item.get("path"):
        return None
    path = _safe_artifact_path(str(item.get("path")))
    if path is None or not path.exists() or path.suffix.lower() != ".csv":
        return None
    try:
        frame = pd.read_csv(path, nrows=200).fillna("")
    except Exception as exc:
        return {"path": item.get("path"), "name": item.get("name"), "error": str(exc), "rows_sampled": 0, "columns": [], "preview": ""}
    top = _table_profile_top(frame)
    return {
        "path": item.get("path"),
        "name": item.get("name"),
        "rows_sampled": len(frame),
        "columns": [str(column) for column in frame.columns],
        "preview": _table_profile_preview(frame),
        "top_label": top.get("label"),
        "top_value": top.get("value"),
    }


def _table_profile_preview(frame: pd.DataFrame) -> str:
    if frame.empty:
        return ""
    columns = [str(column) for column in frame.columns]
    label_column = next((column for column in ["toponym", "parent_city", "source", "migration_driver", "place_perception", "sentiment", "topic_id"] if column in frame), columns[0])
    value_column = next((column for column in ["count", "n", "total", "frequency", "sample_size"] if column in frame), columns[1] if len(columns) > 1 else columns[0])
    pairs = []
    for row in frame.head(5).astype(str).to_dict(orient="records"):
        label = row.get(label_column, "")
        value = row.get(value_column, "")
        pairs.append(f"{label}={value}" if value else label)
    return "; ".join(pairs)


def _table_profile_top(frame: pd.DataFrame) -> dict:
    if frame.empty:
        return {"label": None, "value": None}
    columns = [str(column) for column in frame.columns]
    label_column = next((column for column in ["toponym", "parent_city", "source", "migration_driver", "place_perception", "sentiment", "topic_id"] if column in frame), columns[0])
    value_column = next((column for column in ["count", "n", "total", "frequency", "sample_size"] if column in frame), columns[1] if len(columns) > 1 else columns[0])
    row = frame.head(1).astype(str).to_dict(orient="records")[0]
    return {
        "label": row.get(label_column, ""),
        "value": _coerce_numeric(row.get(value_column, "")),
    }


def _coerce_numeric(value: object) -> float | None:
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _table_profile_signature(profile: dict | None) -> tuple:
    if not profile:
        return (None,)
    return (profile.get("rows_sampled"), tuple(profile.get("columns") or []), profile.get("preview"), profile.get("error"))


def _table_differences(table_comparisons: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for item in table_comparisons:
        profile_a = item.get("a") or {}
        profile_b = item.get("b") or {}
        if not item.get("changed"):
            continue
        rows.append({
            "section": "tables",
            "field": f"table.{item.get('table')}",
            "a": _table_profile_summary(profile_a),
            "b": _table_profile_summary(profile_b),
        })
    return rows


def _table_profile_summary(profile: dict | None) -> str:
    if not profile:
        return "missing"
    if profile.get("error"):
        return f"error: {profile.get('error')}"
    return f"rows_sampled={profile.get('rows_sampled')}; top={profile.get('top_label')}:{profile.get('top_value')}; preview={profile.get('preview')}"


def build_report_bundle(payload: dict) -> dict:
    title = clean_text(str(payload.get("title") or "Research report bundle")) or "Research report bundle"
    paths = [str(item) for item in payload.get("paths", []) if item]
    if not paths:
        return {"error": "No report paths selected"}
    output_dir = ROOT / "tmp_write_check" / "web_report_studio"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / "report_bundle.md"
    lines = [f"# {title}", "", "Generated from selected local artifacts. Review all evidence before using this in publication text.", ""]
    included = []
    for path_value in paths[:20]:
        path = _safe_artifact_path(path_value)
        if path is None or not path.exists() or path.suffix.lower() not in {".md", ".json", ".csv"}:
            continue
        included.append(str(path.relative_to(ROOT)))
        lines.extend([f"## {path.name}", "", f"Path: `{path.relative_to(ROOT)}`", ""])
        if path.suffix.lower() == ".csv":
            frame = pd.read_csv(path, nrows=20).fillna("")
            lines.extend(_markdown_table(frame))
        elif path.suffix.lower() == ".json":
            text = path.read_text(encoding="utf-8", errors="replace")[:6000]
            lines.extend(["```json", text, "```"])
        else:
            lines.append(path.read_text(encoding="utf-8", errors="replace")[:8000])
        lines.append("")
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return {"path": str(output_path.relative_to(ROOT)), "included": included, "count": len(included)}


def build_run_packet(payload: dict) -> dict:
    manifest = _manifest_for_packet(payload)
    if manifest.get("error"):
        return {"error": manifest["error"]}
    output_dir = manifest.get("output_dir")
    files = _artifact_files_for_output(output_dir)
    reports = [item for item in files if item["kind"] == "report"]
    tables = [item for item in files if item["kind"] == "table"]
    evidence = [item for item in files if item["kind"] == "evidence"]
    configs = [item for item in files if item["kind"] == "config"]
    primary_report = _primary_report(manifest, reports)
    packet_dir = _run_packet_output_dir(str(payload.get("output_dir") or ""))
    created_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    filename = _packet_filename(manifest)
    output_path = packet_dir / filename
    lines = [
        f"# Run Packet: {manifest.get('title') or manifest.get('experiment_id') or 'experiment'}",
        "",
        "Generated from local run metadata and artifacts. Review all evidence before using this in publication text.",
        "",
        "## Run metadata",
        "",
        f"- Created: `{created_at}`",
        f"- Experiment: `{manifest.get('experiment_id') or ''}`",
        f"- Runner: `{manifest.get('runner') or ''}`",
        f"- Manifest: `{manifest.get('path') or ''}`",
        f"- Output directory: `{output_dir or ''}`",
        f"- Primary report: `{(primary_report or {}).get('path') or manifest.get('report_path') or ''}`",
        "",
        "## Parameters",
        "",
        "```json",
        json.dumps(manifest.get("params") or {}, ensure_ascii=False, indent=2),
        "```",
        "",
        "## Artifact summary",
        "",
        f"- Reports: `{len(reports)}`",
        f"- Tables: `{len(tables)}`",
        f"- Evidence files: `{len(evidence)}`",
        f"- Config/manifest files: `{len(configs)}`",
        "",
        "## Key artifacts",
        "",
    ]
    artifact_rows = _run_packet_artifact_rows(manifest, primary_report, reports, tables, evidence, configs)
    if artifact_rows:
        lines.extend(["| Kind | File | Path |", "| --- | --- | --- |"])
        for row in artifact_rows[:40]:
            lines.append(f"| {row['kind']} | {row['name']} | `{row['path']}` |")
    else:
        lines.append("No artifacts found for this run output directory.")
    lines.extend([
        "",
        "## Review notes",
        "",
        "- Treat this packet as an index of evidence and outputs, not as a final interpretation.",
        "- Open the linked report/table/evidence files before making research claims.",
        "",
    ])
    output_path.write_text("\n".join(lines), encoding="utf-8")
    return {
        "path": str(output_path.relative_to(ROOT)),
        "created_at": created_at,
        "experiment_id": manifest.get("experiment_id"),
        "manifest_path": manifest.get("path"),
        "output_dir": output_dir,
        "artifact_count": len(artifact_rows),
    }


def build_research_brief(payload: dict) -> dict:
    manifest = _manifest_for_research_brief(payload)
    if manifest.get("error"):
        return {"error": manifest["error"]}
    experiment_id = str(manifest.get("experiment_id") or "")
    run_id = str(manifest.get("run_id") or payload.get("run_id") or "")
    language = _normalize_brief_language(payload.get("language"))
    evidence_limit = _safe_int(payload.get("evidence_limit"), default=8, minimum=5, maximum=10)
    artifacts = _run_artifacts_summary(manifest)
    outcomes = hypothesis_outcomes_snapshot(experiment_id, run_id=run_id, session_limit=8, run_limit=5, top_n=5)
    winner = outcomes.get("winner") if isinstance(outcomes.get("winner"), dict) else None
    comparison = _brief_comparison_payload(experiment_id, run_id, outcomes)
    key_tables = _research_brief_key_tables(artifacts.get("tables") or [])
    evidence_snippets = _research_brief_evidence_snippets(artifacts.get("evidence") or [], limit=evidence_limit)
    limitations = _research_brief_limitations(manifest, outcomes, comparison, key_tables, evidence_snippets)
    brief = {
        "experiment_id": experiment_id,
        "run_id": run_id,
        "language": language,
        "title": str(manifest.get("title") or experiment_id or "experiment"),
        "hypothesis": str((manifest.get("params") or {}).get("hypothesis") or ""),
        "manifest_path": manifest.get("path"),
        "output_dir": manifest.get("output_dir"),
        "primary_report": (artifacts.get("primary_report") or {}).get("path") or manifest.get("report_path") or "",
        "winner": winner,
        "comparison": comparison,
        "key_tables": key_tables,
        "evidence_snippets": evidence_snippets,
        "limitations": limitations,
        "unsupported_claims": "none",
    }
    output_dir = _research_brief_output_dir(str(payload.get("output_dir") or ""))
    stem = _research_brief_filename(experiment_id, run_id, language)
    markdown_path = output_dir / f"{stem}.md"
    json_path = output_dir / f"{stem}.json"
    markdown_path.write_text("\n".join(_research_brief_markdown(brief)), encoding="utf-8")
    json_path.write_text(json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "paths": {
            "markdown": str(markdown_path.relative_to(ROOT)),
            "json": str(json_path.relative_to(ROOT)),
        },
        "experiment_id": experiment_id,
        "run_id": run_id,
        "language": language,
        "evidence_count": len(evidence_snippets),
    }


def _manifest_for_research_brief(payload: dict) -> dict:
    manifest_path = str(payload.get("manifest_path") or "")
    if manifest_path:
        return _load_manifest_summary(manifest_path)
    experiment_id = str(payload.get("experiment") or payload.get("experiment_id") or "").strip()
    if not experiment_id:
        return {"error": "Experiment id is required"}
    run_id = str(payload.get("run_id") or "").strip()
    manifests = [
        item
        for item in _run_manifests_payload()
        if item.get("experiment_id") == experiment_id and not item.get("error")
    ]
    if not manifests:
        return {"error": f"No run manifest found for experiment: {experiment_id}"}
    manifests.sort(key=lambda item: item.get("manifest_mtime") or 0.0, reverse=True)
    if run_id:
        selected = next((item for item in manifests if str(item.get("run_id") or "") == run_id), None)
        if selected:
            return selected
    return manifests[0]


def _normalize_brief_language(value: object) -> str:
    selected = str(value or "").strip().lower()
    return "ru" if selected == "ru" else "en"


def _brief_comparison_payload(experiment_id: str, run_id: str, outcomes: dict) -> dict:
    rows = outcomes.get("rows") if isinstance(outcomes.get("rows"), list) else []
    if len(rows) < 2:
        return {}
    key_a = str(rows[0].get("hypothesis_key") or "")
    key_b = str(rows[1].get("hypothesis_key") or "")
    if not key_a or not key_b:
        return {}
    comparison = hypothesis_compare_snapshot(experiment_id, key_a, key_b, run_id=run_id, run_limit=5)
    return comparison if isinstance(comparison, dict) and not comparison.get("error") else {}


def _research_brief_key_tables(tables: list[dict]) -> list[dict]:
    priority = [
        "toponym_frequency.csv",
        "source_comparison.csv",
        "city_level_stats.csv",
        "district_level_stats.csv",
        "migration_driver_distribution.csv",
        "topics_per_toponym.csv",
        "sentiment_per_toponym.csv",
        "migration_narrative_matrix.csv",
        "coding_sample_by_toponym.csv",
        "coding_sample.csv",
    ]
    by_name = {str(item.get("name") or ""): item for item in tables if item.get("name")}
    rows: list[dict] = []
    for name in priority:
        item = by_name.get(name)
        if not item:
            continue
        profile = _table_profile(item) or {}
        rows.append(
            {
                "name": name,
                "path": item.get("path"),
                "rows_sampled": profile.get("rows_sampled"),
                "top_label": profile.get("top_label"),
                "top_value": profile.get("top_value"),
                "preview": profile.get("preview"),
            }
        )
    return rows


def _research_brief_evidence_snippets(evidence_files: list[dict], limit: int = 8) -> list[dict]:
    max_items = max(5, min(limit, 10))
    rows: list[dict] = []
    for file_item in evidence_files:
        path = _safe_artifact_path(str(file_item.get("path") or ""))
        if path is None or not path.exists():
            continue
        try:
            frame = _evidence_frame(path)
        except Exception:
            continue
        if frame.empty:
            continue
        for index, record in frame.fillna("").astype(str).head(max_items).iterrows():
            text = _snippet_text(record.to_dict())
            if not text:
                continue
            rows.append(
                {
                    "evidence_file": str(path.relative_to(ROOT)),
                    "source": _record_first(record, ["source", "source_path", "filename", "path"]),
                    "source_path": _record_first(record, ["source_path", "path", "filename"]),
                    "row_index": _record_first(record, ["row_index", "index", "chunk_index", "evidence_id"]) or str(index),
                    "group": _record_first(record, ["group"]),
                    "datetime": _record_first(record, ["datetime", "month"]),
                    "toponym": _record_first(record, ["toponym", "parent_city"]),
                    "sentiment": _record_first(record, ["sentiment"]),
                    "migration_driver": _record_first(record, ["migration_driver", "driver"]),
                    "topic_id": _record_first(record, ["topic_id", "topic"]),
                    "text": text[:500],
                }
            )
            if len(rows) >= max_items:
                return rows
    return rows


def _record_first(record: pd.Series, keys: list[str]) -> str:
    for key in keys:
        value = str(record.get(key, "")).strip()
        if value:
            return value
    return ""


def _snippet_text(row: dict) -> str:
    for key in ["text", "excerpt", "summary", "snippet", "query", "content"]:
        value = str(row.get(key, "")).strip()
        if value:
            return value
    return ""


def _research_brief_limitations(manifest: dict, outcomes: dict, comparison: dict, key_tables: list[dict], evidence_snippets: list[dict]) -> list[str]:
    limitations: list[str] = []
    raw_limitations = manifest.get("limitations")
    if isinstance(raw_limitations, list):
        for item in raw_limitations:
            text = str(item).strip()
            if text:
                limitations.append(text)
    elif raw_limitations:
        limitations.append(str(raw_limitations))
    if not key_tables:
        limitations.append("No key tables were detected for this run output.")
    if not evidence_snippets:
        limitations.append("No evidence snippets were extracted from available artifacts.")
    if not (outcomes.get("rows") if isinstance(outcomes, dict) else []):
        limitations.append("Hypothesis outcomes are not available for this run.")
    if comparison == {}:
        limitations.append("A/B hypothesis comparison is unavailable (insufficient sessions).")
    return limitations


def _research_brief_output_dir(path_value: str = "") -> Path:
    if path_value:
        path = _safe_artifact_path(path_value)
        if path is not None and _is_allowed_artifact_root(path):
            path.mkdir(parents=True, exist_ok=True)
            return path
    preferred = ROOT / "data" / "output" / "web_research_briefs"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        return preferred
    except OSError:
        fallback = ROOT / "tmp_write_check" / "web_research_briefs"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _research_brief_filename(experiment_id: object, run_id: object, language: object = "en") -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    exp = str(experiment_id or "experiment")
    run = str(run_id or "run")
    lang = str(language or "en")
    raw = f"{exp}_{run}_{lang}"
    safe = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in raw)[:120]
    return f"{stamp}_{safe}_research_brief"


def _research_brief_texts(language: str) -> dict:
    if language == "ru":
        return {
            "title": "Research Brief",
            "hypothesis": "Гипотеза",
            "winner": "Кандидат-победитель",
            "comparison": "Сравнение A/B гипотез",
            "tables": "Ключевые таблицы",
            "evidence": "Фрагменты evidence",
            "limitations": "Ограничения",
            "unsupported": "Неподтвержденные утверждения",
            "none": "нет",
            "note": "Бриф собран только из локальных артефактов и требует проверки исследователем.",
        }
    return {
        "title": "Research Brief",
        "hypothesis": "Hypothesis",
        "winner": "Winner candidate",
        "comparison": "A/B hypothesis comparison",
        "tables": "Key tables",
        "evidence": "Evidence snippets",
        "limitations": "Limitations",
        "unsupported": "Unsupported claims",
        "none": "none",
        "note": "This brief is assembled from local artifacts only and requires researcher validation.",
    }


def _research_brief_markdown(brief: dict) -> list[str]:
    text = _research_brief_texts(str(brief.get("language") or "en"))
    lines = [
        f"# {text['title']}: {brief.get('title') or brief.get('experiment_id') or 'experiment'}",
        "",
        text["note"],
        "",
        "## Run",
        "",
        f"- Experiment: `{brief.get('experiment_id') or ''}`",
        f"- Run ID: `{brief.get('run_id') or ''}`",
        f"- Manifest: `{brief.get('manifest_path') or ''}`",
        f"- Output directory: `{brief.get('output_dir') or ''}`",
        f"- Primary report: `{brief.get('primary_report') or ''}`",
        "",
        f"## {text['hypothesis']}",
        "",
        brief.get("hypothesis") or "-",
        "",
        f"## {text['winner']}",
        "",
    ]
    winner = brief.get("winner") if isinstance(brief.get("winner"), dict) else {}
    if winner:
        lines.extend(
            [
                f"- Hypothesis: `{winner.get('hypothesis') or winner.get('hypothesis_key') or ''}`",
                f"- Score: `{winner.get('outcome_score')}`",
                f"- Status: `{winner.get('status')}`",
                f"- Last run: `{winner.get('latest_run_id') or ''}`",
                f"- Reason: `{winner.get('reason') or ''}`",
            ]
        )
    else:
        lines.append("-")
    lines.extend(["", f"## {text['comparison']}", ""])
    comparison = brief.get("comparison") if isinstance(brief.get("comparison"), dict) else {}
    metric_rows = comparison.get("metric_rows") if isinstance(comparison, dict) else []
    if metric_rows:
        frame = pd.DataFrame(metric_rows)
        columns = [column for column in ["metric_label", "a_label", "a_value", "b_label", "b_value", "delta"] if column in frame.columns]
        lines.extend(_markdown_table(frame[columns] if columns else frame))
    else:
        lines.append("-")
    lines.extend(["", f"## {text['tables']}", ""])
    table_rows = brief.get("key_tables") if isinstance(brief.get("key_tables"), list) else []
    if table_rows:
        frame = pd.DataFrame(table_rows)
        columns = [column for column in ["name", "path", "top_label", "top_value", "rows_sampled"] if column in frame.columns]
        lines.extend(_markdown_table(frame[columns] if columns else frame))
    else:
        lines.append("-")
    lines.extend(["", f"## {text['evidence']}", ""])
    snippets = brief.get("evidence_snippets") if isinstance(brief.get("evidence_snippets"), list) else []
    if snippets:
        for index, item in enumerate(snippets, start=1):
            lines.extend(
                [
                    f"### E{index}",
                    f"- Evidence file: `{item.get('evidence_file') or ''}`",
                    f"- Source: `{item.get('source') or item.get('source_path') or ''}`",
                    f"- Source path: `{item.get('source_path') or ''}`",
                    f"- Row/ID: `{item.get('row_index') or ''}`",
                    f"- Sentiment: `{item.get('sentiment') or ''}`; Driver: `{item.get('migration_driver') or ''}`; Topic: `{item.get('topic_id') or ''}`",
                    f"- Toponym: `{item.get('toponym') or ''}`",
                    "",
                    f"> {item.get('text') or ''}",
                    "",
                ]
            )
    else:
        lines.append("-")
    lines.extend(["", f"## {text['limitations']}", ""])
    limitations = brief.get("limitations") if isinstance(brief.get("limitations"), list) else []
    if limitations:
        for item in limitations:
            lines.append(f"- {item}")
    else:
        lines.append(f"- {text['none']}")
    lines.extend(["", f"## {text['unsupported']}", "", f"- {brief.get('unsupported_claims') or text['none']}", ""])
    return lines


def _manifest_for_packet(payload: dict) -> dict:
    manifest_path = str(payload.get("manifest_path") or "")
    if manifest_path:
        return _load_manifest_summary(manifest_path)
    experiment_id = str(payload.get("experiment") or payload.get("experiment_id") or "")
    if not experiment_id:
        return {"error": "Manifest path or experiment id is required"}
    manifests = [item for item in _run_manifests_payload() if item.get("experiment_id") == experiment_id]
    if not manifests:
        return {"error": f"No run manifest found for experiment: {experiment_id}"}
    return manifests[0]


def _run_packet_output_dir(path_value: str = "") -> Path:
    if path_value:
        path = _safe_artifact_path(path_value)
        if path is not None and _is_allowed_artifact_root(path):
            path.mkdir(parents=True, exist_ok=True)
            return path
    preferred = ROOT / "data" / "output" / "web_run_packets"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        return preferred
    except OSError:
        fallback = ROOT / "tmp_write_check" / "web_run_packets"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _packet_filename(manifest: dict) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    experiment = str(manifest.get("experiment_id") or "experiment")
    safe_experiment = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in experiment)[:80]
    return f"{stamp}_{safe_experiment}_run_packet.md"


def _run_packet_artifact_rows(
    manifest: dict,
    primary_report: dict | None,
    reports: list[dict],
    tables: list[dict],
    evidence: list[dict],
    configs: list[dict],
) -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()

    def add(kind: str, item: dict | None) -> None:
        if not item or not item.get("path") or item["path"] in seen:
            return
        seen.add(item["path"])
        rows.append({"kind": kind, "name": item.get("name") or Path(item["path"]).name, "path": item["path"]})

    manifest_path = manifest.get("path")
    if manifest_path:
        add("manifest", {"path": manifest_path, "name": Path(str(manifest_path)).name})
    add("primary_report", primary_report)
    for kind, items in (("report", reports), ("table", tables), ("evidence", evidence), ("config", configs)):
        for item in items:
            add(kind, item)
    return rows


def _run_comparison_output_dir(path_value: str = "") -> Path:
    if path_value:
        path = _safe_artifact_path(path_value)
        if path is not None and _is_allowed_artifact_root(path):
            path.mkdir(parents=True, exist_ok=True)
            return path
    preferred = ROOT / "data" / "output" / "web_run_comparisons"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        return preferred
    except OSError:
        fallback = ROOT / "tmp_write_check" / "web_run_comparisons"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _run_comparison_filename(comparison: dict) -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime())
    experiment_a = str((comparison.get("a") or {}).get("experiment_id") or "a")
    experiment_b = str((comparison.get("b") or {}).get("experiment_id") or "b")
    raw = f"{experiment_a}_vs_{experiment_b}"
    safe = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in raw)[:100]
    return f"{stamp}_{safe}_run_comparison"


def _run_comparison_markdown(comparison: dict) -> list[str]:
    manifest_a = comparison.get("a") or {}
    manifest_b = comparison.get("b") or {}
    artifacts = comparison.get("artifacts") or {}
    title = f"{manifest_a.get('experiment_id') or 'A'} vs {manifest_b.get('experiment_id') or 'B'}"
    lines = [
        f"# Run Comparison: {title}",
        "",
        "Generated from local run manifests and output artifacts. Treat this as a reproducibility aid, not as a final interpretation.",
        "",
        "## Compared runs",
        "",
        "| Field | A | B |",
        "| --- | --- | --- |",
        f"| Manifest | `{manifest_a.get('path') or ''}` | `{manifest_b.get('path') or ''}` |",
        f"| Experiment | `{manifest_a.get('experiment_id') or ''}` | `{manifest_b.get('experiment_id') or ''}` |",
        f"| Runner | `{manifest_a.get('runner') or ''}` | `{manifest_b.get('runner') or ''}` |",
        f"| Output directory | `{manifest_a.get('output_dir') or ''}` | `{manifest_b.get('output_dir') or ''}` |",
        "",
        "## Parameter and metadata differences",
        "",
    ]
    differences = comparison.get("differences") or []
    if differences:
        frame = pd.DataFrame(differences)
        lines.extend(_markdown_table(frame[["section", "field", "a", "b"]] if {"section", "field", "a", "b"}.issubset(frame.columns) else frame))
    else:
        lines.extend(["No differences found in compared manifest summary fields or key artifact profiles.", ""])
    lines.extend([
        "",
        "## Artifact counts",
        "",
        "| Kind | A | B |",
        "| --- | ---: | ---: |",
    ])
    counts_a = ((artifacts.get("a") or {}).get("counts") or {})
    counts_b = ((artifacts.get("b") or {}).get("counts") or {})
    for key in ["reports", "tables", "evidence", "configs"]:
        lines.append(f"| {key} | {counts_a.get(key, 0)} | {counts_b.get(key, 0)} |")
    lines.extend(["", "## Key table comparison", ""])
    table_rows = comparison.get("table_comparisons") or []
    if table_rows:
        lines.extend(["| Table | A rows sampled | A preview | B rows sampled | B preview |", "| --- | ---: | --- | ---: | --- |"])
        for row in table_rows:
            profile_a = row.get("a") or {}
            profile_b = row.get("b") or {}
            lines.append(
                "| "
                + " | ".join(
                    _md_cell(value)
                    for value in [
                        row.get("table") or "",
                        profile_a.get("rows_sampled", "missing") if profile_a else "missing",
                        profile_a.get("preview", "") if profile_a else "",
                        profile_b.get("rows_sampled", "missing") if profile_b else "missing",
                        profile_b.get("preview", "") if profile_b else "",
                    ]
                )
                + " |"
            )
    else:
        lines.append("No comparable key tables found.")
    lines.extend([
        "",
        "## Review notes",
        "",
        "- Use this comparison to decide which run/report/evidence files need closer review.",
        "- Do not treat table deltas as causal findings without checking source texts and evidence snippets.",
        "",
    ])
    return lines


def _markdown_table(frame: pd.DataFrame) -> list[str]:
    if frame.empty:
        return ["No rows.", ""]
    columns = [str(column) for column in frame.columns]
    rows = ["| " + " | ".join(_md_cell(column) for column in columns) + " |"]
    rows.append("| " + " | ".join("---" for _ in columns) + " |")
    for row in frame.astype(str).to_dict(orient="records"):
        rows.append("| " + " | ".join(_md_cell(row.get(column, "")) for column in columns) + " |")
    return rows


def _md_cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")[:300]


def _load_manifest_summary(path_value: str) -> dict:
    path = _safe_artifact_path(path_value)
    if path is None or not path.exists() or path.name != "run_manifest.json":
        return {"error": "Run manifest not found or path is not allowed"}
    try:
        # utf-8-sig handles BOM-prefixed manifests produced by some Windows editors.
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace") or "{}")
    except json.JSONDecodeError:
        return {"error": f"Run manifest is not valid JSON: {path.relative_to(ROOT)}"}
    experiment = data.get("experiment", {}) if isinstance(data, dict) else {}
    result = data.get("result", {}) if isinstance(data, dict) else {}
    run_meta = data.get("_web_run", {}) if isinstance(data, dict) else {}
    run_id = run_meta.get("run_id") if isinstance(run_meta, dict) else None
    if not run_id:
        run_id = _manifest_run_id_from_path(path)
    return {
        "path": str(path.relative_to(ROOT)),
        "run_id": run_id,
        "experiment_id": experiment.get("id"),
        "title": experiment.get("title"),
        "runner": experiment.get("runner"),
        "contract": experiment.get("agent_contract"),
        "params": data.get("params", {}) if isinstance(data, dict) else {},
        "output_dir": result.get("output_dir") if isinstance(result, dict) else None,
        "report_path": result.get("report_path") if isinstance(result, dict) else None,
        "evidence_items": result.get("evidence_items") if isinstance(result, dict) else None,
        "limitations": result.get("limitations") if isinstance(result, dict) else None,
        "sample_size": result.get("sample_size") if isinstance(result, dict) else None,
    }


def _manifest_run_id_from_path(path: Path) -> str | None:
    try:
        parts = path.resolve().parts
    except OSError:
        return None
    for index, value in enumerate(parts):
        if value != "manifests":
            continue
        if index + 1 < len(parts):
            return str(parts[index + 1])
    return None


def _registry_payload() -> list[dict]:
    try:
        return load_registry(ROOT / "experiments" / "registry.yaml")
    except Exception:
        return []


def _project_state(config: dict, files: dict, experiments: list[dict]) -> dict:
    datasets = _dataset_payload(config)
    outputs = _outputs_payload(files)
    agents = _agents_payload(experiments)
    readiness = []
    if not datasets:
        readiness.append({"status": "missing", "label": "No configured datasets found"})
    elif any(item["exists"] for item in datasets):
        readiness.append({"status": "ready", "label": "At least one configured dataset is available"})
    else:
        readiness.append({"status": "missing", "label": "Configured datasets are not available"})
    readiness.append({"status": "ready" if experiments else "missing", "label": f"{len(experiments)} registry experiments available"})
    readiness.append({"status": "ready" if files.get("discovery") else "missing", "label": "Discovery outputs available" if files.get("discovery") else "Discovery outputs not found"})
    readiness.append({"status": "ready" if outputs["agent_artifacts"] else "missing", "label": "Agent artifacts available" if outputs["agent_artifacts"] else "Agent artifacts not created yet"})
    return {"datasets": datasets, "outputs": outputs, "agents": agents, "readiness": readiness}


def _dataset_payload(config: dict) -> list[dict]:
    raw_inputs = config.get("input_paths") or [{"path": config.get("input_path"), "source": "default"}]
    result = []
    for item in raw_inputs:
        if isinstance(item, str):
            path_value = item
            source = _source_from_name(item)
        else:
            path_value = item.get("path")
            source = item.get("source") or _source_from_name(path_value)
        if not path_value:
            continue
        path = _resolve_dataset_path(path_value)
        info = {"path": path_value, "resolved_path": str(path.relative_to(ROOT)) if path and path.exists() else path_value, "source": source, "exists": bool(path and path.exists())}
        if path and path.exists():
            info.update(_dataset_file_info(path))
        result.append(info)
    return result


def _resolve_dataset_path(path_value: str) -> Path | None:
    candidates = [ROOT / path_value, ROOT / "DS" / Path(path_value).name]
    return next((path for path in candidates if path.exists()), candidates[0])


def _dataset_file_info(path: Path) -> dict:
    info = {"name": path.name, "size": path.stat().st_size, "columns": [], "sample_rows": [], "row_count": None, "row_count_note": "not scanned"}
    if path.suffix.lower() != ".csv":
        return info
    try:
        if _needs_line_parser(path):
            sample = next(_load_line_parsed_csv(path, _source_from_name(path.name), 5), pd.DataFrame())
        else:
            sample = pd.read_csv(path, nrows=5, encoding="utf-8", on_bad_lines="skip")
        info["columns"] = sample.columns.tolist()
        info["sample_rows"] = sample.fillna("").astype(str).to_dict(orient="records")
        if path.stat().st_size <= 50_000_000:
            with path.open("rb") as handle:
                info["row_count"] = max(sum(1 for _ in handle) - 1, 0)
            info["row_count_note"] = "full count"
        else:
            info["row_count_note"] = "large file; row count is computed by pipeline runs"
    except Exception as exc:
        info["error"] = str(exc)
    return info


def _source_from_name(path_value: str | None) -> str:
    name = Path(path_value or "").name.lower()
    if "telegram" in name:
        return "telegram"
    if "youtube" in name:
        return "youtube"
    return "unknown"


def _outputs_payload(files: dict) -> dict:
    return {
        "pipeline_csv": len(files.get("pipeline", [])),
        "discovery_csv": len(files.get("discovery", [])),
        "literature_reports": len(files.get("literature_summaries", [])),
        "agent_artifacts": len(_agent_file_info()),
    }


def _coding_workflow_payload() -> dict:
    codebooks = _file_info(ROOT / "codebooks", {".yaml", ".yml", ".csv"})
    samples = _file_info(ROOT / "data" / "annotation" / "samples", {".csv", ".xlsx"})
    imported = _file_info(ROOT / "data" / "annotation" / "imported", {".csv", ".xlsx"})
    annotation_reports = _file_info(ROOT / "data" / "annotation" / "reports", {".md", ".json", ".csv"})
    output_coding = _file_info(ROOT / "data" / "output" / "coding", {".md", ".json", ".csv", ".xlsx"})
    matrices = [item for item in output_coding if "matrices" in item["path"].replace("\\", "/")]
    coded_segments = [item for item in output_coding if "coded_segments" in item["path"].replace("\\", "/")]
    reports = [item for item in output_coding if "reports" in item["path"].replace("\\", "/")]
    docs = [
        item for item in _file_info(ROOT / "docs", {".md"})
        if item["name"] in {"coding_workflow.md", "DEPLOY_WINDOWS_SOCIOLOGIST.md"}
    ]
    steps = [
        {
            "id": "codebook",
            "title": "Codebook and schema",
            "status": "ready" if codebooks else "missing",
            "description": "Validate the coding taxonomy and annotation schema before sampling.",
            "artifacts": codebooks,
            "command": "python -m src.coding.cli validate-codebook --codebook codebooks/migration_codebook.yaml --export-csv data/output/coding/codebook.csv",
        },
        {
            "id": "sample",
            "title": "Annotation sample",
            "status": "ready" if samples else "missing",
            "description": "Build a reproducible sample from enriched corpus rows.",
            "artifacts": samples,
            "command": "python -m src.coding.cli sample --input data/output/documents_enriched.csv --output data/annotation/samples/sample.xlsx --strategy stratified_toponym_period --n 500",
        },
        {
            "id": "template",
            "title": "Coder template",
            "status": "ready" if any(item["name"].endswith(".xlsx") for item in samples) else "missing",
            "description": "Create an XLSX template with annotations, codebook and instructions sheets.",
            "artifacts": samples,
            "command": "python -m src.coding.cli template --sample data/annotation/samples/sample.xlsx --schema codebooks/annotation_schema.yaml --codebook codebooks/migration_codebook.yaml --output data/annotation/samples/template.xlsx --coder-id coder_a",
        },
        {
            "id": "import",
            "title": "Validated annotations",
            "status": "ready" if imported else "missing",
            "description": "Import completed coder files and validate them against schema/codebook.",
            "artifacts": imported,
            "command": "python -m src.coding.cli import --input data/annotation/completed/coder_a.xlsx --schema codebooks/annotation_schema.yaml --codebook codebooks/migration_codebook.yaml --output data/annotation/imported/coder_a_validated.csv",
        },
        {
            "id": "agreement",
            "title": "Inter-coder agreement",
            "status": "ready" if annotation_reports else "missing",
            "description": "Compute agreement and confusion matrices for overlapping coder files.",
            "artifacts": annotation_reports,
            "command": "python -m src.coding.cli agreement --a data/annotation/imported/coder_a_validated.csv --b data/annotation/imported/coder_b_validated.csv --fields migration_driver message_type manual_sentiment",
        },
        {
            "id": "analysis",
            "title": "Segments, matrices and report",
            "status": "ready" if (matrices or coded_segments or reports) else "missing",
            "description": "Export coded segments, mixed-methods matrices and a manual coding report.",
            "artifacts": [*matrices, *coded_segments, *reports],
            "command": "python -m src.coding.cli report --annotations data/annotation/imported/all_annotations.csv --output data/output/coding/reports/manual_coding_report.md",
        },
    ]
    return {
        "steps": steps,
        "docs": docs,
        "files": {
            "codebooks": codebooks,
            "samples": samples,
            "imported": imported,
            "annotation_reports": annotation_reports,
            "matrices": matrices,
            "coded_segments": coded_segments,
            "reports": reports,
        },
        "counts": {
            "ready_steps": sum(1 for item in steps if item["status"] == "ready"),
            "total_steps": len(steps),
            "codebooks": len(codebooks),
            "samples": len(samples),
            "imported": len(imported),
            "reports": len(annotation_reports) + len(reports),
            "matrices": len(matrices),
            "coded_segments": len(coded_segments),
        },
    }


def _run_manifests_payload() -> list[dict]:
    roots = [ROOT / "data", RUNTIME_ROOT]
    result = []
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("run_manifest.json")):
            summary = _load_manifest_summary(str(path.relative_to(ROOT)))
            if not summary.get("error"):
                summary["manifest_mtime"] = path.stat().st_mtime
                result.append(summary)
    result.sort(key=lambda item: item.get("manifest_mtime") or 0.0, reverse=True)
    return result[:100]


def _experiment_outputs_payload(experiments: list[dict]) -> list[dict]:
    manifests = _run_manifests_payload()
    by_experiment: dict[str, dict] = {}
    for manifest in manifests:
        exp_id = manifest.get("experiment_id")
        if not exp_id:
            continue
        current = by_experiment.get(exp_id)
        if current is None or (manifest.get("manifest_mtime") or 0.0) > (current.get("manifest_mtime") or 0.0):
            by_experiment[exp_id] = manifest
    result = []
    for experiment in experiments:
        exp_id = experiment.get("id")
        manifest = by_experiment.get(exp_id, {})
        output_dir = manifest.get("output_dir")
        files = _artifact_files_for_output(output_dir)
        files.extend(_linked_artifacts_for_experiment(exp_id, manifest))
        files = _dedupe_artifacts(files)
        reports = [item for item in files if item["kind"] == "report"]
        evidence = [item for item in files if item["kind"] == "evidence"]
        tables = [item for item in files if item["kind"] == "table"]
        configs = [item for item in files if item["kind"] == "config"]
        primary_report = _primary_report(manifest, reports)
        key_table = _primary_table(exp_id, tables)
        key_evidence = _primary_evidence(exp_id, evidence)
        params = _manifest_params(manifest.get("params"))
        result.append({
            "id": exp_id,
            "title": experiment.get("title"),
            "runner": experiment.get("runner"),
            "status": "ready" if primary_report else "not_run",
            "hypothesis": params.get("hypothesis", ""),
            "report_language": params.get("report_language"),
            "last_params": params,
            "manifest_path": manifest.get("path"),
            "last_run_at": manifest.get("manifest_mtime"),
            "output_dir": output_dir,
            "primary_report": primary_report,
            "reports": reports,
            "evidence": evidence,
            "tables": tables,
            "configs": configs,
            "key_table": key_table,
            "key_evidence": key_evidence,
            "counts": {"reports": len(reports), "evidence": len(evidence), "tables": len(tables)},
        })
    return result


def _manifest_params(raw: object) -> dict[str, str | int | float | bool]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str | int | float | bool] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, (str, int, float, bool)):
            result[key] = value
    return result


def _artifact_files_for_output(output_dir: str | None) -> list[dict]:
    if not output_dir:
        return []
    try:
        root = (ROOT / output_dir).resolve()
    except OSError:
        return []
    if not root.exists() or not _is_allowed_artifact_root(root):
        return []
    result = []
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in {".md", ".json", ".csv"}:
            result.append({
                "path": str(path.relative_to(ROOT)),
                "name": path.name,
                "size": path.stat().st_size,
                "kind": _artifact_kind(path),
            })
    return result


def _artifact_kind(path: Path) -> str:
    name = path.name.lower()
    if path.suffix.lower() == ".md":
        return "report"
    if path.suffix.lower() == ".csv":
        return "table"
    if "evidence" in name:
        return "evidence"
    if "manifest" in name or "config" in name or "context_pack" in name:
        return "config"
    return "evidence"


def _linked_artifacts_for_experiment(exp_id: str | None, manifest: dict) -> list[dict]:
    if exp_id != "research_story_e2e":
        return []
    output_dir = manifest.get("output_dir")
    if not output_dir:
        return []
    try:
        root = (ROOT / str(output_dir)).resolve()
    except OSError:
        return []
    if not root.exists() or not _is_allowed_artifact_root(root):
        return []

    summary_path = root / "research_story_e2e_summary.json"
    if not summary_path.exists():
        return []

    summary = _read_json(summary_path)
    if not isinstance(summary, dict):
        return []

    linked: list[dict] = []
    outputs = summary.get("outputs")
    if isinstance(outputs, dict):
        for value in outputs.values():
            artifact = _artifact_from_path_value(value)
            if artifact:
                linked.append(artifact)

    steps = summary.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            artifact = _artifact_from_path_value(step.get("report_path"))
            if artifact:
                linked.append(artifact)
            output_artifacts = _step_output_artifacts(step.get("step"), step.get("output_dir"))
            linked.extend(output_artifacts)
    return linked


def _read_json(path: Path) -> dict | list | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
    except Exception:
        return None
    if isinstance(value, (dict, list)):
        return value
    return None


def _artifact_from_path_value(path_value: object) -> dict | None:
    if not path_value:
        return None
    try:
        raw = Path(str(path_value))
    except Exception:
        return None
    try:
        path = raw.resolve() if raw.is_absolute() else (ROOT / raw).resolve()
    except OSError:
        return None
    if not path.exists() or not path.is_file():
        return None
    if path.suffix.lower() not in {".md", ".json", ".csv"}:
        return None
    if not _is_allowed_artifact_root(path):
        return None
    return {
        "path": str(path.relative_to(ROOT)),
        "name": path.name,
        "size": path.stat().st_size,
        "kind": _artifact_kind(path),
    }


def _step_output_artifacts(step_name: object, output_dir: object) -> list[dict]:
    if not output_dir:
        return []
    files_by_step = {
        "toponym": [
            "toponym_research_report.md",
            "toponym_frequency.csv",
            "source_comparison.csv",
            "topics_per_toponym.csv",
            "sentiment_per_toponym.csv",
            "migration_driver_distribution.csv",
            "texts_by_toponym_manifest.json",
            "toponym_evidence_pack.json",
        ],
        "place_perception": [
            "place_perception_report.md",
            "place_perception_distribution.csv",
            "place_perception_by_toponym.csv",
            "place_perception_by_source.csv",
            "place_perception_evidence.json",
        ],
        "migration_narrative": [
            "migration_narrative_report.md",
            "migration_narrative_matrix.csv",
            "migration_narrative_evidence.json",
        ],
        "sampling": [
            "coding_sample_by_toponym.csv",
            "coding_sample.csv",
            "coding_codebook_toponym.md",
            "coding_codebook.md",
            "coding_manifest_toponym.json",
            "coding_manifest.json",
        ],
    }
    step = str(step_name or "").strip().lower()
    expected = files_by_step.get(step, [])
    if not expected:
        return []
    base = _artifact_from_path_value(output_dir)
    if base is not None and base["kind"] in {"report", "table", "evidence", "config"}:
        # output_dir can unexpectedly point to a file in hand-written manifests.
        return [base]
    root = Path(str(output_dir))
    if not root.is_absolute():
        root = (ROOT / root).resolve()
    if not root.exists() or not root.is_dir() or not _is_allowed_artifact_root(root):
        return []
    result: list[dict] = []
    for name in expected:
        artifact = _artifact_from_path_value(root / name)
        if artifact:
            result.append(artifact)
    return result


def _dedupe_artifacts(files: list[dict]) -> list[dict]:
    seen: set[str] = set()
    result: list[dict] = []
    for item in files:
        path = str(item.get("path") or "")
        if not path or path in seen:
            continue
        seen.add(path)
        result.append(item)
    return result


def _primary_report(manifest: dict, reports: list[dict]) -> dict | None:
    report_path = manifest.get("report_path")
    if report_path:
        normalized = str(report_path).replace("/", "\\")
        for report in reports:
            if report["path"].replace("/", "\\") == normalized:
                return report
    return reports[0] if reports else None


def _primary_table(exp_id: str | None, tables: list[dict]) -> dict | None:
    if not tables:
        return None
    priority = {
        "toponym_research_workflow": ["toponym_frequency.csv", "top_10_toponyms.csv", "source_comparison.csv"],
        "research_story_e2e": ["research_story_e2e_steps.csv", "migration_narrative_matrix.csv", "coding_sample_by_toponym.csv", "coding_sample.csv"],
        "migration_narratives": ["migration_narrative_matrix.csv", "migration_driver_distribution.csv"],
        "place_perception": ["place_perception_distribution.csv", "place_perception_by_toponym.csv"],
        "sampling_coding": ["coding_sample_by_toponym.csv", "coding_sample.csv"],
    }.get(str(exp_id or ""), [])
    for preferred in priority:
        for table in tables:
            if table.get("name") == preferred:
                return table
    return tables[0]


def _primary_evidence(exp_id: str | None, evidence: list[dict]) -> dict | None:
    if not evidence:
        return None
    priority = {
        "toponym_research_workflow": ["toponym_evidence_pack.json"],
        "place_perception": ["place_perception_evidence.json"],
        "migration_narratives": ["migration_narrative_evidence.json"],
        "literature_bridge": ["literature_corpus_bridge.json"],
    }.get(str(exp_id or ""), [])
    for preferred in priority:
        for item in evidence:
            if item.get("name") == preferred:
                return item
    return evidence[0]


def _is_allowed_artifact_root(path: Path) -> bool:
    return any(str(path).startswith(str(root)) for root in _allowed_roots())


def _agents_payload(experiments: list[dict]) -> list[dict]:
    return [
        {
            "id": item.get("id"),
            "title": item.get("title"),
            "runner": item.get("runner"),
            "contract": item.get("agent_contract"),
            "status": item.get("status", "unknown"),
            "expected_outputs": item.get("expected_outputs", []),
        }
        for item in experiments
    ]


def _methods_payload(config: dict) -> list[dict]:
    return [
        {
            "id": "language_detection",
            "title": "Language detection",
            "backend": config.get("language_detection", {}).get("backend", "rule-based"),
            "stage": "preprocessing",
            "inputs": ["clean_text"],
            "outputs": ["language"],
            "quality_gates": ["ru/en/uz/th/other labels only", "rule-based fallback available"],
            "experiments": ["corpus_context"],
            "limitations": "Short mixed-language comments remain hard to classify.",
        },
        {
            "id": "sentiment",
            "title": "Sentiment",
            "backend": config.get("sentiment", {}).get("backend", "rule-based"),
            "stage": "classification",
            "inputs": ["text"],
            "outputs": ["sentiment"],
            "quality_gates": ["stable baseline labels", "examples reviewed in reports"],
            "experiments": ["place_perception", "toponym_urban_space"],
            "limitations": "Rule-based sentiment is a baseline, not a final affect model.",
        },
        {
            "id": "topics",
            "title": "Topic modeling",
            "backend": config.get("topic_model", {}).get("backend", "kmeans"),
            "stage": "exploration",
            "inputs": ["embeddings", "text"],
            "outputs": ["topic_id", "topic_labels"],
            "quality_gates": ["topic labels require human review", "hash backend available for smoke tests"],
            "experiments": ["corpus_context", "toponym_urban_space"],
            "limitations": "Topic labels require human review.",
        },
        {
            "id": "toponyms",
            "title": "Toponym extraction",
            "backend": "dictionary",
            "stage": "place extraction",
            "inputs": ["text"],
            "outputs": ["toponyms", "city/district stats"],
            "quality_gates": ["dangerous aliases removed", "districts mapped to parent city"],
            "experiments": ["toponym_urban_space", "literature_bridge"],
            "limitations": "Dictionary extraction misses unseen aliases and ambiguous place names.",
        },
        {
            "id": "migration_drivers",
            "title": "Migration drivers",
            "backend": "rule-based taxonomy",
            "stage": "classification",
            "inputs": ["text"],
            "outputs": ["migration_driver"],
            "quality_gates": ["transparent taxonomy", "distribution exported"],
            "experiments": ["migration_narratives", "toponym_urban_space"],
            "limitations": "Transparent heuristic labels require validation.",
        },
        {
            "id": "place_perception",
            "title": "Place perception",
            "backend": "rule-based taxonomy",
            "stage": "interpretive support",
            "inputs": ["text", "toponyms"],
            "outputs": ["place_perception"],
            "quality_gates": ["examples exported", "no unsupported final claims"],
            "experiments": ["place_perception"],
            "limitations": "Designed for exploration and manual coding support.",
        },
    ]


def _safety_payload() -> dict:
    return {
        "execution_model": "registry-only experiments",
        "forbidden": [
            "arbitrary shell commands from UI",
            "web scraping",
            "paywall bypass",
            "LLM claims without evidence",
        ],
        "allowed_read_roots": ["data", "tmp_write_check", "queries"],
        "allowed_write_roots": ["data/web_runs", "tmp_write_check"],
        "review_gates": [
            "local artifacts only",
            "evidence paths preserved",
            "run manifests recorded",
            "report bundles marked for human review",
        ],
    }


def _experiment_by_id(experiment_id: str) -> dict:
    for item in _registry_payload():
        if item.get("id") == experiment_id and item.get("runner") in AGENT_RUNNERS:
            return item
    raise ValueError(f"Unknown registry experiment: {experiment_id}")


def _agent_file_info() -> list[dict]:
    roots = [ROOT / "data"]
    roots.extend(path for path in RUNTIME_ROOT.glob("agent_*") if path.is_dir())
    suffixes = {".md", ".json", ".csv"}
    result = []
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_file() and path.suffix.lower() in suffixes and ("agent_" in str(path) or "agent" in path.name):
                result.append({"path": str(path.relative_to(ROOT)), "name": path.name, "size": path.stat().st_size})
    return result[:200]


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _csv_info(directory: Path) -> list[dict]:
    return _file_info(directory, {".csv"})


def _file_info(directory: Path, suffixes: set[str]) -> list[dict]:
    if not directory.exists():
        return []
    result = []
    for path in sorted(directory.rglob("*")):
        if path.is_file() and path.suffix.lower() in suffixes:
            result.append({"path": str(path.relative_to(ROOT)), "name": path.name, "size": path.stat().st_size})
    return result


def _chart_from_csv(path: Path, label_column: str, value_column: str, limit: int | None = None) -> dict:
    if not path.exists():
        return {"labels": [], "values": []}
    frame = pd.read_csv(path)
    if label_column not in frame or value_column not in frame:
        return {"labels": [], "values": []}
    if limit:
        frame = frame.head(limit)
    return {"labels": frame[label_column].astype(str).tolist(), "values": frame[value_column].fillna(0).astype(float).tolist()}


def _value_counts(path: Path, column: str) -> dict:
    if not path.exists():
        return {"labels": [], "values": []}
    frame = pd.read_csv(path)
    if column not in frame:
        return {"labels": [], "values": []}
    counts = frame[column].fillna("unknown").astype(str).value_counts()
    return {"labels": counts.index.tolist(), "values": counts.astype(float).tolist()}


def _safe_data_path(path_value: str) -> Path | None:
    try:
        path = (ROOT / path_value).resolve()
    except OSError:
        return None
    if any(str(path).startswith(str(root)) for root in _allowed_roots()):
        return path
    return None


def _safe_int(value: object, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _safe_report_path(path_value: str) -> Path | None:
    try:
        path = (ROOT / path_value).resolve()
    except OSError:
        return None
    if any(str(path).startswith(str(root)) for root in _allowed_roots()):
        return path
    return None


def _safe_artifact_path(path_value: str) -> Path | None:
    try:
        path = (ROOT / path_value).resolve()
    except OSError:
        return None
    if any(str(path).startswith(str(root)) for root in _allowed_roots()):
        return path
    return None


def run(host: str = "127.0.0.1", port: int = 8765) -> None:
    server = ThreadingHTTPServer((host, port), WebHandler)
    print(f"Web UI: http://{host}:{port}")
    server.serve_forever()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Digital Migration web UI")
    parser.add_argument("--host", default=os.environ.get("MIGRATION_WEB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("MIGRATION_WEB_PORT", "8765")))
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    run(host=args.host, port=args.port)
