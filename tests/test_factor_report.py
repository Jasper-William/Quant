"""Synthetic-data tests for dorothy.research.factor_report (task B).

No real factor or market data is used; every series is constructed here
with known properties.
"""

import json
import math
import random

import pytest

from dorothy.research.factor_report import (
    CleaningThresholdError,
    FactorReportConfig,
    apply_transaction_costs,
    assign_quantiles_expanding,
    build_factor_report,
    clean_series,
    holm_adjust,
    ols_alpha_beta,
    render_json,
    render_markdown,
    turnover_stats,
)

SMALL = FactorReportConfig(
    horizons=(1, 5), ic_window=30, min_ic_pairs=10, min_history=20,
    autocorr_lags=(1, 5),
)


def prices_from_returns(returns, start=100.0):
    prices = [start]
    for r in returns:
        prices.append(prices[-1] * (1 + r))
    return prices


def test_known_ic_factor_equals_forward_return():
    rng = random.Random(7)
    returns = [rng.gauss(0, 0.01) for _ in range(300)]
    price = prices_from_returns(returns)
    # factor_t is exactly the 1-bar forward return at t.
    factor = returns + [0.0]
    report = build_factor_report(
        list(range(len(price))), factor, price, SMALL, "SYNTHETIC_KNOWN_IC"
    )
    ic = report["information"]["by_horizon"]["1"]
    assert ic["overall"]["pearson_ic"] == pytest.approx(1.0, abs=1e-9)
    assert ic["overall"]["spearman_ic"] == pytest.approx(1.0, abs=1e-9)
    assert ic["pearson"]["ic_mean"] == pytest.approx(1.0, abs=1e-9)
    assert ic["pearson"]["window_pairs"] == 30
    assert ic["pearson"]["n_pairs"] == 300


def test_pure_noise_factor_ic_near_zero():
    rng = random.Random(42)
    returns = [rng.gauss(0, 0.01) for _ in range(2000)]
    price = prices_from_returns(returns)
    factor_rng = random.Random(1234)
    factor = [factor_rng.gauss(0, 1) for _ in range(len(price))]
    config = FactorReportConfig(horizons=(1,), ic_window=100,
                                min_ic_pairs=20, min_history=50)
    report = build_factor_report(list(range(len(price))), factor, price, config)
    overall = report["information"]["by_horizon"]["1"]["overall"]
    assert abs(overall["pearson_ic"]) < 0.1
    assert abs(overall["spearman_ic"]) < 0.1


def test_expanding_quantiles_do_not_use_future_boundaries():
    rng = random.Random(3)
    base = [rng.gauss(0, 1) for _ in range(120)]
    # Extreme future values would shift any full-sample quantile boundary.
    extended = base + [1000.0] * 50 + [-1000.0] * 50
    config = FactorReportConfig(min_history=20)
    before, _ = assign_quantiles_expanding(base, config)
    after, _ = assign_quantiles_expanding(extended, config)
    assert after[:len(base)] == before
    assert all(a is None for a in before[:20])  # cold start
    assert all(a is not None for a in before[20:])


def test_constant_factor_ic_and_buckets_unavailable():
    n = 100
    price = prices_from_returns([0.001] * (n - 1))
    report = build_factor_report(
        list(range(n)), [1.5] * n, price, SMALL
    )
    ic = report["information"]["by_horizon"]["1"]["pearson"]
    assert ic["ic_mean"] is None
    assert ic["unavailable_reason"] == "constant_or_insufficient_series"
    assert report["summary"]["bucketing"]["assigned"] == 0
    assert report["turnover"]["assignment"]["assignment_turnover"] is None


def test_insufficient_pairs_ic_unavailable():
    n = 15
    price = prices_from_returns([0.001, -0.002] * 7)
    config = FactorReportConfig(horizons=(1,), min_ic_pairs=20, min_history=5)
    report = build_factor_report(list(range(n)), list(range(n)), price, config)
    ic = report["information"]["by_horizon"]["1"]["pearson"]
    assert ic["ic_mean"] is None
    assert ic["unavailable_reason"] == "insufficient_pairs"
    assert ic["n_pairs"] == 14


def test_cleaning_counts_reasons_and_duplicates():
    ts = [0, 1, 2, 2, 3, 4, 5, 6, 7, 8]
    factor = [0.1, None, 0.3, 0.4, float("nan"), 0.6, 0.7, 0.8, 0.9, 1.0]
    price = [100, 101, 102, 103, 104, -5, 106, 107, 108, 109]
    config = FactorReportConfig(max_drop_ratio=0.5)
    cleaned = clean_series(ts, factor, price, config)
    cleaning = cleaned.cleaning
    assert cleaning["input_rows"] == 10
    assert cleaning["dropped_rows"] == 4
    assert cleaning["drop_reasons"] == {
        "duplicate_timestamp": 1,
        "missing_factor": 1,
        "nonfinite_factor": 1,
        "nonpositive_price": 1,
    }
    assert cleaned.timestamps == [0, 2, 5, 6, 7, 8]


def test_cleaning_threshold_exceeded_raises_and_boundary_passes():
    # 8/20 = 0.40 > 0.35 default limit -> raise with auditable summary.
    ts = list(range(20))
    factor = [None] * 8 + [float(i) for i in range(12)]
    price = [100.0] * 20
    with pytest.raises(CleaningThresholdError) as excinfo:
        clean_series(ts, factor, price)
    assert excinfo.value.cleaning["drop_ratio"] == pytest.approx(0.40)
    assert excinfo.value.cleaning["drop_reasons"] == {"missing_factor": 8}
    # Exactly at the limit (7/20 = 0.35) passes: only strictly greater fails.
    factor = [None] * 7 + [float(i) for i in range(13)]
    cleaned = clean_series(ts, factor, price)
    assert cleaned.cleaning["drop_ratio"] == pytest.approx(0.35)


def test_turnover_definition_and_denominator():
    stats = turnover_stats([None, 0, 0, 4, 4, 1], quantiles=5)
    # Adjacent both-assigned pairs: (0,0) same, (0,4) change,
    # (4,4) same, (4,1) change -> 2/4.
    assert stats["transitions"] == 4
    assert stats["changed"] == 2
    assert stats["assignment_turnover"] == pytest.approx(0.5)
    assert stats["mean_abs_bucket_change_normalised"] == pytest.approx(
        (0 + 4 + 0 + 3) / 4 / 4
    )


def test_alpha_beta_known_regression():
    benchmark = [0.01, -0.02, 0.03, 0.005, -0.01, 0.02]
    strategy = [0.001 + 2.0 * x for x in benchmark]
    result = ols_alpha_beta(strategy, benchmark)
    assert result["alpha_per_period"] == pytest.approx(0.001, abs=1e-12)
    assert result["beta"] == pytest.approx(2.0, abs=1e-12)
    assert result["r_squared"] == pytest.approx(1.0, abs=1e-12)
    constant = ols_alpha_beta(strategy, [0.01] * len(strategy))
    assert constant["beta"] is None
    assert constant["unavailable_reason"] == "constant_benchmark"


def test_cost_interface_passthrough_and_net():
    gross = [0.01, -0.005, 0.02]
    changes = [1.0, 0.0, 2.0]
    passthrough = apply_transaction_costs(gross, changes, fee_rate=None)
    assert passthrough.net_returns == gross
    assert passthrough.cost_applied is False
    assert passthrough.label == "GROSS_NOT_COST_ADJUSTED"
    net = apply_transaction_costs(gross, changes, fee_rate=0.001)
    assert net.cost_applied is True
    assert net.label == "NET_OF_TRANSACTION_FEES"
    assert net.net_returns == pytest.approx([0.009, -0.005, 0.018])
    assert net.total_cost == pytest.approx(0.003)


def test_holm_adjustment_known_values():
    adjusted = holm_adjust({"a": 0.01, "b": 0.04, "c": 0.03, "d": None})
    # Sorted: a .01*3=.03, c .03*2=.06, b .04*1=.04 -> monotone max .06.
    assert adjusted["a"] == pytest.approx(0.03)
    assert adjusted["c"] == pytest.approx(0.06)
    assert adjusted["b"] == pytest.approx(0.06)
    assert adjusted["d"] is None
    with pytest.raises(ValueError):
        holm_adjust({"x": 1.5})


def test_report_structure_labels_and_rendering():
    rng = random.Random(11)
    returns = [rng.gauss(0, 0.01) for _ in range(400)]
    price = prices_from_returns(returns)
    factor = [r + rng.gauss(0, 0.005) for r in returns] + [0.0]
    report = build_factor_report(
        list(range(len(price))), factor, price, SMALL, "SYNTHETIC"
    )
    assert set(report) == {"summary", "returns", "information", "turnover"}
    assert report["returns"]["by_horizon"]["1"]["return_label"] == (
        "GROSS_NOT_COST_ADJUSTED"
    )
    assert report["returns"]["costs"]["strategy_mean_net"] is None
    assert report["information"]["multiple_testing"]["label"] == (
        "P_VALUES_UNCORRECTED_FOR_MULTIPLE_TESTING"
    )
    assert report["summary"]["conclusions"]  # conclusions kept in summary
    buckets = report["returns"]["by_horizon"]["1"]["buckets"]
    assert len(buckets) == 5
    assert sum(b["n"] for b in buckets) > 0
    assert report["turnover"]["factor_autocorrelation"]["1"]["n_pairs"] == 400

    text = render_json(report)
    assert "NaN" not in text and "Infinity" not in text
    parsed = json.loads(text)
    assert parsed["summary"]["factor_name"] == "SYNTHETIC"
    assert render_json(report) == text  # deterministic / reproducible

    markdown = render_markdown(report)
    for heading in ("## Summary", "## Returns", "## Information",
                    "## Turnover"):
        assert heading in markdown
    assert "GROSS_NOT_COST_ADJUSTED" in markdown


def test_report_with_fee_and_holm_labels():
    rng = random.Random(5)
    returns = [rng.gauss(0, 0.01) for _ in range(300)]
    price = prices_from_returns(returns)
    factor = returns + [0.0]
    config = FactorReportConfig(
        horizons=(1, 5), ic_window=30, min_ic_pairs=10, min_history=20,
        fee_rate=0.0005, apply_holm=True,
    )
    report = build_factor_report(list(range(len(price))), factor, price, config)
    assert report["returns"]["costs"]["label"] == "NET_OF_TRANSACTION_FEES"
    assert report["returns"]["costs"]["strategy_mean_net"] is not None
    assert report["information"]["multiple_testing"]["label"] == (
        "P_VALUES_HOLM_ADJUSTED"
    )
    adjusted = report["information"]["multiple_testing"][
        "p_value_holm_adjusted"]
    assert all(v is None or 0.0 <= v <= 1.0 for v in adjusted.values())


def test_config_validation():
    with pytest.raises(ValueError):
        FactorReportConfig(horizons=(0,))
    with pytest.raises(ValueError):
        FactorReportConfig(horizons=(1, 1))
    with pytest.raises(ValueError):
        FactorReportConfig(max_drop_ratio=1.0)
    with pytest.raises(ValueError):
        FactorReportConfig(fee_rate=-0.1)
    assert FactorReportConfig().horizons == (1, 5, 15, 60)
    assert math.isclose(FactorReportConfig().max_drop_ratio, 0.35)
