# AI Hedge Fund — Free Data Edition

**Run the AI hedge fund on free data: SEC EDGAR fundamentals + Yahoo/Nasdaq prices, $0 in data fees.**

> 基于 [virattt/ai-hedge-fund](https://github.com/virattt/ai-hedge-fund)（MIT）的二次开发：给它加了一个免费数据源，学生和研究者不用买数据 API 也能跑通回测与模拟盘。

This is a derivative of [virattt/ai-hedge-fund](https://github.com/virattt/ai-hedge-fund) (MIT, by Virat Singh) — an AI-powered hedge fund proof of concept with LLM investor agents (Buffett, Munger, Graham, Lynch, Druckenmiller personas), a quant PEAD model, deterministic portfolio construction, hard risk limits, backtesting, and paper trading.

Upstream reads market data from the paid [Financial Datasets](https://financialdatasets.ai) API. **This fork adds a free data provider** so students and researchers can run the full daily/weekly/monthly pipeline with no data subscription:

- **Fundamentals from SEC EDGAR** — TTM ratios (margins, ROE, P/E, EPS, free cash flow per share, …) computed locally from XBRL company facts, point-in-time by filing date: a backtest only ever sees what was public on that date, including the as-filed version before any restatement.
- **Daily prices from Yahoo, earnings surprises from Nasdaq** — adjusted daily bars and BEAT/MISS records for the PEAD model.
- **Same engine, same discipline** — only the data layer changes. `DATA_PROVIDER=free` swaps the source; unset it and you are back on Financial Datasets, which remains the recommended source for professional use (cleaner coverage, real-time data, commercial license).

![Free data mode: real SEC EDGAR + Yahoo data as of 2026-12-16](assets/free-data-demo.svg)

*Real data pulled through the free provider on 2026-12-16 (universe: AAPL, MSFT, NVDA). Left: Yahoo adjusted daily closes. Right: gross margin computed from EDGAR XBRL filings, 20 trailing-twelve-month periods.*

## Quick start (free mode)

```bash
git clone https://github.com/Ben-Tseng/ai-hedge-fund-free.git && cd ai-hedge-fund-free
python3 -m venv .venv && source .venv/bin/activate && pip install -e .
DATA_PROVIDER=free EDGAR_USER_AGENT="Your Name you@example.com" aihf
```

That launches the interactive app (paper trading + backtesting). You still need **one model API key** for the investor agents (Anthropic, OpenAI, DeepSeek, Google, xAI, Kimi, or TypeSafe) — the app asks on first use and saves it to `~/.hedge-fund/.env`. No Financial Datasets key is needed in free mode.

Prefer the command line?

```bash
export DATA_PROVIDER=free
export EDGAR_USER_AGENT="Your Name you@example.com"   # SEC fair-access identity
export OPENAI_API_KEY=your-key-here                   # or another provider's key
aihf --model gpt-4o-mini backtest hedge_fund/fund/example.yaml --universe AAPL,MSFT,NVDA,GOOGL --start 2025-11-03 --end 2025-11-14
```

Start with a short window like the two weeks above (~24 model calls with the example fund). **Data is free; your model provider is not** — a full year at weekly cadence is roughly 430 LLM calls. Re-runs of the same window hit the local prompt cache and do not re-bill.

### Browse results in a local web viewer

```bash
aihf web            # http://127.0.0.1:8765  (--port to change)
```

Reads the result JSON in `~/.hedge-fund/research/` and renders each run as KPI cards, an equity-vs-benchmark curve, and an analyst signal heatmap with click-through reasoning — no more scrolling raw JSON. Localhost only, standard library only, no login: it is a viewer for your own runs, nothing is exposed to the network.

## How it works

```mermaid
flowchart LR
    subgraph Free["Free data provider (this fork)"]
        EDGAR["SEC EDGAR<br/>XBRL company facts"]
        YAHOO["Yahoo / Nasdaq<br/>prices + earnings surprises"]
    end
    subgraph Paid["Paid provider (upstream default)"]
        FD["Financial Datasets API"]
    end
    EDGAR --> ADAPTER["FreeDataClient<br/>TTM ratios, point-in-time<br/>by filing date"]
    YAHOO --> ADAPTER
    ADAPTER --> ENGINE["DataClient protocol"]
    FD --> ENGINE
    ENGINE --> AGENTS["LLM investor agents<br/>+ PEAD quant model"]
    AGENTS --> PORT["Portfolio construction<br/>+ hard risk limits"]
    PORT --> OUT["Backtest / paper trading<br/>decision ledger + scorecard"]
```

The engine talks to a `DataClient` protocol; upstream ships one implementation (Financial Datasets), this fork adds a second (`hedge_fund/data/free_client.py`, with `edgar.py` and `yahoo.py` behind it) plus a factory that picks by environment variable. Agent prompts, signal blending, risk clamps, execution, and the scorecard are untouched.

### Free vs paid data

| | Free mode (this fork) | Financial Datasets (upstream) |
|---|---|---|
| Data cost | $0 | Paid plans / pay-per-call |
| Fundamentals | SEC EDGAR XBRL, TTM ratios computed locally, point-in-time by filing date | Curated metrics, point-in-time |
| Prices | Yahoo adjusted daily bars | Daily + intraday, real-time snapshots |
| Earnings surprises | Nasdaq table, last ~4 quarters | Full history from filings |
| Cadences | Daily / weekly / monthly | Also minute-level funds |
| Screener, insider trades, news | Not supported | Supported |
| License | Personal research only (unofficial Yahoo/Nasdaq sources) | Commercial options |
| Best for | Learning, research, validating strategies | Professional / production use |

## Limitations — read before trusting a backtest

- **Personal research only.** Yahoo/Nasdaq endpoints are unofficial, rate limits are undocumented, and their terms do not cover commercial redistribution.
- **Survivorship bias.** Delisted tickers are poorly covered by free price sources; long backtests over today's survivors flatter results.
- **PEAD history is short** (~4 quarters from Nasdaq), so earnings-drift backtests only have signal for recent announcements. Set `FREE_DATA_EARNINGS_DEEP=1` to try deeper yfinance history.
- **Some filers have gaps.** Banks/insurers have no gross-margin or current-ratio concepts; foreign IFRS filers return no metrics and the agents abstain. Missing fields stay missing — the snapshot never invents numbers.
- **Sector labels are approximate** (SEC SIC divisions, e.g. AAPL shows as Manufacturing).
- **This is not investment advice.** Educational/research software; the system does not place real trades, and backtest results — free or paid data — do not predict future returns.

## Verification

- 831 tests pass, 39 skipped (paid-key cases), including 12 new tests for the free provider: TTM computation, point-in-time filtering, YTD cash-flow differencing, financial-sector gaps, PEAD mapping, and the fail-loud error contract.
- Live smoke (2026-12-17): AAPL/MSFT/NVDA/JPM each returned 20 TTM periods from EDGAR (e.g. AAPL gross margin 48.8%, P/E 27.7; NVDA gross margin 74.9%, revenue growth 93.3%); daily prices and earnings surprises pulled for AAPL/MSFT/NVDA/SPY; a full assessment cycle ran end to end on free data.

## Upstream project

Everything below the data layer is upstream [virattt/ai-hedge-fund](https://github.com/virattt/ai-hedge-fund): the interactive terminal app with paper trading (hash-chained ledger, approval step before any simulated trade, kill switch) and backtesting (equity curve vs benchmark, analyst scorecard with hit rate and IC). Fund mandates are YAML — strategies, analyst weights, risk limits, costs, capital, cadence — and the ticker universe is supplied per run. See `hedge_fund/fund/example.yaml` for a complete example.

### Paid mode (upstream default)

Without `DATA_PROVIDER=free`, the app uses Financial Datasets exactly as upstream: it asks for keys on first use and saves them to `~/.hedge-fund/.env`. It needs a [Financial Datasets](https://financialdatasets.ai) API key (or a Base wallet with USDC for x402 pay-per-call) plus one model API key. Keys exported in your shell always win over the saved file.

### Development

```bash
git clone https://github.com/Ben-Tseng/ai-hedge-fund-free.git
cd ai-hedge-fund-free
poetry install
poetry run aihf
poetry run pytest hedge_fund
```

## Credits and license

- Original project: [virattt/ai-hedge-fund](https://github.com/virattt/ai-hedge-fund) by Virat Singh — the engine, agents, risk system, and TUI are his work.
- This fork's contribution: the free data provider (`hedge_fund/data/edgar.py`, `yahoo.py`, `free_client.py`, `factory.py`), provider wiring, cache namespacing, and tests, by Ben Tseng.
- Data: SEC EDGAR (public filings), Yahoo Finance and Nasdaq (unofficial, personal research use).
- License: MIT — see [LICENSE](LICENSE). The original copyright notice is preserved.
