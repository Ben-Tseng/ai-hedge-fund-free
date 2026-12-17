"""FreeDataClient — the DataClient protocol on free sources.

EDGAR computes fundamentals, Yahoo/Nasdaq supply prices and earnings
surprises. Daily/weekly/monthly funds run in full; minute funds do not
(no reliable free real-time quote or news), and the unused protocol
methods (insider trades, screener, ...) raise NotImplementedError rather
than pretending to have data.

Personal research use only: Yahoo/Nasdaq data is unofficial and their
terms do not license redistribution or commercial products.
"""

from __future__ import annotations

import bisect
import logging
from datetime import date, timedelta

from hedge_fund.data.edgar import EdgarClient
from hedge_fund.data.models import (
    CompanyFacts,
    CompanyNews,
    Earnings,
    EarningsRecord,
    FinancialMetrics,
    InsiderTrade,
    Price,
    PriceSnapshot,
)
from hedge_fund.data.screener import OrderBy, SCREEN_LIMIT, ScreenerFields, ScreenFilter, ScreenRow
from hedge_fund.data.yahoo import YahooClient, YahooError

logger = logging.getLogger(__name__)

_UNSUPPORTED = (
    "the free data provider does not support {method} "
    "(daily/weekly/monthly funds only; set DATA_PROVIDER=financialdatasets for the paid source)"
)


class FreeDataClient:
    """Drop-in DataClient backed by SEC EDGAR + Yahoo/Nasdaq."""

    provider_name = "free"

    def __init__(
        self,
        edgar: EdgarClient | None = None,
        yahoo: YahooClient | None = None,
    ) -> None:
        self._edgar = edgar or EdgarClient()
        self._yahoo = yahoo or YahooClient()
        # ticker -> (sorted bar dates, closes) for filing-date price lookup
        self._price_history: dict[str, tuple[list[str], list[float]]] = {}

    def __enter__(self) -> FreeDataClient:
        return self

    def __exit__(self, *args) -> None:
        self.close()

    def close(self) -> None:
        pass  # sessions are per-client requests objects; nothing to release

    # ------------------------------------------------------------------
    # Implemented protocol methods
    # ------------------------------------------------------------------

    def get_prices(
        self,
        ticker: str,
        start_date: str,
        end_date: str,
        interval: str = "day",
        interval_multiplier: int = 1,
    ) -> list[Price]:
        if interval != "day" or interval_multiplier != 1:
            raise NotImplementedError(_UNSUPPORTED.format(method="intraday prices"))
        return self._yahoo.prices(ticker, start_date, end_date)

    def get_financial_metrics(
        self,
        ticker: str,
        end_date: str,
        period: str = "ttm",
        limit: int = 10,
    ) -> list[FinancialMetrics]:
        if period != "ttm":
            raise NotImplementedError(_UNSUPPORTED.format(method=f"{period} financial metrics"))
        return self._edgar.financial_metrics(
            ticker,
            end_date,
            limit=limit,
            price_lookup=lambda filing_date: self._close_on_or_before(ticker, filing_date),
        )

    def get_company_facts(self, ticker: str) -> CompanyFacts | None:
        return self._edgar.company_facts(ticker)

    def get_earnings_history(self, ticker: str, limit: int = 12) -> list[EarningsRecord]:
        return self._yahoo.earnings_history(ticker, limit=limit)

    # ------------------------------------------------------------------
    # Unsupported protocol methods (fail loud, never fake empty)
    # ------------------------------------------------------------------

    def get_snapshot(self, ticker: str) -> PriceSnapshot | None:
        raise NotImplementedError(_UNSUPPORTED.format(method="real-time snapshots"))

    def get_news(
        self, ticker: str, end_date: str, start_date: str | None = None, limit: int = 1000
    ) -> list[CompanyNews]:
        raise NotImplementedError(_UNSUPPORTED.format(method="news"))

    def get_insider_trades(
        self, ticker: str, end_date: str, start_date: str | None = None, limit: int = 1000
    ) -> list[InsiderTrade]:
        raise NotImplementedError(_UNSUPPORTED.format(method="insider trades"))

    def get_earnings(self, ticker: str) -> Earnings | None:
        raise NotImplementedError(_UNSUPPORTED.format(method="latest earnings detail"))

    def get_market_cap(self, ticker: str, end_date: str) -> float | None:
        raise NotImplementedError(_UNSUPPORTED.format(method="market cap lookup"))

    def screen(
        self,
        as_of: str,
        filters: list[ScreenFilter],
        *,
        order_by: OrderBy | None = None,
        limit: int = SCREEN_LIMIT,
    ) -> list[ScreenRow]:
        raise NotImplementedError(_UNSUPPORTED.format(method="the screener"))

    def screener_fields(self) -> ScreenerFields:
        raise NotImplementedError(_UNSUPPORTED.format(method="the screener"))

    # ------------------------------------------------------------------
    # Filing-date price lookup for market cap / P/E
    # ------------------------------------------------------------------

    def _close_on_or_before(self, ticker: str, day: str) -> float | None:
        """Close on/before *day* from one memoized history fetch.

        Market cap and P/E are enrichments on the metrics row; if Yahoo
        refuses, the row still ships with those fields empty rather than
        failing the whole snapshot. The refusal is logged, not hidden.
        """
        key = ticker.upper()
        if key not in self._price_history:
            end = date.today().isoformat()
            start = (date.today() - timedelta(days=365 * 8)).isoformat()
            try:
                bars = self._yahoo.prices(ticker, start, end)
            except YahooError as exc:
                logger.warning("%s price lookup unavailable (%s); market cap/P/E left empty", ticker, exc)
                bars = []
            self._price_history[key] = ([b.time[:10] for b in bars], [b.close for b in bars])
        dates, closes = self._price_history[key]
        idx = bisect.bisect_right(dates, day) - 1
        return closes[idx] if idx >= 0 else None
