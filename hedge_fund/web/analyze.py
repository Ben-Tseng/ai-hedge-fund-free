"""Single-ticker analysis for the local viewer (`aihf web`).

Type a ticker, get: current data, each master's verdict, a composite
conclusion, and valuation zones. The masters only judge; every price
number comes from a deterministic formula named on the page (Graham
number, historical P/E band, simple FCF DCF, 52-week range). No expected
return or probability is shown: LLM confidence is uncalibrated, and
inventing a probability from it would be false precision.
"""

from __future__ import annotations

import math
import os
import re
import statistics
from datetime import date, timedelta

TICKER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9.\-]{0,9}$")

MASTERS = [
    ("buffett", "Warren Buffett 巴菲特", "好公司 + 合理价格"),
    ("munger", "Charlie Munger 芒格", "避开蠢事，质量优先"),
    ("graham", "Benjamin Graham 格雷厄姆", "只买便宜货，安全边际"),
    ("lynch", "Peter Lynch 林奇", "成长便宜才买"),
    ("druckenmiller", "Stanley Druckenmiller 德鲁肯米勒", "趋势与宏观，可做空"),
    ("pead", "PEAD 财报漂移（量化）", "财报超预期后跟随"),
]


def _clean(obj):
    """NaN/Inf -> None recursively: Python json emits bare NaN, which
    browsers reject as invalid JSON."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return obj


def _pct_rank(values: list[float], x: float) -> float | None:
    if not values:
        return None
    return sum(1 for v in values if v < x) / len(values) * 100


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    i = min(len(s) - 1, max(0, round(q * (len(s) - 1))))
    return s[i]


def valuation_zones(price: float, metrics: list, closes: list[float]) -> dict:
    """Deterministic price anchors; each labelled with its formula."""
    latest = metrics[0] if metrics else None
    eps = getattr(latest, "earnings_per_share", None)
    bvps = getattr(latest, "book_value_per_share", None)
    fcf_ps = getattr(latest, "free_cash_flow_per_share", None)
    anchors: dict[str, float] = {}

    if eps and bvps and eps > 0 and bvps > 0:
        anchors["graham_number"] = math.sqrt(22.5 * eps * bvps)

    pe_hist = [m.price_to_earnings_ratio for m in metrics
               if m.price_to_earnings_ratio and 0 < m.price_to_earnings_ratio < 200]
    pe_band = None
    if eps and eps > 0 and len(pe_hist) >= 4:
        pe_band = {q: _percentile(pe_hist, p) * eps
                   for q, p in (("p25", 0.25), ("p50", 0.5), ("p75", 0.75))}
        anchors["pe_median"] = pe_band["p50"]

    dcf = None
    if fcf_ps and fcf_ps > 0:
        def _dcf(growth: float, discount: float = 0.10, terminal: float = 0.025) -> float:
            pv, cf = 0.0, fcf_ps
            for year in range(1, 6):
                cf *= (1 + growth)
                pv += cf / (1 + discount) ** year
            pv += (cf * (1 + terminal) / (discount - terminal)) / (1 + discount) ** 5
            return pv
        dcf = {"bear_g0": _dcf(0.0), "base_g5": _dcf(0.05), "bull_g10": _dcf(0.10)}
        anchors["dcf_base"] = dcf["base_g5"]

    # Fair value: historical P/E band first (the market's own pricing of
    # this earnings stream). Graham/DCF are shown as conservative floors,
    # not averaged in — buyback-heavy balance sheets make Graham absurd
    # for e.g. AAPL, and a 5%-growth DCF is a floor, not a fair price.
    fair = pe_band["p50"] if pe_band else (
        statistics.median(anchors.values()) if anchors else None)
    tech = None
    if len(closes) >= 20:
        year = closes[-252:]
        tech = {
            "low_52w": min(year), "high_52w": max(year),
            "sma50": statistics.mean(closes[-50:]) if len(closes) >= 50 else None,
            "sma200": statistics.mean(closes[-200:]) if len(closes) >= 200 else None,
            "position_52w_pct": _pct_rank(year, price),
        }
    zone = None
    if fair:
        zone = {
            "fair_value": fair,
            "buy_below": pe_band["p25"] if pe_band else fair * 0.85,
            "sell_above": pe_band["p75"] if pe_band else fair * 1.15,
            "vs_fair_pct": (price / fair - 1) * 100,
            "label": ("买入区" if price <= (pe_band["p25"] if pe_band else fair * 0.85)
                      else "卖出区" if price >= (pe_band["p75"] if pe_band else fair * 1.15)
                      else "合理区"),
        }
    return {"anchors": anchors, "pe_band": pe_band, "dcf": dcf,
            "technical": tech, "zone": zone}


def composite_verdict(values: list[float]) -> dict:
    """Transparent rule, shown on the page next to the conclusion."""
    if not values:
        return {"score": None, "verdict": "无法评定", "bullish": 0, "bearish": 0,
                "rule": "没有大师给出有效评价"}
    score = statistics.mean(values)
    bullish = sum(1 for v in values if v > 0.1)
    bearish = sum(1 for v in values if v < -0.1)
    if score > 0.3 and bullish >= 3:
        verdict = "倾向买入"
    elif score < -0.3 and bearish >= 3:
        verdict = "倾向卖出 / 回避"
    elif score > 0.1:
        verdict = "略偏积极，观望为主"
    elif score < -0.1:
        verdict = "略偏谨慎，观望为主"
    else:
        verdict = "观望"
    return {"score": score, "verdict": verdict, "bullish": bullish,
            "bearish": bearish,
            "rule": "综合分=各大师信号均值；>0.3 且≥3 位看多→倾向买入；"
                    "<-0.3 且≥3 位看空→倾向卖出/回避；其余观望"}


def _default_agents():
    from hedge_fund.llm import make_llm
    from hedge_fund.signals import ALPHA_MODEL_REGISTRY

    model = os.environ.get("HEDGE_FUND_LLM_MODEL") or (
        "gpt-4o-mini" if os.environ.get("OPENAI_API_KEY") else None)
    llm = make_llm(model)
    agents = []
    for name, _, _ in MASTERS:
        cls = ALPHA_MODEL_REGISTRY[name]
        agents.append(cls() if name == "pead" else cls(llm=llm))
    return agents


def analyze_ticker(ticker: str, data_client=None, agents=None,
                   today: str | None = None) -> dict:
    ticker = ticker.strip().upper()
    if not TICKER_RE.match(ticker):
        raise ValueError(f"股票代码格式不对: {ticker!r}")
    today = today or date.today().isoformat()
    if data_client is None:
        from hedge_fund.data.cached import CachedDataClient
        from hedge_fund.data.factory import make_data_client
        data_client = CachedDataClient(make_data_client())

    start = (date.fromisoformat(today) - timedelta(days=400)).isoformat()
    prices = data_client.get_prices(ticker, start, today)
    if not prices:
        raise ValueError(f"没有拿到 {ticker} 的价格数据（代码可能不对，或免费源无覆盖）")
    prices = [p for p in prices if isinstance(p.close, (int, float))
              and math.isfinite(p.close)]
    if not prices:
        raise ValueError(f"{ticker} 的价格数据无效")
    closes = [p.close for p in prices]
    price = closes[-1]
    metrics = data_client.get_financial_metrics(ticker, today, period="ttm", limit=20)
    facts = data_client.get_company_facts(ticker)
    latest = metrics[0] if metrics else None

    if agents is None:
        agents = _default_agents()
    cards, values = [], []
    for (name, label, style), agent in zip(MASTERS, agents):
        try:
            sig = agent.predict(ticker, today, data_client)
            abstained = bool(sig.metadata.get("abstained"))
            value = None if abstained else sig.value
            reasoning = sig.reasoning or ""
        except Exception as exc:  # one master failing must not sink the page
            value, reasoning = None, f"评价失败: {exc}"
        if value is not None:
            values.append(value)
        cards.append({"name": name, "label": label, "style": style,
                      "value": value, "reasoning": reasoning})

    def field(obj, name):
        v = getattr(obj, name, None) if obj else None
        return v if isinstance(v, (int, float)) and math.isfinite(v) else None

    return _clean({
        "ticker": ticker,
        "as_of": today,
        "company": getattr(facts, "name", None),
        "sector": getattr(facts, "sector", None) or getattr(facts, "sic_sector", None),
        "price": price,
        "price_date": prices[-1].time[:10],
        "data": {
            "report_period": getattr(latest, "report_period", None),
            "filing_date": getattr(latest, "filing_date", None),
            "market_cap": field(latest, "market_cap"),
            "pe": field(latest, "price_to_earnings_ratio"),
            "gross_margin": field(latest, "gross_margin"),
            "net_margin": field(latest, "net_margin"),
            "roe": field(latest, "return_on_equity"),
            "eps": field(latest, "earnings_per_share"),
            "revenue_growth": field(latest, "revenue_growth"),
            "debt_to_equity": field(latest, "debt_to_equity"),
        },
        "masters": cards,
        "composite": composite_verdict(values),
        "valuation": valuation_zones(price, metrics, closes),
        "disclaimer": "教育/研究用途，非投资建议。价格区间来自确定性公式，"
                      "不是大师的预测；不提供预期收益和概率（信心分未经校准）。",
    })
