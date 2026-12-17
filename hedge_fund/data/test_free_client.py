"""Free provider tests — offline fixtures, no network, no keys.

EDGAR fixtures are trimmed real companyfacts payloads (only the concepts
the metrics builder reads, filed since 2019), recorded 2026-12-17.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
import requests

from hedge_fund.data.edgar import EdgarClient, EdgarError, _build_rows, _quarterly_series
from hedge_fund.data.factory import data_provider, has_data_access, make_data_client
from hedge_fund.data.free_client import FreeDataClient
from hedge_fund.data.yahoo import YahooClient, YahooError, parse_chart_payload, parse_nasdaq_earnings
from hedge_fund.signals.pead import PEADModel

FIXTURES = Path(__file__).parent / "fixtures"


def _payload(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}_companyfacts.json").read_text())


# ---------------------------------------------------------------------------
# EDGAR metrics
# ---------------------------------------------------------------------------

def test_aapl_ttm_metrics_match_known_values():
    rows = _build_rows("AAPL", _payload("aapl"), date(2026, 12, 17), 20, lambda d: 300.0)
    assert len(rows) == 20
    latest = rows[0]
    assert latest.report_period == "2026-09-26"
    assert latest.filing_date == "2026-11-03"
    # FY2026: gross profit 233.6B on revenue 478.8B; net income 132.2B.
    assert latest.gross_margin == pytest.approx(0.4879, abs=0.001)
    assert latest.net_margin == pytest.approx(0.2760, abs=0.001)
    assert latest.earnings_per_share == pytest.approx(11.96, abs=0.05)
    assert latest.free_cash_flow_per_share is not None and latest.free_cash_flow_per_share > 0
    assert latest.market_cap is not None and latest.market_cap > 1e12
    assert latest.price_to_earnings_ratio == pytest.approx(300.0 / latest.earnings_per_share)


def test_metrics_are_point_in_time():
    # Before the FY2026 10-K was filed (2026-11-03), the newest visible
    # TTM row is the June quarter filed 2026-07-31 — no future leakage.
    rows = _build_rows("AAPL", _payload("aapl"), date(2026, 10, 1), 20, None)
    assert rows[0].report_period == "2026-06-27"
    assert rows[0].filing_date == "2026-07-31"
    assert all(r.filing_date <= "2026-10-01" for r in rows)


def test_restatement_counts_only_from_its_filing_date():
    payload = {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [
            {"start": "2024-01-01", "end": "2024-03-31", "val": 100, "form": "10-Q", "filed": "2024-05-01"},
            {"start": "2024-04-01", "end": "2024-06-30", "val": 100, "form": "10-Q", "filed": "2024-08-01"},
            {"start": "2024-07-01", "end": "2024-09-30", "val": 100, "form": "10-Q", "filed": "2024-11-01"},
            {"start": "2024-10-01", "end": "2024-12-31", "val": 100, "form": "10-K", "filed": "2025-02-01"},
            # Restated Q1, filed much later: invisible before 2025-06-01.
            {"start": "2024-01-01", "end": "2024-03-31", "val": 200, "form": "10-Q/A", "filed": "2025-06-01"},
        ]}},
        "NetIncomeLoss": {"units": {"USD": [
            {"start": s, "end": e, "val": 10, "form": "10-Q", "filed": f}
            for s, e, f in [
                ("2024-01-01", "2024-03-31", "2024-05-01"),
                ("2024-04-01", "2024-06-30", "2024-08-01"),
                ("2024-07-01", "2024-09-30", "2024-11-01"),
                ("2024-10-01", "2024-12-31", "2025-02-01"),
            ]
        ]}},
    }}}
    before = _build_rows("TEST", payload, date(2025, 3, 1), 20, None)
    after = _build_rows("TEST", payload, date(2025, 7, 1), 20, None)
    assert before[0].net_margin == pytest.approx(40 / 400)
    assert after[0].net_margin == pytest.approx(40 / 500)


def test_ytd_cash_flow_differencing_recovers_quarters():
    rows = [
        {"start": "2024-01-01", "end": "2024-03-31", "val": 10, "form": "10-Q", "filed": "2024-05-01"},
        {"start": "2024-01-01", "end": "2024-06-30", "val": 25, "form": "10-Q", "filed": "2024-08-01"},
        {"start": "2024-01-01", "end": "2024-09-30", "val": 45, "form": "10-Q", "filed": "2024-11-01"},
        {"start": "2024-01-01", "end": "2024-12-31", "val": 70, "form": "10-K", "filed": "2025-02-01"},
    ]
    quarters = _quarterly_series(rows)
    assert [quarters[e][0] for e in sorted(quarters)] == [10, 15, 20, 25]


def test_bank_missing_fields_stay_none_not_error():
    rows = _build_rows("JPM", _payload("jpm"), date(2026, 12, 17), 20, None)
    assert len(rows) == 20
    latest = rows[0]
    assert latest.gross_margin is None
    assert latest.current_ratio is None
    assert latest.net_margin == pytest.approx(0.3248, abs=0.001)
    assert latest.return_on_equity == pytest.approx(0.1801, abs=0.001)


def test_edgar_http_failure_raises_not_empty(tmp_path):
    class FakeSession:
        def get(self, url, headers=None, timeout=None):
            raise requests.ConnectionError("boom")

    client = EdgarClient(session=FakeSession(), user_agent="Test test@example.com", tickers_cache=tmp_path / "tickers.json")
    with pytest.raises(EdgarError):
        client.cik_for("AAPL")


# ---------------------------------------------------------------------------
# Yahoo / Nasdaq parsers
# ---------------------------------------------------------------------------

def test_chart_payload_adjusts_ohlc_by_adjclose_factor():
    payload = {"chart": {"result": [{
        "timestamp": [1735828200],  # 2025-01-02 09:30 in New York
        "indicators": {
            "quote": [{"open": [200.0], "high": [210.0], "low": [190.0], "close": [200.0], "volume": [1000]}],
            "adjclose": [{"adjclose": [100.0]}],
        },
    }], "error": None}}
    bars = parse_chart_payload(payload)
    assert len(bars) == 1
    assert bars[0].time == "2025-01-02"
    assert bars[0].close == 100.0
    assert bars[0].open == 100.0
    assert bars[0].volume == 1000


def test_chart_unknown_symbol_is_empty_not_error():
    payload = {"chart": {"result": None, "error": {"code": "Not Found"}}}
    assert parse_chart_payload(payload) == []


def test_nasdaq_earnings_mapping_and_pead_accepts_source():
    payload = {"data": {"earningsSurpriseTable": {"rows": [
        {"fiscalQtrEnd": "Sep 2026", "dateReported": "11/2/2026", "eps": 2.05,
         "consensusForecast": "1.98", "percentageSurprise": "3.54"},
        {"fiscalQtrEnd": "Jun 2026", "dateReported": "7/30/2026", "eps": 1.50,
         "consensusForecast": "1.88", "percentageSurprise": "-20.2"},
        {"fiscalQtrEnd": "Mar 2026", "dateReported": "4/30/2026", "eps": 1.92,
         "consensusForecast": "1.92", "percentageSurprise": "0"},
    ]}}}
    records = parse_nasdaq_earnings("AAPL", payload)
    assert [r.quarterly.eps_surprise for r in records] == ["BEAT", "MISS"]  # meet dropped
    assert records[0].source_type == "NASDAQ"
    assert records[0].filing_date == "2026-11-02"

    class StubClient:
        def get_earnings_history(self, ticker, limit=12):
            return records

    signal = PEADModel().predict("AAPL", "2026-11-04", StubClient())
    assert signal.value == 1.0
    assert signal.metadata["source_type"] == "NASDAQ"


def test_yahoo_http_failure_raises_not_empty(monkeypatch):
    class FakeSession:
        def get(self, url, params=None, headers=None, timeout=None):
            raise requests.ConnectionError("boom")

    client = YahooClient(session=FakeSession())
    monkeypatch.setattr(
        YahooClient, "_yfinance_prices",
        lambda self, t, s, e: (_ for _ in ()).throw(YahooError("yfinance down")),
    )
    with pytest.raises(YahooError):
        client.prices("AAPL", "2026-01-01", "2026-02-01")


# ---------------------------------------------------------------------------
# FreeDataClient + factory
# ---------------------------------------------------------------------------

def test_unsupported_methods_raise_not_implemented():
    client = FreeDataClient()
    with pytest.raises(NotImplementedError):
        client.get_snapshot("AAPL")
    with pytest.raises(NotImplementedError):
        client.get_prices("AAPL", "2026-01-01", "2026-01-02", interval="minute")
    with pytest.raises(NotImplementedError):
        client.get_financial_metrics("AAPL", "2026-01-01", period="annual")
    with pytest.raises(NotImplementedError):
        client.screen("2026-01-01", [])


def test_factory_defaults_to_paid_and_free_needs_no_credential(monkeypatch):
    monkeypatch.delenv("DATA_PROVIDER", raising=False)
    monkeypatch.delenv("FINANCIAL_DATASETS_API_KEY", raising=False)
    monkeypatch.delenv("X402_WALLET_PRIVATE_KEY", raising=False)
    assert data_provider() == "financialdatasets"
    assert not has_data_access()

    monkeypatch.setenv("DATA_PROVIDER", "free")
    assert data_provider() == "free"
    assert has_data_access()
    assert isinstance(make_data_client(), FreeDataClient)

    monkeypatch.setenv("DATA_PROVIDER", "bogus")
    with pytest.raises(ValueError):
        data_provider()
