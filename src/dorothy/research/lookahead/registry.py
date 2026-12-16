"""Signal registry for lookahead checks.

Adding a signal to the gate is one registration::

    registry = SignalRegistry()
    registry.register(
        "my_signal",
        compute_my_signal,
        requirement=DataRequirement(fields=("close",), min_history=20),
    )
    results = registry.check_all({"my_signal": rows})
    exit_code = 0 if all(r.passed for r in results) else 1

Limitations: registration declares intent, it cannot enforce purity.
A compute function that reads external state or closes over the full
dataset can still evade detection (see checker module blind spots).
``seed`` is declared here and recorded in results; compute functions
using randomness must seed themselves deterministically from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional, Sequence

from .checker import CheckResult, ComputeFn, LookaheadConfig, check_lookahead

__all__ = ["DataRequirement", "SignalRegistry", "SignalSpec"]


@dataclass(frozen=True)
class DataRequirement:
    """Declared input needs of a signal.

    ``fields``: row keys the signal reads (validated on mapping rows).
    ``min_history``: minimum rows before the first meaningful value;
    datasets shorter than this are rejected instead of silently checked
    on an all-missing signal.  ``description``: free-text provenance.
    """

    fields: tuple = ()
    min_history: int = 1
    description: str = ""

    def __post_init__(self) -> None:
        if self.min_history < 1:
            raise ValueError("min_history must be >= 1")


@dataclass(frozen=True)
class SignalSpec:
    name: str
    compute: ComputeFn
    requirement: DataRequirement = DataRequirement()
    seed: int = 0


class SignalRegistry:
    def __init__(self) -> None:
        self._specs: dict = {}

    def register(
        self,
        name: str,
        compute: ComputeFn,
        *,
        requirement: Optional[DataRequirement] = None,
        seed: int = 0,
    ) -> SignalSpec:
        if not name:
            raise ValueError("signal name must not be empty")
        if name in self._specs:
            raise ValueError(f"signal {name!r} already registered")
        spec = SignalSpec(
            name=name,
            compute=compute,
            requirement=requirement or DataRequirement(),
            seed=seed,
        )
        self._specs[name] = spec
        return spec

    def get(self, name: str) -> SignalSpec:
        return self._specs[name]

    def names(self) -> tuple:
        return tuple(sorted(self._specs))

    def check(
        self,
        name: str,
        rows: Sequence,
        *,
        config: Optional[LookaheadConfig] = None,
    ) -> CheckResult:
        spec = self.get(name)
        if len(rows) < spec.requirement.min_history:
            raise ValueError(
                f"{name}: dataset has {len(rows)} rows, "
                f"declared min_history={spec.requirement.min_history}"
            )
        for field_name in spec.requirement.fields:
            for i, row in enumerate(rows):
                if not isinstance(row, Mapping) or field_name not in row:
                    raise ValueError(
                        f"{name}: row {i} lacks declared field {field_name!r}"
                    )
        base = config or LookaheadConfig()
        effective = LookaheadConfig(
            atol=base.atol,
            rtol=base.rtol,
            num_truncation_points=base.num_truncation_points,
            truncation_points=base.truncation_points,
            seed=spec.seed,
            repeat_full_check=base.repeat_full_check,
        )
        return check_lookahead(spec.compute, rows, name=name, config=effective)

    def check_all(
        self,
        datasets: Mapping,
        *,
        config: Optional[LookaheadConfig] = None,
    ) -> tuple:
        """Check every registered signal against ``datasets[name]``.

        Missing dataset for a registered name is an error, not a skip:
        a silently skipped signal would look identical to a pass in CI.
        """
        results = []
        for name in self.names():
            if name not in datasets:
                raise KeyError(f"no dataset supplied for registered signal {name!r}")
            results.append(self.check(name, datasets[name], config=config))
        return tuple(results)
