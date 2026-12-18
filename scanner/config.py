"""Shared scanner settings and market-safety limits."""

BASE = 'https://api.india.delta.exchange/v2'
MAX_SPREAD = 0.001
FRESH_SECS = 10
REFRESH_SECS = 4
DECISION_SECS = 180
READY_CONFIRMATIONS = 2
ROUND_TRIP_COST = 0.002  # Simulated estimate, not an exchange fee quote.
ACTIVE_SECS = 20
MAX_MARKETS = 100
SHORTLIST = 4
# Simulated-trade guardrails, measured in units of the last completed 1m ATR.
AGAINST, CHASE, PULLBACK = 0.20, 0.35, 0.50
