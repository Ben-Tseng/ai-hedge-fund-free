"""Single-ticker analysis: verdict rule, valuation anchors, error paths."""

from types import SimpleNamespace

import pytest

from hedge_fund.data.models import CompanyFacts, FinancialMetrics, Price
from hedge_fund.models import Signal
from hedge_fund.web.analyze import analyze_ticker, composite_verdict, valuation_zones


def _metrics(n=8):
    return [FinancialMetrics(
        ticker="AAPL", report_period="2025-09-27", period="ttm",
        filing_date="2025-10-31", market_cap=3e12,
        price_to_earnings_ratio=20.0 + i, gross_margin=0.47, net_margin=0.27,
        return_on_equity=1.7, earnings_per_share=10.0,
        book_value_per_share=4.0, free_cash_flow_per_share=7.0,
        revenue_growth=0.06, debt_to_equity=3.9) for i in range(n)]


class FakeClient:
    def get_prices(self, ticker, start, end, **kw):
        return [Price(open=100 + i * 0.1, close=100 + i * 0.1, high=101 + i * 0.1,
                      low=99 + i * 0.1, volume=1000, time=f"2026-01-{(i % 28) + 1:02d}")
                for i in range(260)]

    def get_financial_metrics(self, ticker, end, period="ttm", limit=10):
        return _metrics()

    def get_company_facts(self, ticker):
        return CompanyFacts(ticker=ticker, name="Apple Inc.", sector="Technology")


class FakeAgent:
    def __init__(self, name, value):
        self._name, self._value = name, value

    def predict(self, ticker, date, client):
        return Signal(model_name=self._name, ticker=ticker, date=date,
                      value=self._value, reasoning="because")


def test_verdict_rule():
    assert composite_verdict([0.8, 0.7, 0.6, -0.2, 0.0, 0.0])["verdict"] == "倾向买入"
    assert composite_verdict([-0.8, -0.7, -0.6, 0.2, 0.0, 0.0])["verdict"] == "倾向卖出 / 回避"
    assert composite_verdict([0.05, -0.05])["verdict"] == "观望"
    assert composite_verdict([])["score"] is None


def test_valuation_anchors():
    v = valuation_zones(100.0, _metrics(), [100.0] * 260)
    assert v["anchors"]["graham_number"] == pytest.approx((22.5 * 10 * 4) ** 0.5)
    assert v["pe_band"]["p50"] > 0
    assert v["dcf"]["bull_g10"] > v["dcf"]["base_g5"] > v["dcf"]["bear_g0"]
    z = v["zone"]
    assert z["buy_below"] < z["fair_value"] < z["sell_above"]


def test_analyze_ticker_end_to_end():
    agents = [FakeAgent(n, v) for n, v in
              zip(["buffett", "munger", "graham", "lynch", "druckenmiller", "pead"],
                  [0.8, 0.6, 0.5, 0.4, -0.2, 0.0])]
    out = analyze_ticker("aapl", data_client=FakeClient(), agents=agents,
                         today="2026-12-23")
    assert out["ticker"] == "AAPL"
    assert out["company"] == "Apple Inc."
    assert len(out["masters"]) == 6
    assert out["composite"]["verdict"] == "倾向买入"
    assert out["valuation"]["zone"]["label"] in ("买入区", "合理区", "卖出区")


def test_bad_ticker_and_no_prices():
    with pytest.raises(ValueError):
        analyze_ticker("not a ticker!", data_client=FakeClient(), agents=[])
    empty = SimpleNamespace(get_prices=lambda *a, **k: [])
    with pytest.raises(ValueError):
        analyze_ticker("ZZZZ", data_client=empty, agents=[])


def test_nan_becomes_null_not_invalid_json():
    import json as _json
    from hedge_fund.web.analyze import _clean
    out = _clean({"price": float("nan"), "x": [float("inf"), 1.5]})
    assert out == {"price": None, "x": [None, 1.5]}
    _json.dumps(out, allow_nan=False)  # must not raise
