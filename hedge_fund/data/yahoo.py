"""Yahoo/Nasdaq market data — daily prices and earnings surprises, free.

Prices come from Yahoo's chart endpoint (the same data yfinance wraps):
one request returns OHLCV plus the adjusted close, and scaling OHLC by
adjclose/close puts the whole bar on a split-and-dividend-adjusted basis,
which is the total-return basis a backtest NAV wants. yfinance itself is the
fallback when the chart endpoint refuses; in some networks yfinance's
cookie/crumb host is unreachable while the chart host answers, which is
why the direct endpoint goes first.

Earnings surprises come from Nasdaq's public earnings-surprise table
(last four reported quarters, Zacks consensus) with yfinance's deeper
earnings_dates history merged in when it answers. Records keep their true
source_type ("NASDAQ"/"YAHOO") — PEAD accepts both as announcement-time
sources, and the ledger shows where a signal came from.

All of this is unofficial, personal-use data: no SLA, rate limits are
undocumented, and a 429/timeout raises instead of returning empty, per
the DataClient contract.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from hedge_fund.data.edgar import quarter_end_before
from hedge_fund.data.models import EarningsData, EarningsRecord, Price

logger = logging.getLogger(__name__)

_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
_NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/company/{ticker}/earnings-surprise"
_NEW_YORK = ZoneInfo("America/New_York")
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


class YahooError(Exception):
    """Yahoo/Nasdaq request failed for infrastructure reasons. Distinct
    from "no data exists" — that returns empty. Fail loud, per contract."""


class YahooClient:
    provider_name = "free"

    def __init__(self, session: requests.Session | None = None, timeout: float = 20.0) -> None:
        self._session = session or requests.Session()
        self._timeout = timeout

    # ------------------------------------------------------------------
    # Prices
    # ------------------------------------------------------------------

    def prices(self, ticker: str, start_date: str, end_date: str) -> list[Price]:
        """Daily adjusted OHLCV bars in [start_date, end_date], oldest first."""
        try:
            bars = self._chart_prices(ticker, start_date, end_date)
        except YahooError as chart_error:
            logger.warning("%s chart endpoint failed (%s); trying yfinance", ticker, chart_error)
            bars = self._yfinance_prices(ticker, start_date, end_date)
        return [b for b in bars if start_date <= b.time[:10] <= end_date]

    def _chart_prices(self, ticker: str, start_date: str, end_date: str) -> list[Price]:
        start = datetime.fromisoformat(start_date).replace(tzinfo=timezone.utc)
        # period2 is exclusive; pad a day so the end date's bar is included.
        end = datetime.fromisoformat(end_date).replace(tzinfo=timezone.utc) + timedelta(days=2)
        try:
            resp = self._session.get(
                _CHART_URL.format(ticker=ticker.upper()),
                params={
                    "period1": int(start.timestamp()),
                    "period2": int(end.timestamp()),
                    "interval": "1d",
                    "events": "div,split",
                },
                headers={"User-Agent": _BROWSER_UA},
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise YahooError(f"Yahoo chart request failed for {ticker}: {exc}") from exc
        if resp.status_code == 404:
            return []  # unknown ticker: data genuinely does not exist
        if not resp.ok:
            raise YahooError(f"Yahoo chart HTTP {resp.status_code} for {ticker}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise YahooError(f"Yahoo chart returned non-JSON for {ticker}") from exc
        return parse_chart_payload(payload)

    def _yfinance_prices(self, ticker: str, start_date: str, end_date: str) -> list[Price]:
        try:
            import yfinance as yf
        except ImportError as exc:
            raise YahooError("yfinance is not installed and the chart endpoint failed") from exc
        end_exclusive = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
        try:
            frame = yf.Ticker(ticker.upper()).history(
                start=start_date, end=end_exclusive, auto_adjust=True
            )
        except Exception as exc:  # yfinance raises many shapes; all are infra
            raise YahooError(f"yfinance history failed for {ticker}: {exc}") from exc
        bars: list[Price] = []
        for stamp, row in frame.iterrows():
            bars.append(
                Price(
                    open=float(row["Open"]),
                    high=float(row["High"]),
                    low=float(row["Low"]),
                    close=float(row["Close"]),
                    volume=int(row["Volume"]),
                    time=stamp.date().isoformat(),
                )
            )
        return bars

    # ------------------------------------------------------------------
    # Earnings surprises
    # ------------------------------------------------------------------

    def earnings_history(self, ticker: str, limit: int = 12) -> list[EarningsRecord]:
        """BEAT/MISS records, newest first, merged across sources.

        Nasdaq answers fast but only carries four quarters; yfinance goes
        deeper but is flakier. Either alone is usable; both failing raises.
        """
        records: dict[str, EarningsRecord] = {}
        errors: list[str] = []
        # Nasdaq's four quarters are enough for PEAD to fire on recent
        # prints. yfinance goes deeper but can hang for a minute when its
        # cookie host is unreachable, so it only runs when Nasdaq came up
        # empty or the user explicitly asks for deep history.
        deep = os.environ.get("FREE_DATA_EARNINGS_DEEP") == "1"
        for fetch in (self._nasdaq_earnings, self._yfinance_earnings):
            try:
                for record in fetch(ticker, limit):
                    records.setdefault(record.report_period, record)
            except YahooError as exc:
                errors.append(str(exc))
            if records and not deep:
                break
            if len(records) >= limit:
                break
        if not records and errors:
            raise YahooError("; ".join(errors))
        ordered = sorted(records.values(), key=lambda r: r.filing_date or "", reverse=True)
        return ordered[:limit]

    def _nasdaq_earnings(self, ticker: str, limit: int) -> list[EarningsRecord]:
        try:
            resp = self._session.get(
                _NASDAQ_EARNINGS_URL.format(ticker=ticker.upper()),
                headers={"User-Agent": _BROWSER_UA, "Accept": "application/json"},
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise YahooError(f"Nasdaq earnings request failed for {ticker}: {exc}") from exc
        if resp.status_code == 404:
            return []
        if not resp.ok:
            raise YahooError(f"Nasdaq earnings HTTP {resp.status_code} for {ticker}")
        try:
            payload = resp.json()
        except ValueError as exc:
            raise YahooError(f"Nasdaq earnings returned non-JSON for {ticker}") from exc
        return parse_nasdaq_earnings(ticker.upper(), payload)[:limit]

    def _yfinance_earnings(self, ticker: str, limit: int) -> list[EarningsRecord]:
        try:
            import yfinance as yf
        except ImportError as exc:
            raise YahooError("yfinance is not installed") from exc
        try:
            frame = yf.Ticker(ticker.upper()).get_earnings_dates(limit=max(limit, 12))
        except Exception as exc:
            raise YahooError(f"yfinance earnings_dates failed for {ticker}: {exc}") from exc
        if frame is None or len(frame) == 0:
            return []
        records: list[EarningsRecord] = []
        for stamp, row in frame.iterrows():
            surprise_pct = _as_float(row.get("Surprise(%)"))
            actual = _as_float(row.get("Reported EPS"))
            if surprise_pct is None or actual is None or surprise_pct == 0:
                continue  # future/unreported rows and exact meets carry no signal
            announced = stamp.date()
            records.append(
                EarningsRecord(
                    ticker=ticker.upper(),
                    # Yahoo gives the announcement, not the fiscal period
                    # end; the prior calendar quarter end is the honest
                    # approximation PEAD's dedupe/freshness checks need.
                    report_period=quarter_end_before(announced),
                    source_type="YAHOO",
                    filing_date=announced.isoformat(),
                    quarterly=EarningsData(
                        earnings_per_share=actual,
                        estimated_earnings_per_share=_as_float(row.get("EPS Estimate")),
                        eps_surprise="BEAT" if surprise_pct > 0 else "MISS",
                    ),
                )
            )
        records.sort(key=lambda r: r.filing_date or "", reverse=True)
        return records[:limit]


# ---------------------------------------------------------------------------
# Pure parsers (unit-tested offline)
# ---------------------------------------------------------------------------

def parse_chart_payload(payload: dict) -> list[Price]:
    chart = payload.get("chart") or {}
    if chart.get("error"):
        # e.g. unknown symbol: Yahoo says so explicitly; that is no-data.
        return []
    results = chart.get("result") or []
    if not results:
        return []
    result = results[0]
    stamps = result.get("timestamp") or []
    indicators = result.get("indicators") or {}
    quote = (indicators.get("quote") or [{}])[0]
    adjclose = ((indicators.get("adjclose") or [{}])[0]).get("adjclose") or []
    bars: list[Price] = []
    for i, stamp in enumerate(stamps):
        close = _at(quote.get("close"), i)
        if close is None:
            continue  # halted/missing bar
        adj = _at(adjclose, i)
        factor = adj / close if adj and close else 1.0
        day = datetime.fromtimestamp(stamp, tz=_NEW_YORK).date().isoformat()
        bars.append(
            Price(
                open=(_at(quote.get("open"), i) or close) * factor,
                high=(_at(quote.get("high"), i) or close) * factor,
                low=(_at(quote.get("low"), i) or close) * factor,
                close=close * factor,
                volume=int(_at(quote.get("volume"), i) or 0),
                time=day,
            )
        )
    return bars


def parse_nasdaq_earnings(ticker: str, payload: dict) -> list[EarningsRecord]:
    rows = (((payload.get("data") or {}).get("earningsSurpriseTable") or {}).get("rows")) or []
    records: list[EarningsRecord] = []
    for row in rows:
        surprise_pct = _as_float(row.get("percentageSurprise"))
        if surprise_pct is None or surprise_pct == 0:
            continue
        reported = _parse_us_date(row.get("dateReported"))
        if reported is None:
            continue
        records.append(
            EarningsRecord(
                ticker=ticker,
                report_period=_parse_fiscal_qtr_end(row.get("fiscalQtrEnd")) or quarter_end_before(reported),
                source_type="NASDAQ",
                filing_date=reported.isoformat(),
                quarterly=EarningsData(
                    earnings_per_share=_as_float(row.get("eps")),
                    estimated_earnings_per_share=_as_float(row.get("consensusForecast")),
                    eps_surprise="BEAT" if surprise_pct > 0 else "MISS",
                ),
            )
        )
    records.sort(key=lambda r: r.filing_date or "", reverse=True)
    return records


def _at(values, i: int):
    if not values or i >= len(values):
        return None
    return values[i]


def _as_float(value) -> float | None:
    try:
        if value is None:
            return None
        result = float(str(value).replace(",", "").replace("%", ""))
    except (TypeError, ValueError):
        return None
    return result if result == result else None  # NaN guard


def _parse_us_date(value) -> date | None:
    try:
        return datetime.strptime(str(value), "%m/%d/%Y").date()
    except (TypeError, ValueError):
        return None


def _parse_fiscal_qtr_end(value) -> str | None:
    """'Sep 2026' -> the calendar quarter end of that month, approximated
    to month end. PEAD only needs a stable dedupe key within its 45-day
    freshness window, and the announcement date is the precise field."""
    try:
        parsed = datetime.strptime(str(value), "%b %Y")
    except (TypeError, ValueError):
        return None
    month_end = {3: 31, 6: 30, 9: 30, 12: 31}.get(parsed.month)
    if month_end is None:
        # Non-calendar fiscal quarters (e.g. AAPL Sep): month end is close
        # enough for dedupe; freshness uses filing_date, not this.
        import calendar

        month_end = calendar.monthrange(parsed.year, parsed.month)[1]
    return date(parsed.year, parsed.month, month_end).isoformat()
