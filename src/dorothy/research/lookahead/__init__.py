"""Lookahead detector: truncation-replay comparison for signals.

Borrowed idea: Freqtrade lookahead analysis (GPL-3.0, concept only, no
code copied).  See ``checker`` module docstring for the signal contract,
comparison rules and known blind spots -- this tool reduces lookahead
risk, it does not and cannot prove a signal is lookahead-free.

Registering a signal (one entry, see ``registry``)::

    from dorothy.research.lookahead import DataRequirement, SignalRegistry
    registry = SignalRegistry()
    registry.register("my_signal", compute_my_signal,
                      requirement=DataRequirement(fields=("close",),
                                                  min_history=20))
    results = registry.check_all({"my_signal": rows})

CI integration (snippet only -- this task does not modify CI):
add a step after dependency installation in ``.github/workflows/ci.yml``::

    - name: Lookahead gate
      run: .venv/bin/pytest -q tests/test_lookahead_check.py

For registered production signals, add a dedicated test module that
builds synthetic/fixture rows, runs ``registry.check_all`` and asserts
every result passed, printing ``format_result`` on failure.  Failure
output looks like::

    [FAIL] lookahead check 'my_signal': rows=1000 truncation_points=20 ...
      divergence kind=lookahead index=979 truncation_index=979 \
full_value=101.25 truncated_value=None difference=None
      first divergence at index 979: ...

Exit-code convention for scripts: 0 = all passed, 1 = divergence,
2 = contract/usage error (see ``__main__``).
"""

from .checker import (
    CheckResult,
    Divergence,
    LookaheadConfig,
    SignalContractError,
    check_lookahead,
    format_result,
    select_truncation_points,
)
from .registry import DataRequirement, SignalRegistry, SignalSpec

__all__ = [
    "CheckResult",
    "DataRequirement",
    "Divergence",
    "LookaheadConfig",
    "SignalContractError",
    "SignalRegistry",
    "SignalSpec",
    "check_lookahead",
    "format_result",
    "select_truncation_points",
]
