"""Per-persona data slices: the only place that decides what each persona may see.

A slice is an allowlist of top-level keys of the persona data context, which is built once per
opportunity by ``tasks/analyse_opportunity._restructure_for_partitioner``. Its keys are:

- ``fundamentals``: one row of pe_ratio, revenue, net_income, eps, debt_to_equity, free_cash_flow,
  market_cap (fundamentals, valuation, and the one balance-sheet ratio we store).
- ``price_action``: up to 20 daily OHLCV rows from the last 30 days, mixed with the price-type
  signals that fired (volume_spike, price_breakout, sector_momentum, and any unknown type).
- ``news``: up to 10 company headlines and summaries from the last 7 days, plus news_catalyst
  signals. Untrusted text.
- ``insider_trades``: up to 20 insider trades from the last 90 days, plus insider_cluster signals.
- ``macro_indicators``: VIX, yields, yield curve, S&P 500 change, DXY, crude oil, and the
  sector_momentum signals.
- ``ticker`` and ``detected_at``: identity, given to every persona (``IDENTITY_KEYS``).
- ``composite_score``: computed from every signal, so it would leak restricted data. In no slice.

``persona_input`` keeps only the keys in the persona's slice. Any other key, including one added
to the data context later, reaches no persona. ``PersonaLoader.render_persona`` calls it, so a
persona prompt cannot be built from unfiltered data.

Slices asked for that have no matching data today (nothing is invented for them):
- Buffett, long-term price history: price_action holds 30 days at most and mixes in signals.
- Soros, market-level news: ``news`` is company news for the ticker only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

FUNDAMENTALS = "fundamentals"
PRICE_ACTION = "price_action"
NEWS = "news"
INSIDER_TRADES = "insider_trades"
MACRO_INDICATORS = "macro_indicators"

# Identity of the opportunity: every persona needs to know which company and when.
IDENTITY_KEYS: frozenset[str] = frozenset({"ticker", "detected_at"})

PERSONA_SLICES: dict[str, frozenset[str]] = {
    # Fundamentals, valuation, balance sheet. No news, no price data, no signals.
    "buffett": IDENTITY_KEYS | {FUNDAMENTALS},
    # Recent price and volume with the detected signals, news catalysts, insider trades.
    # No fundamentals.
    "cohen": IDENTITY_KEYS | {PRICE_ACTION, NEWS, INSIDER_TRADES},
    # Macro data and sector momentum, price trend. No fundamentals; no market-level news exists.
    "soros": IDENTITY_KEYS | {MACRO_INDICATORS, PRICE_ACTION},
    # Fundamentals and valuation, news catalysts, insider trades.
    "ackman": IDENTITY_KEYS | {FUNDAMENTALS, NEWS, INSIDER_TRADES},
    # TODO 4.3: temporary slices for the three personas being removed (their pre-4.2 access).
    "munger": IDENTITY_KEYS | {FUNDAMENTALS, NEWS},
    "dalio": IDENTITY_KEYS | {PRICE_ACTION, NEWS},
    "druckenmiller": IDENTITY_KEYS | {NEWS, PRICE_ACTION, MACRO_INDICATORS, INSIDER_TRADES},
}


def slice_for(persona: str) -> frozenset[str]:
    """The keys this persona may see. Raises ValueError for an unknown persona."""
    try:
        return PERSONA_SLICES[persona]
    except KeyError:
        raise ValueError(f"Unknown persona '{persona}'. Valid options: {sorted(PERSONA_SLICES)}") from None


def persona_input(persona: str, data_context: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of data_context with only the keys in the persona's slice."""
    allowed = slice_for(persona)
    return {key: value for key, value in data_context.items() if key in allowed}
