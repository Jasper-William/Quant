"""Truncation-replay lookahead detector tests (synthetic fixtures only)."""

import math
import random

import pytest

from dorothy.research.lookahead import (
    DataRequirement,
    LookaheadConfig,
    SignalContractError,
    SignalRegistry,
    check_lookahead,
    format_result,
    select_truncation_points,
)
from dorothy.research.lookahead.fixtures import (
    centered_moving_average,
    negative_shift,
    synthetic_bars,
    trailing_moving_average,
)


def test_clean_trailing_signal_passes():
    rows = synthetic_bars(500, seed=1)
    result = check_lookahead(trailing_moving_average, rows, name="trailing")
    assert result.passed
    assert result.divergences == ()
    assert result.first_divergence is None
    assert result.n_rows == 500
    assert len(result.truncation_points) == 20
    assert result.truncation_points[-1] == 498  # n-2: last detectable point


def test_negative_shift_detected_at_truncation_index():
    rows = synthetic_bars(200, seed=2)
    result = check_lookahead(
        negative_shift,
        rows,
        name="neg_shift",
        config=LookaheadConfig(truncation_points=(50, 100, 198)),
    )
    assert not result.passed
    first = result.first_divergence
    # signal[T] = close[T+1] in full run, missing when truncated at T.
    assert first.index == 50
    assert first.truncation_index == 50
    assert first.full_value == rows[51]["close"]
    assert first.truncated_value is None
    assert first.difference is None
    assert {d.index for d in result.divergences} == {50, 100, 198}


def test_centered_window_detected():
    rows = synthetic_bars(200, seed=3)
    result = check_lookahead(
        centered_moving_average,
        rows,
        name="centered",
        config=LookaheadConfig(truncation_points=(100,)),
    )
    assert not result.passed
    first = result.first_divergence
    # Centred window(5) at i=T-1 already reads close[T+1] in the full run.
    assert first.index == 99
    assert first.truncation_index == 100
    assert first.difference is not None and first.difference != 0.0


def test_full_sample_normalisation_detected_early():
    rows = synthetic_bars(300, seed=4)

    def zscore(rows_):
        closes = [r["close"] for r in rows_]
        mean = sum(closes) / len(closes)  # full-sample: leaks future
        return [c - mean for c in closes]

    result = check_lookahead(
        zscore, rows, config=LookaheadConfig(truncation_points=(150,))
    )
    assert not result.passed
    assert result.first_divergence.index == 0


def test_nan_and_none_are_missing_and_equal():
    rows = synthetic_bars(50, seed=5)

    def signal(rows_):
        return [None if i % 2 == 0 else float("nan") for i in range(len(rows_))]

    result = check_lookahead(signal, rows, config=LookaheadConfig(truncation_points=(25,)))
    assert result.passed


def test_missing_vs_number_is_divergence():
    rows = synthetic_bars(50, seed=5)

    def signal(rows_):
        # Value appears only when future rows exist: lookahead by presence.
        return [1.0 if len(rows_) > 30 else None for _ in rows_]

    result = check_lookahead(signal, rows, config=LookaheadConfig(truncation_points=(25,)))
    assert not result.passed
    assert result.first_divergence.index == 0


def test_tolerance_configurable():
    rows = synthetic_bars(100, seed=6)

    def signal(rows_):
        # Tiny dependence on dataset length: within loose tol, outside strict.
        return [r["close"] + len(rows_) * 1e-12 for r in rows_]

    strict = check_lookahead(
        signal, rows, config=LookaheadConfig(truncation_points=(50,), atol=0.0, rtol=0.0)
    )
    loose = check_lookahead(
        signal, rows, config=LookaheadConfig(truncation_points=(50,), atol=1e-6, rtol=0.0)
    )
    assert not strict.passed
    assert loose.passed


def test_output_length_contract_enforced():
    rows = synthetic_bars(50, seed=7)
    with pytest.raises(SignalContractError):
        check_lookahead(lambda rows_: [1.0] * (len(rows_) - 1), rows)
    with pytest.raises(SignalContractError):
        check_lookahead(lambda rows_: [1.0] * (len(rows_) + 1), rows)
    with pytest.raises(SignalContractError):
        check_lookahead(lambda rows_: ["x"] * len(rows_), rows)


def test_determinism_repeat_runs_identical():
    rows = synthetic_bars(400, seed=8)
    first = check_lookahead(centered_moving_average, rows, name="c")
    second = check_lookahead(centered_moving_average, rows, name="c")
    assert first == second  # elapsed_seconds excluded from equality
    assert first.to_dict() == second.to_dict()


def test_nondeterministic_signal_flagged():
    rows = synthetic_bars(100, seed=9)
    rng = random.Random()  # unseeded: different values every call

    def signal(rows_):
        return [rng.random() for _ in rows_]

    result = check_lookahead(signal, rows, name="rand")
    assert not result.passed
    assert any(d.kind == "nondeterministic" for d in result.divergences)


def test_seeded_signal_passes_and_seed_recorded():
    rows = synthetic_bars(200, seed=10)

    def signal(rows_):
        rng = random.Random(42)
        return [r["close"] + rng.random() * 0.0 for r in rows_]

    result = check_lookahead(signal, rows, config=LookaheadConfig(seed=42))
    assert result.passed
    assert result.seed == 42


def test_truncation_point_selection():
    assert select_truncation_points(2, 20) == (0,)
    points = select_truncation_points(100_000, 20)
    assert len(points) == 20
    assert points[0] == 0
    assert points[-1] == 99_998
    assert list(points) == sorted(set(points))
    with pytest.raises(ValueError):
        select_truncation_points(1, 20)
    with pytest.raises(ValueError):
        check_lookahead(trailing_moving_average, synthetic_bars(10),
                        config=LookaheadConfig(truncation_points=(10,)))


def test_registry_one_entry_registration_and_check_all():
    registry = SignalRegistry()
    registry.register(
        "trailing",
        trailing_moving_average,
        requirement=DataRequirement(fields=("close",), min_history=20),
    )
    registry.register("neg", negative_shift,
                      requirement=DataRequirement(fields=("close",)))
    rows = synthetic_bars(300, seed=11)
    results = registry.check_all({"trailing": rows, "neg": rows})
    by_name = {r.name: r for r in results}
    assert by_name["trailing"].passed
    assert not by_name["neg"].passed
    with pytest.raises(ValueError):
        registry.register("trailing", trailing_moving_average)
    with pytest.raises(KeyError):
        registry.check_all({"trailing": rows})
    with pytest.raises(ValueError):
        registry.check("trailing", synthetic_bars(5, seed=11))
    with pytest.raises(ValueError):
        registry.check("neg", [{"open": 1.0}] * 50)


def test_format_result_failure_output():
    rows = synthetic_bars(100, seed=12)
    result = check_lookahead(negative_shift, rows, name="neg",
                             config=LookaheadConfig(truncation_points=(40,)))
    text = format_result(result)
    assert text.startswith("[FAIL] lookahead check 'neg'")
    assert "index=40" in text
    assert "truncation_index=40" in text
    ok = format_result(check_lookahead(trailing_moving_average, rows, name="t"))
    assert ok.startswith("[PASS]")


def test_infinity_rules():
    rows = synthetic_bars(50, seed=13)
    same = check_lookahead(lambda rows_: [math.inf] * len(rows_), rows,
                           config=LookaheadConfig(truncation_points=(25,)))
    assert same.passed

    def flips(rows_):
        return [math.inf if len(rows_) > 30 else -math.inf for _ in rows_]

    assert not check_lookahead(
        flips, rows, config=LookaheadConfig(truncation_points=(25,))
    ).passed


def test_performance_100k_rows():
    # 100k synthetic bars; 5 truncation points keeps this in the regular
    # suite.  The 20-point default is measured via the benchmark command
    # (python -m dorothy.research.lookahead benchmark --rows 100000).
    rows = synthetic_bars(100_000, seed=0)
    result = check_lookahead(
        trailing_moving_average,
        rows,
        name="trailing_100k",
        config=LookaheadConfig(num_truncation_points=5),
    )
    assert result.passed
    assert result.n_rows == 100_000
    assert result.elapsed_seconds < 30.0
