"""SEC EDGAR fundamentals — TTM financial metrics computed from XBRL facts.

The free replacement for Financial Datasets' /financial-metrics: pull one
company's entire XBRL history from data.sec.gov (free, no key) and compute
the trailing-twelve-month ratios the snapshot consumes.

Point-in-time is the whole point. Every XBRL fact carries the date it was
filed, so a metrics row "as of" a date is built only from facts filed on or
before that date; when a period was later restated, the version visible at
the cutoff wins, not the newest one. That is stricter than most vendors.

Quarterly values are recovered two ways and merged: facts whose duration is
one quarter are taken directly, and cumulative year-to-date facts (the cash
flow statement only ever reports YTD) are differenced within their fiscal
year. The fourth quarter falls out of the same differencing (full year
minus nine months).

Missing concepts stay missing: banks have no gross profit or current
ratio, foreign filers report under ifrs-full, and inventing a number would
be worse than the snapshot rendering a blank the LLM can see.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import requests

from hedge_fund.data.models import CompanyFacts, FinancialMetrics
from hedge_fund.paths import CACHE_DIR

logger = logging.getLogger(__name__)

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
USER_AGENT_ENV = "EDGAR_USER_AGENT"
_DEFAULT_USER_AGENT = "ai-hedge-fund-free research contact@example.com"
_TICKERS_CACHE = CACHE_DIR / "edgar" / "company_tickers.json"
_TICKERS_MAX_AGE_DAYS = 30
# SEC fair access allows 10 requests/second; we need a handful per run, so
# stay an order of magnitude under it even when the TUI fans out threads.
_MIN_REQUEST_GAP = 0.15
_FORMS = {"10-Q", "10-K", "10-Q/A", "10-K/A"}

# Concept -> us-gaap tags in preference order. Companies pick different
# tags for the same line item; the first tag with usable facts wins.
_FLOW_TAGS: dict[str, tuple[str, ...]] = {
    "revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "RevenuesNetOfInterestExpense",  # banks: revenue net of interest
    ),
    "gross_profit": ("GrossProfit",),
    "cost_of_revenue": ("CostOfRevenue", "CostOfGoodsAndServicesSold"),
    "operating_income": ("OperatingIncomeLoss",),
    "net_income": ("NetIncomeLoss", "ProfitLoss"),
    "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities",),
    "capex": (
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
    ),
}
_STOCK_TAGS: dict[str, tuple[str, ...]] = {
    "equity": (
        "StockholdersEquity",
        "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    ),
    "liabilities": ("Liabilities",),
    "current_assets": ("AssetsCurrent",),
    "current_liabilities": ("LiabilitiesCurrent",),
}
_SHARES_TAGS = (
    "WeightedAverageNumberOfDilutedSharesOutstanding",
    "WeightedAverageNumberOfSharesOutstandingBasic",
)

# Coarse SIC division -> sector label, only so the snapshot and the sector
# risk limit have something honest to group by. Industry keeps the SEC's
# own SIC description verbatim.
_SIC_SECTORS = (
    (100, 999, "Agriculture"),
    (1000, 1499, "Energy & Mining"),
    (1500, 1799, "Construction"),
    (2000, 3999, "Manufacturing"),
    (4000, 4999, "Transportation & Utilities"),
    (5000, 5199, "Wholesale Trade"),
    (5200, 5999, "Retail Trade"),
    (6000, 6799, "Finance & Real Estate"),
    (7000, 8999, "Services"),
    (9100, 9729, "Public Administration"),
)


class EdgarError(Exception):
    """EDGAR request failed for infrastructure reasons (network, 403/429,
    malformed payload). Distinct from "no data exists" — that returns
    empty. A backtest must crash on this, not treat it as no-data."""


class EdgarClient:
    """XBRL facts in, FinancialMetrics rows out. One HTTP session, paced."""

    provider_name = "free"

    def __init__(
        self,
        session: requests.Session | None = None,
        user_agent: str | None = None,
        tickers_cache: Path | str = _TICKERS_CACHE,
        timeout: float = 30.0,
    ) -> None:
        self._session = session or requests.Session()
        ua = user_agent or os.environ.get(USER_AGENT_ENV) or _DEFAULT_USER_AGENT
        if ua == _DEFAULT_USER_AGENT:
            logger.warning(
                "EDGAR_USER_AGENT is not set; using a placeholder identity. "
                "SEC fair access asks automated clients to declare a name "
                "and contact email — set EDGAR_USER_AGENT='Your Name you@example.com'."
            )
        self._headers = {"User-Agent": ua, "Accept-Encoding": "gzip, deflate"}
        self._tickers_cache = Path(tickers_cache)
        self._timeout = timeout
        self._pace_lock = threading.Lock()
        self._last_request = 0.0
        self._cik_by_ticker: dict[str, int] | None = None
        self._facts_cache: dict[int, dict] = {}

    # ------------------------------------------------------------------
    # Public surface used by FreeDataClient
    # ------------------------------------------------------------------

    def cik_for(self, ticker: str) -> int | None:
        if self._cik_by_ticker is None:
            self._cik_by_ticker = self._load_ticker_map()
        return self._cik_by_ticker.get(ticker.upper().replace(".", "-"))

    def company_facts(self, ticker: str) -> CompanyFacts | None:
        """Sector/industry/name from EDGAR submissions (SIC based)."""
        cik = self.cik_for(ticker)
        if cik is None:
            return None
        data = self._get_json(SUBMISSIONS_URL.format(cik=cik))
        sic = str(data.get("sic") or "")
        sector = None
        if sic.isdigit():
            code = int(sic)
            sector = next((name for lo, hi, name in _SIC_SECTORS if lo <= code <= hi), None)
        exchanges = data.get("exchanges") or []
        return CompanyFacts(
            ticker=ticker.upper(),
            name=data.get("name"),
            cik=f"{cik:010d}",
            sector=sector,
            industry=data.get("sicDescription"),
            exchange=exchanges[0] if exchanges else None,
            sic_code=sic or None,
            sic_industry=data.get("sicDescription"),
            sic_sector=sector,
        )

    def financial_metrics(
        self,
        ticker: str,
        end_date: str,
        limit: int = 20,
        price_lookup: Callable[[str], float | None] | None = None,
    ) -> list[FinancialMetrics]:
        """TTM metrics rows public by *end_date*, newest first.

        *price_lookup* maps a filing date to the close on/before it and is
        only used for market cap and P/E; without it those stay None.
        Returns [] when the ticker has no us-gaap history (ETF, foreign
        filer) — the analyst then abstains, which is the honest outcome.
        """
        cik = self.cik_for(ticker)
        if cik is None:
            logger.info("%s: not in SEC ticker map; no EDGAR metrics", ticker)
            return []
        facts = self._company_facts(cik)
        gaap = (facts.get("facts") or {}).get("us-gaap") or {}
        if not gaap:
            logger.info("%s: no us-gaap facts (foreign filer?); no metrics", ticker)
            return []
        cutoff = _parse(end_date)
        return _build_rows(ticker.upper(), facts, cutoff, limit, price_lookup)

    # ------------------------------------------------------------------
    # HTTP + caches
    # ------------------------------------------------------------------

    def _get_json(self, url: str) -> dict:
        with self._pace_lock:
            wait = self._last_request + _MIN_REQUEST_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
        try:
            resp = self._session.get(url, headers=self._headers, timeout=self._timeout)
        except requests.RequestException as exc:
            raise EdgarError(f"EDGAR request failed for {url}: {exc}") from exc
        if resp.status_code == 404:
            raise EdgarError(f"EDGAR 404 for {url}")
        if not resp.ok:
            raise EdgarError(f"EDGAR HTTP {resp.status_code} for {url}")
        try:
            return resp.json()
        except ValueError as exc:
            raise EdgarError(f"EDGAR returned non-JSON for {url}") from exc

    def _load_ticker_map(self) -> dict[str, int]:
        cached = self._read_tickers_cache()
        if cached is not None:
            return cached
        data = self._get_json(TICKERS_URL)
        mapping = {
            str(row["ticker"]).upper(): int(row["cik_str"])
            for row in data.values()
            if isinstance(row, dict) and row.get("ticker") and row.get("cik_str")
        }
        if not mapping:
            raise EdgarError("SEC company_tickers.json parsed to an empty map")
        try:
            self._tickers_cache.parent.mkdir(parents=True, exist_ok=True)
            self._tickers_cache.write_text(json.dumps(mapping))
        except OSError:
            pass  # cache is an optimization; the map itself is in hand
        return mapping

    def _read_tickers_cache(self) -> dict[str, int] | None:
        try:
            age = time.time() - self._tickers_cache.stat().st_mtime
            if age > _TICKERS_MAX_AGE_DAYS * 86_400:
                return None
            data = json.loads(self._tickers_cache.read_text())
            return {str(k): int(v) for k, v in data.items()} or None
        except (OSError, ValueError, AttributeError):
            return None

    def _company_facts(self, cik: int) -> dict:
        if cik not in self._facts_cache:
            self._facts_cache[cik] = self._get_json(FACTS_URL.format(cik=cik))
        return self._facts_cache[cik]


# ---------------------------------------------------------------------------
# Row construction (pure functions over the companyfacts payload)
# ---------------------------------------------------------------------------

# A dated value plus the filing date it became public.
_Point = tuple[float, str]  # (value, filed)


def _parse(day: str) -> date:
    return date.fromisoformat(day[:10])


def _usable(row: dict, cutoff: date) -> bool:
    filed = row.get("filed")
    return (
        row.get("form") in _FORMS
        and isinstance(row.get("val"), (int, float))
        and bool(filed)
        and _parse(filed) <= cutoff
        and bool(row.get("end"))
    )


def _facts_for(gaap: dict, tags: tuple[str, ...], unit: str, cutoff: date) -> list[dict]:
    """Usable rows merged across fallback tags, PIT-filtered.

    Companies switch tags over time (NVDA moved from
    RevenueFromContractWithCustomerExcludingAssessedTax to Revenues), so
    picking the first tag with any facts would strand the series years in
    the past. Earlier tags win per (start, end) period; later tags fill
    the periods they do not cover.
    """
    merged: dict[tuple[str, str], dict] = {}
    for tag in tags:
        rows = ((gaap.get(tag) or {}).get("units") or {}).get(unit) or []
        for row in rows:
            if not _usable(row, cutoff):
                continue
            key = (row.get("start") or row["end"], row["end"])
            if key not in merged or row["filed"] > merged[key]["filed"]:
                # Within one tag, the latest visible filing is the PIT
                # version; across tags, only fill uncovered periods.
                if key not in merged or merged[key].get("_tag") == tag:
                    merged[key] = {**row, "_tag": tag}
    return list(merged.values())


def _latest_by_period(rows: list[dict]) -> dict[tuple[str, str], dict]:
    """One row per (start, end): the latest filing visible at the cutoff,
    so a restatement counts only from the day it was actually filed."""
    best: dict[tuple[str, str], dict] = {}
    for row in rows:
        key = (row.get("start") or row["end"], row["end"])
        if key not in best or row["filed"] > best[key]["filed"]:
            best[key] = row
    return best


def _quarterly_series(rows: list[dict]) -> dict[str, _Point]:
    """Quarter-end -> (single-quarter value, filed) for a flow concept.

    Direct quarter-duration facts win; cumulative YTD facts are differenced
    within their fiscal-year start to recover quarters (cash flow, Q4).
    """
    periods = _latest_by_period(rows)
    quarters: dict[str, _Point] = {}

    def put(end: str, value: float, filed: str) -> None:
        if end not in quarters or filed > quarters[end][1]:
            quarters[end] = (value, filed)

    for (start, end), row in periods.items():
        days = (_parse(end) - _parse(start)).days
        if 60 <= days <= 120:
            put(end, float(row["val"]), row["filed"])

    by_start: dict[str, list[dict]] = {}
    for (start, _end), row in periods.items():
        by_start.setdefault(start, []).append(row)
    for start, group in by_start.items():
        group.sort(key=lambda r: r["end"])
        prev_end, prev_val = start, 0.0
        for row in group:
            days = (_parse(row["end"]) - _parse(prev_end)).days
            if 60 <= days <= 120 and row["end"] not in quarters:
                put(row["end"], float(row["val"]) - prev_val, row["filed"])
            prev_end, prev_val = row["end"], float(row["val"])
    return quarters


def _stock_series(rows: list[dict]) -> dict[str, _Point]:
    """Period-end -> (balance-sheet value, filed) for an instant concept."""
    best: dict[str, _Point] = {}
    for row in rows:
        end = row["end"]
        if end not in best or row["filed"] > best[end][1]:
            best[end] = (float(row["val"]), row["filed"])
    return best


def _shares_series(gaap: dict, cutoff: date) -> dict[str, _Point]:
    """Quarterly weighted-average diluted shares.

    Quarter facts come direct; Q4 is backed out of the annual weighted
    average (annual ≈ mean of quarters), since no filing states it alone.
    """
    rows = _facts_for(gaap, _SHARES_TAGS, "shares", cutoff)
    quarters = _quarterly_series(rows)
    periods = _latest_by_period(rows)
    for (start, end), row in periods.items():
        days = (_parse(end) - _parse(start)).days
        if 330 <= days <= 400 and end not in quarters:
            inside = sorted(e for e in quarters if start < e < end)
            if len(inside) == 3:
                q4 = 4 * float(row["val"]) - sum(quarters[e][0] for e in inside)
                if q4 > 0:
                    quarters[end] = (q4, row["filed"])
    return quarters


def _ttm(series: dict[str, _Point], ends: list[str], i: int) -> float | None:
    """Sum of the 4 quarters ending at ends[i]; None if any is missing."""
    if i < 3:
        return None
    window = ends[i - 3 : i + 1]
    if any(end not in series for end in window):
        return None
    return sum(series[end][0] for end in window)


def _ratio(num: float | None, den: float | None) -> float | None:
    if num is None or den is None or den == 0:
        return None
    return num / den


def _build_rows(
    ticker: str,
    payload: dict,
    cutoff: date,
    limit: int,
    price_lookup: Callable[[str], float | None] | None,
) -> list[FinancialMetrics]:
    facts = payload.get("facts") or {}
    gaap = facts.get("us-gaap") or {}
    dei = facts.get("dei") or {}

    flows = {
        name: _quarterly_series(_facts_for(gaap, tags, "USD", cutoff))
        for name, tags in _FLOW_TAGS.items()
    }
    stocks = {
        name: _stock_series(_facts_for(gaap, tags, "USD", cutoff))
        for name, tags in _STOCK_TAGS.items()
    }
    shares = _shares_series(gaap, cutoff)
    outstanding = _stock_series(
        _facts_for(dei, ("EntityCommonStockSharesOutstanding",), "shares", cutoff)
    )

    # The quarter grid comes from revenue, falling back to net income for
    # filers (some financials) whose revenue tag we do not recognize.
    grid_source = flows["revenue"] or flows["net_income"]
    ends = sorted(grid_source)
    # Keep only ends that form a quarterly cadence; stray period ends from
    # comparative columns would otherwise break the 4-quarter windows.
    ends = [
        end for i, end in enumerate(ends)
        if i == 0 or 60 <= (_parse(end) - _parse(ends[i - 1])).days <= 120
    ]

    rows: list[FinancialMetrics] = []
    for i in range(len(ends) - 1, -1, -1):
        if len(rows) >= limit:
            break
        end = ends[i]
        revenue = _ttm(flows["revenue"], ends, i)
        net_income = _ttm(flows["net_income"], ends, i)
        if revenue is None and net_income is None:
            continue
        gross = _ttm(flows["gross_profit"], ends, i)
        if gross is None and revenue is not None:
            cost = _ttm(flows["cost_of_revenue"], ends, i)
            gross = revenue - cost if cost is not None else None
        operating = _ttm(flows["operating_income"], ends, i)
        ocf = _ttm(flows["operating_cash_flow"], ends, i)
        capex = _ttm(flows["capex"], ends, i)
        fcf = ocf - capex if ocf is not None and capex is not None else None

        equity = stocks["equity"].get(end, (None, ""))[0]
        equity_year_ago = stocks["equity"].get(ends[i - 4], (None, ""))[0] if i >= 4 else None
        avg_equity = (
            (equity + equity_year_ago) / 2
            if equity is not None and equity_year_ago is not None
            else equity
        )
        liabilities = stocks["liabilities"].get(end, (None, ""))[0]
        current_assets = stocks["current_assets"].get(end, (None, ""))[0]
        current_liabilities = stocks["current_liabilities"].get(end, (None, ""))[0]

        quarter_shares = [shares[e][0] for e in ends[i - 3 : i + 1] if e in shares] if i >= 3 else []
        avg_shares = sum(quarter_shares) / len(quarter_shares) if len(quarter_shares) == 4 else None
        # TTM EPS as net income over average diluted shares: consistent
        # within its era even across splits, unlike summing reported
        # quarterly EPS that predate a split. Labelled approximation.
        eps = _ratio(net_income, avg_shares)
        shares_out = outstanding.get(end, (None, ""))[0] or avg_shares

        prior_revenue = _ttm(flows["revenue"], ends, i - 4) if i >= 7 else None
        revenue_growth = (
            revenue / prior_revenue - 1
            if revenue is not None and prior_revenue not in (None, 0)
            else None
        )

        # The row became public when its latest ingredient was filed.
        filed_candidates = [
            series[end][1]
            for series in (*flows.values(), *stocks.values(), shares)
            if end in series
        ]
        filing_date = max(filed_candidates) if filed_candidates else None
        if filing_date is None or _parse(filing_date) > cutoff:
            continue

        price = price_lookup(filing_date) if price_lookup else None
        market_cap = price * shares_out if price and shares_out else None
        pe = price / eps if price and eps and eps > 0 else None

        rows.append(
            FinancialMetrics(
                ticker=ticker,
                report_period=end,
                period="ttm",
                currency="USD",
                filing_date=filing_date,
                market_cap=market_cap,
                price_to_earnings_ratio=pe,
                gross_margin=_ratio(gross, revenue),
                operating_margin=_ratio(operating, revenue),
                net_margin=_ratio(net_income, revenue),
                return_on_equity=_ratio(net_income, avg_equity),
                current_ratio=_ratio(current_assets, current_liabilities),
                debt_to_equity=_ratio(liabilities, equity),
                revenue_growth=revenue_growth,
                earnings_per_share=eps,
                book_value_per_share=_ratio(equity, shares_out),
                free_cash_flow_per_share=_ratio(fcf, avg_shares),
            )
        )
    return rows


def quarter_end_before(day: date) -> str:
    """Most recent calendar quarter end strictly before *day* (PEAD helper)."""
    for year in (day.year, day.year - 1):
        for month, last in ((12, 31), (9, 30), (6, 30), (3, 31)):
            candidate = date(year, month, last)
            if candidate < day:
                return candidate.isoformat()
    raise AssertionError("unreachable")


# Kept for callers that want a filing-date window without importing dates.
def days_before(day: str, days: int) -> str:
    return (_parse(day) - timedelta(days=days)).isoformat()
