"""Time-series factor report tools (ALETHEIA wave 1, task B).

Design reference: the metric catalogue and tear-sheet layering of
alphalens-reloaded (Apache-2.0) informed the section layout
(summary / returns / information / turnover).  No alphalens code is copied:
its cross-sectional assumptions (per-timestamp Spearman IC across assets,
quantiles across a universe, 1/5/10-day forward returns) do not fit a
two-perpetual universe (cross-section n=2), so every statistic here is a
single-asset time-series adaptation:

* IC is computed inside rolling windows over time, not across assets.
* Quantile buckets use the factor's own expanding history strictly before
  each timestamp, never the full sample (no lookahead in boundaries).
* Forward horizons are counted in bars (default 1/5/15/60 one-minute bars).

All returns are gross unless a fee rate is explicitly supplied to the cost
interface.  P-values are uncorrected unless Holm adjustment is explicitly
requested.  This module is a diagnostic tool only: it must not be used to
draw return conclusions about a real factor without separate validation.
Standard library only; no new dependency is introduced.
"""

from __future__ import annotations

import bisect
import json
import math
from dataclasses import dataclass
from statistics import mean, stdev
from typing import Hashable, Mapping, Optional, Sequence

__all__ = [
    "CleaningThresholdError",
    "CostResult",
    "FactorReportConfig",
    "apply_transaction_costs",
    "assign_quantiles_expanding",
    "build_factor_report",
    "clean_series",
    "compute_ic",
    "holm_adjust",
    "ols_alpha_beta",
    "pearson",
    "render_json",
    "render_markdown",
    "spearman",
    "turnover_stats",
]

GROSS_LABEL = "GROSS_NOT_COST_ADJUSTED"
NET_LABEL = "NET_OF_TRANSACTION_FEES"
UNCORRECTED_LABEL = "P_VALUES_UNCORRECTED_FOR_MULTIPLE_TESTING"
HOLM_LABEL = "P_VALUES_HOLM_ADJUSTED"


class CleaningThresholdError(ValueError):
    """Raised when cleaning drops more than the configured share of rows."""

    def __init__(self, cleaning: dict) -> None:
        self.cleaning = cleaning
        super().__init__(
            "cleaning dropped {dropped}/{total} rows "
            "(ratio {ratio:.4f} > limit {limit:.4f}); reasons={reasons}".format(
                dropped=cleaning["dropped_rows"],
                total=cleaning["input_rows"],
                ratio=cleaning["drop_ratio"],
                limit=cleaning["max_drop_ratio"],
                reasons=cleaning["drop_reasons"],
            )
        )


@dataclass(frozen=True)
class FactorReportConfig:
    """Configuration for :func:`build_factor_report`.

    horizons: forward-return horizons in bars (default 1/5/15/60 bars).
    ic_window: rolling-window length, in valid (factor, forward return)
        pairs, for the IC time series.
    min_ic_pairs: below this many valid pairs IC statistics are reported
        as unavailable instead of being estimated from too little data.
    quantiles: number of time-series quantile buckets (default quintiles).
    min_history: expanding-window cold start; a timestamp is only bucketed
        once at least this many strictly earlier factor values exist.
    primary_horizon: horizon (bars) used for the long/short strategy
        return series behind alpha/beta and the cost interface.
    autocorr_lags: factor autocorrelation lags in bars.
    max_drop_ratio: cleaning fails when dropped/input exceeds this share
        (default 0.35).  Equality passes; only strictly greater fails.
    fee_rate: per-unit-position-change transaction fee.  ``None`` (the
        default) is an explicit gross passthrough, never a net return.
    apply_holm: when False (default) p-values are reported raw and
        labelled uncorrected; when True Holm-adjusted values are added.
    """

    horizons: tuple[int, ...] = (1, 5, 15, 60)
    ic_window: int = 60
    min_ic_pairs: int = 20
    quantiles: int = 5
    min_history: int = 50
    primary_horizon: int = 1
    autocorr_lags: tuple[int, ...] = (1, 5, 15, 60)
    max_drop_ratio: float = 0.35
    fee_rate: Optional[float] = None
    apply_holm: bool = False

    def __post_init__(self) -> None:
        if not self.horizons or any(
            not isinstance(h, int) or isinstance(h, bool) or h <= 0
            for h in self.horizons
        ):
            raise ValueError("horizons must be positive integers (bars)")
        if len(set(self.horizons)) != len(self.horizons):
            raise ValueError("horizons must be unique")
        if self.ic_window < 3:
            raise ValueError("ic_window must be >= 3")
        if self.min_ic_pairs < 3:
            raise ValueError("min_ic_pairs must be >= 3")
        if self.quantiles < 2:
            raise ValueError("quantiles must be >= 2")
        if self.min_history < self.quantiles:
            raise ValueError("min_history must be >= quantiles")
        if self.primary_horizon <= 0:
            raise ValueError("primary_horizon must be positive (bars)")
        if any(lag <= 0 for lag in self.autocorr_lags):
            raise ValueError("autocorr_lags must be positive (bars)")
        if not 0.0 <= self.max_drop_ratio < 1.0:
            raise ValueError("max_drop_ratio must be in [0, 1)")
        if self.fee_rate is not None and self.fee_rate < 0:
            raise ValueError("fee_rate must be >= 0")


# --------------------------------------------------------------------------
# Cleaning
# --------------------------------------------------------------------------

@dataclass
class CleanedSeries:
    timestamps: list
    factor: list[float]
    price: list[float]
    cleaning: dict


def _classify(value, kind: str) -> Optional[str]:
    """Return a drop reason for a factor/price value, or None if usable."""
    if value is None:
        return f"missing_{kind}"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return f"missing_{kind}"
    if math.isnan(number) or math.isinf(number):
        return f"nonfinite_{kind}"
    if kind == "price" and number <= 0:
        return "nonpositive_price"
    return None


def clean_series(
    timestamps: Sequence[Hashable],
    factor: Sequence,
    price: Sequence,
    config: FactorReportConfig = FactorReportConfig(),
) -> CleanedSeries:
    """Sort by timestamp and drop unusable rows with an auditable count.

    Rules (denominator is always the number of input rows):
    * rows are sorted ascending by timestamp (stable sort);
    * duplicate timestamps keep the first input occurrence, later
      duplicates are dropped as ``duplicate_timestamp``;
    * missing/non-finite factor or price and non-positive price are
      dropped with the corresponding reason;
    * no imputation is performed;
    * if dropped/input strictly exceeds ``config.max_drop_ratio`` a
      :class:`CleaningThresholdError` is raised carrying the full
      cleaning summary.  The forward-return tail (last ``horizon`` bars
      have no forward return) is *not* a cleaning drop; it is reported
      per horizon as a smaller pair count.
    """
    if not (len(timestamps) == len(factor) == len(price)):
        raise ValueError("timestamps, factor and price must have equal length")
    total = len(timestamps)
    if total == 0:
        raise ValueError("empty input series")

    order = sorted(range(total), key=lambda i: timestamps[i])
    seen: set = set()
    reasons: dict[str, int] = {}
    kept_ts: list = []
    kept_factor: list[float] = []
    kept_price: list[float] = []

    def drop(reason: str) -> None:
        reasons[reason] = reasons.get(reason, 0) + 1

    for i in order:
        ts = timestamps[i]
        if ts is None:
            drop("missing_timestamp")
            continue
        if ts in seen:
            drop("duplicate_timestamp")
            continue
        reason = _classify(factor[i], "factor") or _classify(price[i], "price")
        if reason is not None:
            drop(reason)
            # A dropped first occurrence still claims the timestamp: a
            # later duplicate must not silently replace rejected data.
            seen.add(ts)
            continue
        seen.add(ts)
        kept_ts.append(ts)
        kept_factor.append(float(factor[i]))
        kept_price.append(float(price[i]))

    dropped = total - len(kept_ts)
    cleaning = {
        "input_rows": total,
        "kept_rows": len(kept_ts),
        "dropped_rows": dropped,
        "drop_ratio": dropped / total,
        "max_drop_ratio": config.max_drop_ratio,
        "drop_reasons": dict(sorted(reasons.items())),
        "denominator": "input_rows",
        "duplicate_rule": "keep_first_input_occurrence",
        "imputation": "none",
    }
    if cleaning["drop_ratio"] > config.max_drop_ratio:
        raise CleaningThresholdError(cleaning)
    return CleanedSeries(kept_ts, kept_factor, kept_price, cleaning)


# --------------------------------------------------------------------------
# Correlation / IC
# --------------------------------------------------------------------------

def pearson(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    """Pearson correlation, or None for <3 pairs or a constant series."""
    n = len(xs)
    if n < 3 or n != len(ys):
        return None
    mx, my = mean(xs), mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx <= 0 or syy <= 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return sxy / math.sqrt(sxx * syy)


def _average_ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        average = (i + j) / 2.0 + 1.0  # 1-based average rank for ties
        for k in range(i, j + 1):
            ranks[order[k]] = average
        i = j + 1
    return ranks


def spearman(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    """Spearman rank correlation (average ranks for ties), or None."""
    if len(xs) < 3 or len(xs) != len(ys):
        return None
    return pearson(_average_ranks(xs), _average_ranks(ys))


def _forward_returns(price: Sequence[float], horizon: int) -> list[Optional[float]]:
    out: list[Optional[float]] = [None] * len(price)
    for t in range(len(price) - horizon):
        out[t] = price[t + horizon] / price[t] - 1.0
    return out


def _ic_summary(values: list[Optional[float]], n_pairs: int, window: int) -> dict:
    usable = [v for v in values if v is not None]
    summary = {
        "ic_mean": None,
        "ic_std": None,
        "icir": None,
        "t_stat": None,
        "p_value_approx": None,
        "n_windows": len(usable),
        "window_pairs": window,
        "n_pairs": n_pairs,
        "unavailable_reason": None,
    }
    if not usable:
        summary["unavailable_reason"] = "constant_or_insufficient_series"
        return summary
    summary["ic_mean"] = mean(usable)
    if len(usable) >= 2:
        summary["ic_std"] = stdev(usable)
        if summary["ic_std"] > 0:
            summary["icir"] = summary["ic_mean"] / summary["ic_std"]
            summary["t_stat"] = summary["ic_mean"] / (
                summary["ic_std"] / math.sqrt(len(usable))
            )
            # Two-sided normal approximation; rolling windows overlap, so
            # this p-value is optimistic and labelled approximate.
            summary["p_value_approx"] = math.erfc(
                abs(summary["t_stat"]) / math.sqrt(2.0)
            )
    return summary


def compute_ic(
    factor: Sequence[float],
    forward: Sequence[Optional[float]],
    config: FactorReportConfig = FactorReportConfig(),
) -> dict:
    """Rolling-window time-series IC for one forward horizon.

    Pairs are (factor_t, forward_return_t) with a defined forward return,
    in time order.  Windows are ``config.ic_window`` consecutive pairs,
    stepped by one pair.  If fewer pairs than the window exist but at
    least ``config.min_ic_pairs`` do, a single partial window is used and
    ``window_pairs`` reports its true length.  Below ``min_ic_pairs`` all
    IC statistics are None with an explicit reason.  A constant factor or
    constant forward-return window yields no IC for that window.
    """
    pairs = [(f, r) for f, r in zip(factor, forward) if r is not None]
    n_pairs = len(pairs)
    if n_pairs < config.min_ic_pairs:
        empty = _ic_summary([], n_pairs, config.ic_window)
        empty["unavailable_reason"] = "insufficient_pairs"
        return {"pearson": empty, "spearman": dict(empty), "overall": {
            "pearson_ic": None, "spearman_ic": None, "n_pairs": n_pairs}}
    window = min(config.ic_window, n_pairs)
    pearson_windows: list[Optional[float]] = []
    spearman_windows: list[Optional[float]] = []
    for start in range(0, n_pairs - window + 1):
        chunk = pairs[start:start + window]
        xs = [p[0] for p in chunk]
        ys = [p[1] for p in chunk]
        pearson_windows.append(pearson(xs, ys))
        spearman_windows.append(spearman(xs, ys))
    return {
        "pearson": _ic_summary(pearson_windows, n_pairs, window),
        "spearman": _ic_summary(spearman_windows, n_pairs, window),
        "overall": {
            "pearson_ic": pearson([p[0] for p in pairs], [p[1] for p in pairs]),
            "spearman_ic": spearman([p[0] for p in pairs], [p[1] for p in pairs]),
            "n_pairs": n_pairs,
        },
        "window_note": (
            "rolling windows overlap by construction; t_stat/p_value are "
            "approximate and optimistic"
        ),
    }


# --------------------------------------------------------------------------
# Expanding-window quantile buckets (no lookahead)
# --------------------------------------------------------------------------

def _quantile(sorted_values: Sequence[float], q: float) -> float:
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[int(pos)]
    frac = pos - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def assign_quantiles_expanding(
    factor: Sequence[float],
    config: FactorReportConfig = FactorReportConfig(),
) -> tuple[list[Optional[int]], dict]:
    """Bucket each factor value against its own strictly-prior history.

    Expanding window (chosen over a rolling window because early research
    samples are short and a rolling boundary would discard scarce history;
    the cost is that boundaries stabilise slowly and old regimes keep
    weight).  Boundaries at time t use only factor[0:t]; appending future
    data can therefore never change an earlier assignment.  Cold start:
    the first ``config.min_history`` points are unassigned (None).  If the
    prior history is constant, boundaries are degenerate and the point is
    left unassigned rather than forced into an arbitrary bucket.
    """
    assignments: list[Optional[int]] = []
    history: list[float] = []  # kept sorted via insort
    cold_start = 0
    constant_history = 0
    for value in factor:
        if len(history) < config.min_history:
            assignments.append(None)
            cold_start += 1
        elif history[0] == history[-1]:
            assignments.append(None)
            constant_history += 1
        else:
            boundaries = [
                _quantile(history, k / config.quantiles)
                for k in range(1, config.quantiles)
            ]
            assignments.append(bisect.bisect_right(boundaries, value))
        bisect.insort(history, value)
    info = {
        "method": "expanding_window_strictly_prior_history",
        "quantiles": config.quantiles,
        "min_history": config.min_history,
        "cold_start_unassigned": cold_start,
        "constant_history_unassigned": constant_history,
        "assigned": sum(1 for a in assignments if a is not None),
    }
    return assignments, info


def turnover_stats(assignments: Sequence[Optional[int]], quantiles: int) -> dict:
    """Bucket-assignment turnover.

    Denominator is the number of adjacent timestamp pairs where *both*
    points are assigned; pairs touching a cold-start/constant-history
    unassigned point are excluded from numerator and denominator alike.
    ``assignment_turnover`` is changed/transitions in [0, 1];
    ``mean_abs_bucket_change_normalised`` additionally weights jump size
    by dividing by (quantiles - 1).
    """
    transitions = 0
    changed = 0
    abs_change = 0
    for prev, cur in zip(assignments, assignments[1:]):
        if prev is None or cur is None:
            continue
        transitions += 1
        if cur != prev:
            changed += 1
        abs_change += abs(cur - prev)
    return {
        "transitions": transitions,
        "changed": changed,
        "assignment_turnover": (changed / transitions) if transitions else None,
        "mean_abs_bucket_change_normalised": (
            abs_change / transitions / (quantiles - 1)
            if transitions and quantiles > 1 else None
        ),
        "denominator": "adjacent_pairs_both_assigned",
    }


# --------------------------------------------------------------------------
# Alpha / beta, costs, multiple testing
# --------------------------------------------------------------------------

def ols_alpha_beta(
    strategy: Sequence[float], benchmark: Sequence[float]
) -> dict:
    """OLS of strategy return on benchmark return (same timestamps).

    Both series must already be aligned bar-for-bar; the caller reports
    the return frequency.  Alpha is per period (per bar at the configured
    primary horizon), not annualised.  Returns None fields when there are
    fewer than 3 pairs or the benchmark is constant.
    """
    n = len(strategy)
    result = {
        "alpha_per_period": None, "beta": None, "r_squared": None,
        "residual_std": None, "n_pairs": n, "unavailable_reason": None,
    }
    if n != len(benchmark):
        raise ValueError("strategy and benchmark must be aligned (equal length)")
    if n < 3:
        result["unavailable_reason"] = "insufficient_pairs"
        return result
    mx, my = mean(benchmark), mean(strategy)
    sxx = sum((x - mx) ** 2 for x in benchmark)
    if sxx <= 0:
        result["unavailable_reason"] = "constant_benchmark"
        return result
    sxy = sum((x - mx) * (y - my) for x, y in zip(benchmark, strategy))
    beta = sxy / sxx
    alpha = my - beta * mx
    residuals = [y - (alpha + beta * x) for x, y in zip(benchmark, strategy)]
    ss_res = sum(r * r for r in residuals)
    ss_tot = sum((y - my) ** 2 for y in strategy)
    result.update(
        alpha_per_period=alpha,
        beta=beta,
        r_squared=(1 - ss_res / ss_tot) if ss_tot > 0 else None,
        residual_std=math.sqrt(ss_res / (n - 2)),
    )
    return result


@dataclass
class CostResult:
    net_returns: list[float]
    cost_applied: bool
    label: str
    total_cost: float = 0.0


def apply_transaction_costs(
    gross_returns: Sequence[float],
    position_changes: Sequence[float],
    fee_rate: Optional[float] = None,
) -> CostResult:
    """Cost interface: gross returns + position changes + fee -> net.

    ``position_changes[t]`` is the absolute position change (in units of
    full position) charged against period t.  With ``fee_rate=None`` this
    is an explicit passthrough: the returned series equals the gross
    series and is labelled GROSS_NOT_COST_ADJUSTED; it must never be
    presented as a net return.
    """
    if len(gross_returns) != len(position_changes):
        raise ValueError("gross_returns and position_changes must align")
    if fee_rate is None:
        return CostResult(list(gross_returns), False, GROSS_LABEL, 0.0)
    if fee_rate < 0:
        raise ValueError("fee_rate must be >= 0")
    costs = [fee_rate * abs(change) for change in position_changes]
    net = [g - c for g, c in zip(gross_returns, costs)]
    return CostResult(net, True, NET_LABEL, sum(costs))


def holm_adjust(
    p_values: Mapping[str, Optional[float]],
) -> dict[str, Optional[float]]:
    """Holm step-down adjusted p-values; None inputs stay None.

    Only non-None p-values count toward the family size.  Adjusted values
    are monotone in the sorted raw values and capped at 1.
    """
    items = [(k, v) for k, v in p_values.items() if v is not None]
    for _, v in items:
        if not 0.0 <= v <= 1.0:
            raise ValueError("p-values must be in [0, 1]")
    m = len(items)
    adjusted: dict[str, Optional[float]] = {k: None for k in p_values}
    running_max = 0.0
    for rank, (key, value) in enumerate(sorted(items, key=lambda kv: kv[1])):
        candidate = min(1.0, (m - rank) * value)
        running_max = max(running_max, candidate)
        adjusted[key] = running_max
    return adjusted


# --------------------------------------------------------------------------
# Report assembly
# --------------------------------------------------------------------------

def build_factor_report(
    timestamps: Sequence[Hashable],
    factor: Sequence,
    price: Sequence,
    config: FactorReportConfig = FactorReportConfig(),
    factor_name: str = "UNNAMED_FACTOR",
) -> dict:
    """Build the four-section factor report dict.

    Sections: summary (metadata, cleaning, conclusions kept separate from
    detail), returns (quantile buckets, long/short, alpha/beta, costs),
    information (rolling IC per horizon), turnover (assignment turnover
    and factor autocorrelation decay).  Every return figure is gross
    unless ``config.fee_rate`` is set; p-values are uncorrected unless
    ``config.apply_holm`` is set.  Both states are labelled in-band.
    """
    cleaned = clean_series(timestamps, factor, price, config)
    f, p = cleaned.factor, cleaned.price
    assignments, bucket_info = assign_quantiles_expanding(f, config)

    information: dict[str, dict] = {}
    returns_by_horizon: dict[str, dict] = {}
    for horizon in config.horizons:
        forward = _forward_returns(p, horizon)
        information[str(horizon)] = compute_ic(f, forward, config)
        buckets = []
        for bucket in range(config.quantiles):
            values = [
                forward[t] for t in range(len(f))
                if assignments[t] == bucket and forward[t] is not None
            ]
            buckets.append({
                "bucket": bucket,
                "n": len(values),
                "mean_forward_return_gross": mean(values) if values else None,
            })
        top = buckets[-1]["mean_forward_return_gross"]
        bottom = buckets[0]["mean_forward_return_gross"]
        returns_by_horizon[str(horizon)] = {
            "horizon_bars": horizon,
            "buckets": buckets,
            "long_short_mean_gross": (
                top - bottom if top is not None and bottom is not None else None
            ),
            "return_label": GROSS_LABEL,
        }

    # Long/short strategy on the primary horizon: +1 top bucket,
    # -1 bottom bucket, 0 otherwise/unassigned.  Benchmark is the asset's
    # own buy-and-hold return over the same bars (same timestamps).
    primary_forward = _forward_returns(p, config.primary_horizon)
    strategy: list[float] = []
    benchmark: list[float] = []
    positions: list[float] = []
    for t in range(len(f)):
        if primary_forward[t] is None:
            continue
        bucket = assignments[t]
        position = 0.0
        if bucket == config.quantiles - 1:
            position = 1.0
        elif bucket == 0:
            position = -1.0
        positions.append(position)
        strategy.append(position * primary_forward[t])
        benchmark.append(primary_forward[t])
    position_changes = [
        abs(positions[i] - (positions[i - 1] if i else 0.0))
        for i in range(len(positions))
    ]
    costs = apply_transaction_costs(strategy, position_changes, config.fee_rate)
    alpha_beta = ols_alpha_beta(strategy, benchmark)
    alpha_beta.update({
        "benchmark": "asset_buy_and_hold_same_bars",
        "return_frequency": f"{config.primary_horizon}_bar_forward_return",
        "alignment": "strategy_and_benchmark_same_timestamp",
        "overlap_note": (
            "primary_horizon > 1 makes consecutive strategy returns overlap"
            if config.primary_horizon > 1 else "non_overlapping"
        ),
        "return_label": GROSS_LABEL,
    })

    # Multiple-testing interface over the Spearman IC p-values.
    raw_p = {
        f"spearman_ic_h{h}": information[str(h)]["spearman"]["p_value_approx"]
        for h in config.horizons
    }
    if config.apply_holm:
        adjusted_p: dict[str, Optional[float]] = holm_adjust(raw_p)
        p_label = HOLM_LABEL
    else:
        adjusted_p = {k: None for k in raw_p}
        p_label = UNCORRECTED_LABEL

    autocorr = {}
    for lag in config.autocorr_lags:
        if len(f) > lag:
            autocorr[str(lag)] = {
                "lag_bars": lag,
                "autocorrelation": pearson(f[lag:], f[:-lag]),
                "n_pairs": len(f) - lag,
            }
        else:
            autocorr[str(lag)] = {
                "lag_bars": lag, "autocorrelation": None, "n_pairs": 0,
            }

    conclusions = [
        "Diagnostic tool output only; no return conclusion about a real "
        "factor is drawn from this report.",
        f"All return figures are labelled {GROSS_LABEL}"
        + ("; a fee rate was supplied, see returns.costs for net figures."
           if costs.cost_applied else
           "; no transaction costs have been deducted."),
        f"P-values: {p_label} (normal approximation, overlapping windows).",
    ]

    return {
        "summary": {
            "factor_name": factor_name,
            "tool": "dorothy.research.factor_report",
            "reference": (
                "section layout informed by alphalens-reloaded "
                "(Apache-2.0); time-series adaptation, no code copied"
            ),
            "config": {
                "horizons_bars": list(config.horizons),
                "ic_window_pairs": config.ic_window,
                "min_ic_pairs": config.min_ic_pairs,
                "quantiles": config.quantiles,
                "min_history": config.min_history,
                "primary_horizon_bars": config.primary_horizon,
                "autocorr_lags_bars": list(config.autocorr_lags),
                "max_drop_ratio": config.max_drop_ratio,
                "fee_rate": config.fee_rate,
                "apply_holm": config.apply_holm,
            },
            "cleaning": cleaned.cleaning,
            "bucketing": bucket_info,
            "conclusions": conclusions,
        },
        "returns": {
            "by_horizon": returns_by_horizon,
            "alpha_beta": alpha_beta,
            "costs": {
                "cost_applied": costs.cost_applied,
                "label": costs.label,
                "fee_rate": config.fee_rate,
                "strategy_mean_gross": mean(strategy) if strategy else None,
                "strategy_mean_net": (
                    mean(costs.net_returns)
                    if costs.cost_applied and costs.net_returns else None
                ),
                "total_cost": costs.total_cost,
                "n_periods": len(strategy),
                "position_rule": "+1 top bucket, -1 bottom bucket, 0 else",
            },
        },
        "information": {
            "by_horizon": information,
            "multiple_testing": {
                "label": p_label,
                "p_value_raw": raw_p,
                "p_value_holm_adjusted": adjusted_p,
            },
        },
        "turnover": {
            "assignment": turnover_stats(assignments, config.quantiles),
            "factor_autocorrelation": autocorr,
        },
    }


# --------------------------------------------------------------------------
# Rendering: deterministic, reproducible
# --------------------------------------------------------------------------

def _sanitize(value):
    """Round floats to 10 decimals; non-finite -> None; -0.0 -> 0.0."""
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        rounded = round(value, 10)
        return 0.0 if rounded == 0 else rounded
    if isinstance(value, dict):
        return {k: _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v) for v in value]
    return value


def render_json(report: dict) -> str:
    """Deterministic JSON: sorted keys, floats rounded to 10 decimals,
    unavailable values as null, NaN/Infinity never emitted."""
    return json.dumps(
        _sanitize(report), sort_keys=True, indent=2, allow_nan=False
    ) + "\n"


def _fmt(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def render_markdown(report: dict) -> str:
    """Markdown tear sheet with the same four sections as the JSON form.
    Numbers use 6 significant digits; unavailable values show as n/a."""
    s = report["summary"]
    lines = [
        f"# Factor report: {s['factor_name']}",
        "",
        "## Summary",
        "",
        f"- Cleaning: kept {s['cleaning']['kept_rows']}/"
        f"{s['cleaning']['input_rows']} rows "
        f"(dropped {s['cleaning']['dropped_rows']}, "
        f"ratio {_fmt(s['cleaning']['drop_ratio'])}, "
        f"reasons {s['cleaning']['drop_reasons']})",
        f"- Bucketing: {s['bucketing']['method']}, "
        f"{s['bucketing']['quantiles']} quantiles, "
        f"min_history {s['bucketing']['min_history']}, "
        f"assigned {s['bucketing']['assigned']}",
        "",
        "Conclusions (separate from detail below):",
        "",
    ]
    lines += [f"- {c}" for c in s["conclusions"]]
    lines += ["", "## Returns (gross unless labelled net)", ""]
    for horizon, block in report["returns"]["by_horizon"].items():
        lines.append(
            f"### Horizon {horizon} bars — long/short mean gross: "
            f"{_fmt(block['long_short_mean_gross'])}"
        )
        lines += ["", "| bucket | n | mean forward return (gross) |",
                  "|---|---|---|"]
        for bucket in block["buckets"]:
            lines.append(
                f"| {bucket['bucket']} | {bucket['n']} | "
                f"{_fmt(bucket['mean_forward_return_gross'])} |"
            )
        lines.append("")
    ab = report["returns"]["alpha_beta"]
    lines += [
        f"Alpha/beta vs asset buy-and-hold ({ab['return_frequency']}): "
        f"alpha/period {_fmt(ab['alpha_per_period'])}, "
        f"beta {_fmt(ab['beta'])}, R² {_fmt(ab['r_squared'])}, "
        f"n {ab['n_pairs']}",
        "",
        f"Costs: {report['returns']['costs']['label']}, "
        f"strategy mean gross "
        f"{_fmt(report['returns']['costs']['strategy_mean_gross'])}, "
        f"mean net {_fmt(report['returns']['costs']['strategy_mean_net'])}",
        "",
        "## Information (rolling time-series IC)",
        "",
        "| horizon (bars) | method | IC mean | ICIR | t | windows | pairs |",
        "|---|---|---|---|---|---|---|",
    ]
    for horizon, block in report["information"]["by_horizon"].items():
        for method in ("pearson", "spearman"):
            ic = block[method]
            lines.append(
                f"| {horizon} | {method} | {_fmt(ic['ic_mean'])} | "
                f"{_fmt(ic['icir'])} | {_fmt(ic['t_stat'])} | "
                f"{ic['n_windows']} | {ic['n_pairs']} |"
            )
    lines += [
        "",
        f"Multiple testing: {report['information']['multiple_testing']['label']}",
        "",
        "## Turnover",
        "",
    ]
    assignment = report["turnover"]["assignment"]
    lines.append(
        f"- Assignment turnover: {_fmt(assignment['assignment_turnover'])} "
        f"({assignment['changed']}/{assignment['transitions']} transitions, "
        f"denominator: {assignment['denominator']})"
    )
    for lag, block in report["turnover"]["factor_autocorrelation"].items():
        lines.append(
            f"- Factor autocorrelation lag {lag} bars: "
            f"{_fmt(block['autocorrelation'])} (n {block['n_pairs']})"
        )
    lines.append("")
    return "\n".join(lines)
