"""Tests for the local backtest viewer (data layer + HTTP routes)."""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

from hedge_fund.web.server import list_runs, load_run, make_handler

RUN = {
    "fund": "example-fund",
    "start": "2025-11-03",
    "end": "2025-11-14",
    "rebalance": "weekly",
    "benchmark": "SPY",
    "universe": ["AAPL", "GOOGL"],
    "capital": 100000.0,
    "dates": ["2025-11-03", "2025-11-14"],
    "nav": [100000.0, 100474.75],
    "benchmark_nav": [100000.0, 98300.0],
    "metrics": {"total_return_pct": 0.0047, "benchmark_return_pct": -0.017,
                "sharpe_ratio": 4.53, "max_drawdown_pct": 0.002,
                "n_cycles": 2, "n_orders": 2, "trading_cost": 27.0},
    "records": [],
}


def _write(tmp_path, name="example-fund-2025-11-03-2025-11-14-x.json", data=RUN):
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


def test_list_runs_summarizes_and_skips_garbage(tmp_path):
    _write(tmp_path)
    (tmp_path / "broken.json").write_text("{not json")
    (tmp_path / "list.json").write_text("[1, 2]")
    runs = list_runs(tmp_path)
    assert len(runs) == 1
    assert runs[0]["fund"] == "example-fund"
    assert runs[0]["total_return_pct"] == 0.0047


def test_list_runs_missing_dir_is_empty(tmp_path):
    assert list_runs(tmp_path / "nope") == []


def test_load_run_round_trips(tmp_path):
    path = _write(tmp_path)
    assert load_run(path.name, tmp_path)["nav"][-1] == 100474.75


def test_load_run_rejects_traversal_and_non_json(tmp_path):
    _write(tmp_path)
    assert load_run("../secret.json", tmp_path) is None
    assert load_run("example-fund.txt", tmp_path) is None
    assert load_run("missing.json", tmp_path) is None


def test_http_routes(tmp_path):
    _write(tmp_path)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_path))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/").read().decode()
        assert "Backtest viewer" in page
        runs = json.loads(urllib.request.urlopen(base + "/api/runs").read())
        assert runs["runs"][0]["fund"] == "example-fund"
        name = runs["runs"][0]["file"]
        run = json.loads(urllib.request.urlopen(base + f"/api/run?name={name}").read())
        assert run["metrics"]["n_cycles"] == 2
        try:
            urllib.request.urlopen(base + "/api/run?name=missing.json")
            raise AssertionError("expected 404")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404
    finally:
        server.shutdown()
        server.server_close()
