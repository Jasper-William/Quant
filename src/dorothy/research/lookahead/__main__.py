"""Demo / benchmark entry point (synthetic data only).

Usage:
    python -m dorothy.research.lookahead demo
    python -m dorothy.research.lookahead benchmark --rows 100000 --points 20

Exit codes: 0 = all checks passed, 1 = divergence detected,
2 = usage/contract error.
"""

from __future__ import annotations

import argparse
import platform
import sys
import time

from .checker import LookaheadConfig, SignalContractError, check_lookahead, format_result
from .fixtures import (
    centered_moving_average,
    negative_shift,
    synthetic_bars,
    trailing_moving_average,
)


def _demo() -> int:
    rows = synthetic_bars(1000, seed=0)
    ok = True
    for name, fn in (
        ("trailing_moving_average", trailing_moving_average),
        ("centered_moving_average", centered_moving_average),
        ("negative_shift", negative_shift),
    ):
        result = check_lookahead(fn, rows, name=name)
        print(format_result(result))
        # Demo succeeds when the clean signal passes and both planted
        # lookahead signals are caught.
        expected_pass = name == "trailing_moving_average"
        ok = ok and (result.passed is expected_pass)
    print("demo expectation met" if ok else "demo expectation NOT met")
    return 0 if ok else 1


def _benchmark(rows_count: int, points: int, seed: int) -> int:
    rows = synthetic_bars(rows_count, seed=seed)
    config = LookaheadConfig(num_truncation_points=points, seed=seed)
    started = time.perf_counter()
    result = check_lookahead(trailing_moving_average, rows, name="trailing_ma20", config=config)
    elapsed = time.perf_counter() - started
    print(format_result(result))
    print(
        f"benchmark rows={rows_count} truncation_points={len(result.truncation_points)} "
        f"points={list(result.truncation_points)} checked_values={result.checked_values} "
        f"elapsed_seconds={elapsed:.3f} seed={seed}"
    )
    print(
        f"environment python={platform.python_version()} "
        f"platform={platform.platform()} machine={platform.machine()}"
    )
    return 0 if result.passed else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="dorothy.research.lookahead")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo")
    bench = sub.add_parser("benchmark")
    bench.add_argument("--rows", type=int, default=100_000)
    bench.add_argument("--points", type=int, default=20)
    bench.add_argument("--seed", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            return _demo()
        return _benchmark(args.rows, args.points, args.seed)
    except (SignalContractError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
