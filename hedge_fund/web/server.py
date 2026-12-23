"""Local backtest viewer — `aihf web`.

Serves one static page plus two JSON endpoints over the result files a
backtest already writes to ~/.hedge-fund/research/. Standard library only,
bound to 127.0.0.1: this is a personal viewer for your own runs, not a
hosted service, so there is deliberately no login and no external bind.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from hedge_fund import paths

VIEWER_HTML = Path(__file__).resolve().parent / "viewer.html"
DEFAULT_PORT = 8765


def list_runs(research_dir: Path | None = None) -> list[dict]:
    """Summaries of every readable result JSON, newest file first.

    Unreadable or malformed files are skipped, never fatal — the research
    dir is disposable user data and one bad file must not hide the rest.
    """
    directory = Path(research_dir) if research_dir is not None else paths.RESEARCH_DIR
    if not directory.is_dir():
        return []
    runs = []
    for path in sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        metrics = data.get("metrics") or {}
        runs.append({
            "file": path.name,
            "fund": data.get("fund"),
            "start": data.get("start"),
            "end": data.get("end"),
            "universe": data.get("universe") or [],
            "total_return_pct": metrics.get("total_return_pct"),
        })
    return runs


def load_run(name: str, research_dir: Path | None = None) -> dict | None:
    """One result by file name. Basename-only: no path traversal out of
    the research dir, whatever the query string asks for."""
    directory = Path(research_dir) if research_dir is not None else paths.RESEARCH_DIR
    safe = Path(name).name
    if not safe.endswith(".json"):
        return None
    path = directory / safe
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def make_handler(research_dir: Path | None = None):
    directory = Path(research_dir) if research_dir is not None else paths.RESEARCH_DIR

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep the terminal quiet
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload) -> None:
            self._send(status, json.dumps(payload).encode(), "application/json")

        def do_GET(self) -> None:  # noqa: N802 (http.server API)
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                try:
                    self._send(200, VIEWER_HTML.read_bytes(), "text/html; charset=utf-8")
                except OSError:
                    self._json(500, {"error": "viewer page missing from package"})
            elif parsed.path == "/api/analyze":
                ticker = (parse_qs(parsed.query).get("ticker") or [""])[0]
                try:
                    from hedge_fund.web.analyze import analyze_ticker
                    self._json(200, analyze_ticker(ticker))
                except Exception as exc:
                    self._json(400, {"error": str(exc)})
            elif parsed.path == "/api/runs":
                self._json(200, {"dir": str(directory), "runs": list_runs(directory)})
            elif parsed.path == "/api/run":
                name = (parse_qs(parsed.query).get("name") or [""])[0]
                run = load_run(name, directory)
                if run is None:
                    self._json(404, {"error": f"no readable run named {name!r}"})
                else:
                    self._json(200, run)
            else:
                self._json(404, {"error": "not found"})

    return Handler


def serve(port: int = DEFAULT_PORT, research_dir: Path | None = None) -> None:
    """Run the viewer until Ctrl-C. Localhost only, by design."""
    directory = Path(research_dir) if research_dir is not None else paths.RESEARCH_DIR
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(directory))
    print(f"Backtest viewer: http://127.0.0.1:{port}  (reading {directory})")
    print("Ctrl-C to stop. Local only — nothing is exposed to the network.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
