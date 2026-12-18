# Scalp360 Crypto Trading Scanner

Delta India perpetual-futures market scanner. Signal levels are simulated; no live orders are placed.

Scanning starts automatically when the page loads. Scores, candidate selection, and ranking refresh every three minutes and stay fixed between reviews. Live quotes continue to be checked every four seconds for freshness, spread, and invalidation. The status shows the next decision review and when updates pause because the tab is in the background or the device is offline.

## Project layout

```text
app.py                  Flask app factory and HTTP routes
scanner/
  config.py             Shared API and signal guardrail settings
  market_data.py        Delta requests, timestamp/candle normalization, ATR
  signals.py            Scoring, quote validation, readiness, expiry, ranking
  service.py            Three-minute decision cycles and live quote-check workers
  __init__.py           Public reusable-function exports
templates/index.html    Jinja page
static/css/scanner.css  Theme and layout
static/js/scanner.js    Browser polling, cards, and theme controls
tests/test_app.py       Offline API and signal tests
```

## Reusable functions

Import stable helpers directly from `scanner`, for example `from scanner import frames, evaluate, validate`.

- **Market data** (`scanner.market_data`): `num`, `seconds`, `minute`, `tickers`, `normalize`, `frames`, `history_for`, and `atr` validate and prepare raw market data.
- **Signals** (`scanner.signals`): `evaluate` scores a candidate; `validate` checks a live quote; `confirm_ready` gates Ready cards; `hold` and `expire` clear unsafe levels; `choose` ranks candidates.
- **Service** (`scanner.service`): `assess` builds one candidate, `refresh_context` rechecks a frozen plan against fresh candles and quotes, and `Scanner` manages shared background scan state.

These functions are separated from Flask, so data and signal behavior can be imported and tested without making web requests or starting background workers.

## Run and test

Install dependencies with `pip install -r requirements.txt`, then run `python app.py`. For production, use `gunicorn app:app`.

Run the offline test suite with `python -m unittest discover -v`.