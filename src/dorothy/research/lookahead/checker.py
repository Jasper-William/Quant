"""Truncation-replay lookahead detection.

Idea borrowed from Freqtrade's lookahead analysis (GPL-3.0; concept only,
no code copied -- this is an independent implementation): recompute a
signal on data truncated at several points ``T`` (only rows ``<= T``) and
compare every value at index ``<= T`` against the full-data computation.
Any difference means the value at that index depended on rows after ``T``,
i.e. on the future relative to that truncation point.

Contract for a signal function
-------------------------------
``compute(rows) -> sequence`` where ``rows`` is a tuple of row mappings
(read-only views) in chronological order and the returned sequence has
exactly ``len(rows)`` entries, positionally aligned: entry ``i`` is the
signal value for row ``i``.  Values must be real numbers or ``None``
(missing).  Returning a different length is a contract violation and
raises :class:`SignalContractError` -- it is never silently padded,
truncated or re-aligned, because length drift is itself a common way
future information leaks into an index shift.

Comparison rules
----------------
- Alignment is purely positional (index ``i`` vs index ``i``).
- ``None`` and NaN are both "missing" and compare equal to each other;
  missing vs a number is a divergence.
- Same-signed infinities compare equal; infinity vs anything else is a
  divergence.
- Finite values diverge when ``|full - truncated| > atol + rtol *
  max(|full|, |truncated|)``.
- For each truncation point only the *first* divergent index is recorded
  (bounded output); ``first_divergence`` is the smallest index across all
  truncation points.

Known blind spots (this detector cannot prove absence of lookahead)
--------------------------------------------------------------------
- External state: files, databases, network, environment, wall clock or
  module-level caches read inside ``compute`` are not truncated.
- Hidden caches keyed by object identity/length may return full-data
  results during truncated runs.
- Input data that already contains future information (e.g. a column
  revised after the fact, or a full-sample normalised column) cannot be
  detected: truncation cannot remove what is inside a row.
- Non-deterministic compute (unseeded randomness, dict/set iteration over
  unordered inputs, parallelism races) can cause false positives or mask
  real divergence; the optional repeat-full check flags plain
  non-determinism but cannot prove determinism.
- Dependencies not passed through ``rows`` (closures over the full
  dataset, default arguments capturing future rows) are invisible.
- Lookahead that only manifests between sampled truncation points, or
  only for data regimes absent from the supplied dataset, is missed.
  More truncation points shrink, but never eliminate, this gap.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Callable, Mapping, Optional, Sequence

__all__ = [
    "CheckResult",
    "Divergence",
    "LookaheadConfig",
    "SignalContractError",
    "check_lookahead",
    "format_result",
    "select_truncation_points",
]

ComputeFn = Callable[[tuple], Sequence]


class SignalContractError(ValueError):
    """Raised when a signal function violates the length/value contract."""


@dataclass(frozen=True)
class LookaheadConfig:
    """Checker configuration.

    ``truncation_points=None`` selects the default strategy: up to
    ``num_truncation_points`` evenly spaced indices in ``[0, n - 2]``
    (the last index ``n - 1`` is excluded because truncating there is
    identical to the full run and can detect nothing).  Explicit points
    may include ``n - 1`` as a sanity check; it is trivially consistent.
    ``seed`` is recorded in the result for reproducibility; signal
    functions that use randomness must seed themselves from a declared
    seed (see registry ``SignalSpec.seed``).
    """

    atol: float = 1e-9
    rtol: float = 1e-9
    num_truncation_points: int = 20
    truncation_points: Optional[tuple] = None
    seed: int = 0
    repeat_full_check: bool = True

    def __post_init__(self) -> None:
        if self.atol < 0 or self.rtol < 0:
            raise ValueError("tolerances must be non-negative")
        if self.num_truncation_points < 1:
            raise ValueError("num_truncation_points must be >= 1")


@dataclass(frozen=True)
class Divergence:
    index: int
    truncation_index: int
    full_value: Optional[float]
    truncated_value: Optional[float]
    difference: Optional[float]  # full - truncated; None if either missing/inf-mismatch
    kind: str = "lookahead"  # or "nondeterministic"


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    n_rows: int
    truncation_points: tuple
    divergences: tuple  # first divergence per truncation point (+ repeat-full)
    checked_values: int
    atol: float
    rtol: float
    seed: int
    elapsed_seconds: float = field(default=0.0, compare=False)

    @property
    def first_divergence(self) -> Optional[Divergence]:
        if not self.divergences:
            return None
        return min(self.divergences, key=lambda d: (d.index, d.truncation_index))

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "passed": self.passed,
            "n_rows": self.n_rows,
            "truncation_points": list(self.truncation_points),
            "checked_values": self.checked_values,
            "atol": self.atol,
            "rtol": self.rtol,
            "seed": self.seed,
            "divergences": [
                {
                    "index": d.index,
                    "truncation_index": d.truncation_index,
                    "full_value": d.full_value,
                    "truncated_value": d.truncated_value,
                    "difference": d.difference,
                    "kind": d.kind,
                }
                for d in self.divergences
            ],
        }


def select_truncation_points(n_rows: int, num_points: int) -> tuple:
    """Evenly spaced truncation indices in ``[0, n_rows - 2]``.

    Even spacing bounds the largest undetected gap between consecutive
    truncation points while keeping cost linear in ``num_points``; the
    final point ``n_rows - 2`` is always included because a one-bar
    lookahead (e.g. negative shift) is only visible when truncating
    before the last row.
    """
    if n_rows < 2:
        raise ValueError("need at least 2 rows to truncate")
    last = n_rows - 2
    k = min(num_points, last + 1)
    if k == 1:
        return (last,)
    points = {round(i * last / (k - 1)) for i in range(k)}
    points.add(last)
    return tuple(sorted(points))


def _freeze_rows(rows: Sequence) -> tuple:
    frozen = []
    for row in rows:
        if isinstance(row, Mapping):
            frozen.append(MappingProxyType(dict(row)))
        else:
            frozen.append(row)
    return tuple(frozen)


def _coerce_values(raw: Sequence, expected_len: int, context: str) -> list:
    if isinstance(raw, (str, bytes)) or not hasattr(raw, "__len__"):
        raise SignalContractError(
            f"{context}: signal must return a sized sequence, got {type(raw).__name__}"
        )
    if len(raw) != expected_len:
        raise SignalContractError(
            f"{context}: signal returned {len(raw)} values for {expected_len} rows; "
            "output length must equal input length (no padding/truncation/re-alignment)"
        )
    values = []
    for i, value in enumerate(raw):
        if value is None:
            values.append(None)
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SignalContractError(
                f"{context}: value at index {i} is {type(value).__name__}, "
                "expected a real number or None"
            )
        else:
            values.append(float(value))
    return values


def _is_missing(value: Optional[float]) -> bool:
    return value is None or math.isnan(value)


def _divergence_at(index, truncation_index, full, truncated, config, kind):
    if _is_missing(full) and _is_missing(truncated):
        return None
    if _is_missing(full) or _is_missing(truncated):
        return Divergence(index, truncation_index, full, truncated, None, kind)
    if math.isinf(full) or math.isinf(truncated):
        if full == truncated:
            return None
        return Divergence(index, truncation_index, full, truncated, None, kind)
    difference = full - truncated
    if abs(difference) > config.atol + config.rtol * max(abs(full), abs(truncated)):
        return Divergence(index, truncation_index, full, truncated, difference, kind)
    return None


def check_lookahead(
    compute: ComputeFn,
    rows: Sequence,
    *,
    name: str = "<unnamed>",
    config: Optional[LookaheadConfig] = None,
) -> CheckResult:
    """Run truncation-replay detection for one signal function.

    Cost: ``1 + len(truncation_points)`` signal computations (plus one
    repeat-full computation when enabled), each on at most ``n`` rows,
    and ``sum(T + 1)`` value comparisons -- i.e. ``O(k * (compute(n) +
    n))`` for ``k`` truncation points.  The default ``k=20`` keeps this
    bounded independently of ``n`` while sampling the whole timeline.
    """
    config = config or LookaheadConfig()
    n = len(rows)
    if n < 2:
        raise ValueError("need at least 2 rows to check for lookahead")
    if config.truncation_points is not None:
        points = tuple(sorted(set(config.truncation_points)))
        for t in points:
            if not 0 <= t < n:
                raise ValueError(f"truncation point {t} out of range [0, {n - 1}]")
        if not points:
            raise ValueError("truncation_points must not be empty")
    else:
        points = select_truncation_points(n, config.num_truncation_points)

    frozen = _freeze_rows(rows)
    started = time.perf_counter()
    full = _coerce_values(compute(frozen), n, f"{name} full run")

    divergences = []
    checked = 0
    if config.repeat_full_check:
        repeat = _coerce_values(compute(frozen), n, f"{name} repeat full run")
        for i in range(n):
            checked += 1
            div = _divergence_at(i, n - 1, full[i], repeat[i], config, "nondeterministic")
            if div is not None:
                divergences.append(div)
                break

    for t in points:
        truncated = _coerce_values(
            compute(frozen[: t + 1]), t + 1, f"{name} truncated at {t}"
        )
        for i in range(t + 1):
            checked += 1
            div = _divergence_at(i, t, full[i], truncated[i], config, "lookahead")
            if div is not None:
                divergences.append(div)
                break

    return CheckResult(
        name=name,
        passed=not divergences,
        n_rows=n,
        truncation_points=points,
        divergences=tuple(divergences),
        checked_values=checked,
        atol=config.atol,
        rtol=config.rtol,
        seed=config.seed,
        elapsed_seconds=time.perf_counter() - started,
    )


def format_result(result: CheckResult) -> str:
    """One-block text report, suitable for CI logs."""
    status = "PASS" if result.passed else "FAIL"
    lines = [
        f"[{status}] lookahead check {result.name!r}: rows={result.n_rows} "
        f"truncation_points={len(result.truncation_points)} "
        f"checked_values={result.checked_values} "
        f"atol={result.atol:g} rtol={result.rtol:g} seed={result.seed}"
    ]
    for div in result.divergences:
        lines.append(
            f"  divergence kind={div.kind} index={div.index} "
            f"truncation_index={div.truncation_index} "
            f"full_value={div.full_value!r} truncated_value={div.truncated_value!r} "
            f"difference={div.difference!r}"
        )
    if not result.passed:
        first = result.first_divergence
        lines.append(
            f"  first divergence at index {first.index}: value computed with "
            f"data up to {first.truncation_index} differs from full-data value; "
            "the signal likely uses future rows (or is non-deterministic)."
        )
    return "\n".join(lines)
