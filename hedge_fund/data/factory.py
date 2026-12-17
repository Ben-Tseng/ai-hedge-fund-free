"""Data provider selection — paid Financial Datasets or the free sources.

DATA_PROVIDER=financialdatasets (the default) keeps every existing
behavior, including x402 pay-per-call. DATA_PROVIDER=free swaps in
FreeDataClient (SEC EDGAR + Yahoo/Nasdaq, personal research use) and
needs no data credential at all. Anything else is a configuration error
and raises immediately rather than silently picking a source.
"""

from __future__ import annotations

import os

from hedge_fund.data.client import CallMeter, FDClient, has_data_credential
from hedge_fund.data.free_client import FreeDataClient
from hedge_fund.data.protocol import DataClient

PROVIDER_ENV = "DATA_PROVIDER"
FREE = "free"
PAID = "financialdatasets"


def data_provider() -> str:
    value = os.environ.get(PROVIDER_ENV, PAID).strip().lower()
    if value in ("", PAID, "fd", "financial-datasets"):
        return PAID
    if value == FREE:
        return FREE
    raise ValueError(
        f"{PROVIDER_ENV}={value!r} is not a data provider; use 'free' or 'financialdatasets'"
    )


def make_data_client(meter: CallMeter | None = None) -> DataClient:
    """The configured raw data client (wrap in CachedDataClient as usual).

    *meter* only counts paid API calls; the free provider ignores it.
    """
    if data_provider() == FREE:
        return FreeDataClient()
    return FDClient(meter=meter)


def has_data_access() -> bool:
    """True when a run can fetch data: free provider, or a paid credential.
    The one gate the TUI should ask, so free mode never prompts for a
    Financial Datasets key it will not use."""
    return data_provider() == FREE or has_data_credential()
