"""Synthetic fixtures: one clean signal, two planted-lookahead signals.

These exist to prove the detector works and to serve as templates.
They use only synthetic bars generated from a fixed seed -- never real
market data, and no return conclusion may be drawn from them.
"""

from __future__ import annotations

import random

__all__ = [
    "centered_moving_average",
    "negative_shift",
    "synthetic_bars",
    "trailing_moving_average",
]


def synthetic_bars(n_rows: int, *, seed: int = 0) -> list:
    """Deterministic synthetic 1m-like bars (random walk close)."""
    rng = random.Random(seed)
    bars = []
    close = 100.0
    for i in range(n_rows):
        close *= 1.0 + rng.gauss(0.0, 0.001)
        bars.append({"ts": i, "close": close, "volume": 1.0 + rng.random()})
    return bars


def trailing_moving_average(rows, window: int = 20) -> list:
    """Clean historical signal: mean of close[i-window+1 .. i]."""
    out = [None] * len(rows)
    prefix = 0.0
    closes = [float(row["close"]) for row in rows]
    prefix_sums = [0.0]
    for value in closes:
        prefix += value
        prefix_sums.append(prefix)
    for i in range(len(rows)):
        if i + 1 >= window:
            out[i] = (prefix_sums[i + 1] - prefix_sums[i + 1 - window]) / window
    return out


def centered_moving_average(rows, window: int = 5) -> list:
    """Planted lookahead: centred window reads future bars."""
    half = window // 2
    closes = [float(row["close"]) for row in rows]
    out = []
    for i in range(len(rows)):
        lo = max(0, i - half)
        hi = min(len(rows), i + half + 1)
        out.append(sum(closes[lo:hi]) / (hi - lo))
    return out


def negative_shift(rows) -> list:
    """Planted lookahead: signal[i] = close[i+1] (next bar)."""
    closes = [float(row["close"]) for row in rows]
    return [closes[i + 1] if i + 1 < len(closes) else None for i in range(len(rows))]
