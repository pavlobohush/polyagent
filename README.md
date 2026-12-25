# polyagent

A Python system that watches the crypto futures market in real time, tests trading strategies on data, and shows the results on a web dashboard. Personal project, started in November 2026.

The point of the project is not a "winning bot". It is a pipeline for finding out whether an idea works: collect the data, simulate the strategy with realistic costs, compare with history, and throw the idea away if the numbers do not hold up. Most ideas did not.

## What it does

- **Collects market data** from Binance and Bybit over REST and WebSocket: prices, volume, open interest, funding rates, order books and trades for 800+ contracts.
- **Finds situations**: price ranges, false breakouts, sudden volume spikes in quiet coins.
- **Simulates strategies live** ("paper books"): each strategy opens and closes simulated positions with fees, slippage and funding payments, and stores a snapshot of the market at entry so the trades can be analysed later.
- **Backtests** the same rules on historical candles.
- **Reads news** from 39 sources, filters out noise with rules, and sends the rest to a language model (Claude) that returns a structured analysis.
- **Shows everything** on a local web dashboard with charts, and can send Telegram alerts.

## How it is built

```mermaid
flowchart LR
    A[Binance / Bybit<br>REST + WebSocket] --> B[Scanner<br>market/scanner.py]
    B --> C[Signals<br>ranges, setups, pumps]
    C --> D[Paper books<br>simulated trades]
    D --> E[(SQLite)]
    B --> E
    N[39 news sources] --> R[Rules] --> L[Language model] --> E
    E --> W[Web dashboard]
    E --> T[Telegram]
```

| Folder | Contents |
|---|---|
| `polyagent/market` | exchange clients, scanner, signals, paper books, order execution, dashboard |
| `polyagent/news` | news sources, rules, language model analysis |
| `polyagent/learn` | data collection for research, features, a simple prediction model |
| `tests` | automated tests, no network needed |

Python 3.13, SQLite, `requests`, `websockets`, `numpy`, `scikit-learn`, `pydantic`. The web server uses only the standard library.

## Example: testing one idea

**Idea.** When a normally quiet coin suddenly rises on about ten times its usual volume, the price often falls back. The strategy sells short after such a jump, with a stop at +25%, a target at −15% and a time limit.

| Stage | Trades | Average result per trade |
|---|---|---|
| Backtest, one year of hourly candles | 834 | +2.2% |
| Live simulation, first two weeks (11–24 Nov 2026) | 39 | +2.5% ± 2.1 |
| Live simulation, next two and a half weeks (24 Nov – 10 Dec 2026) | 57 | −3.3% ± 2.9 |
| **Live simulation, whole period** | **96** | **−1.0% ± 1.9** |

Results are after fees, slippage and funding payments, as a percentage of the position. ± is one standard error, grouped by entry day.

**What this shows**

- A good backtest was not enough. The first two weeks seemed to confirm it, and the next weeks took it back.
- With 96 trades the result cannot be told apart from zero, so there is no evidence of a profit.
- Funding payments cost 1.3% per trade on average, compared with about 0.9% in the backtest.

The code can also place real orders on an exchange. This is off by default, and results of real trading are not published here.

## Run it

No keys are needed for the scanner and the dashboard. By default nothing is sent to an exchange: real orders require API keys, an explicit setting, and a button on the dashboard.

```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python run.py market
```

The dashboard opens at http://127.0.0.1:8096. All settings are described in `.env.example`.

Tests:

```
.venv\Scripts\python -m unittest discover -s tests
```

## Good to know

- **How it was written.** The ideas, strategy rules and requirements are mine. The code was written with Claude Code, an AI coding tool, working from my instructions.
- **Language.** Code comments and the dashboard are in Russian.
- **Not included.** The collected database and the research reports are not in this repository, so some comments refer to files that are missing here.
- **Not financial advice.** This is a learning project.
