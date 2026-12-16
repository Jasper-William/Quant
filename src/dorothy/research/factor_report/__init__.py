"""Time-series factor report tools (alphalens-inspired, adapted).

Section layout informed by alphalens-reloaded (Apache-2.0); implementation
is an original single-asset time-series adaptation with no copied code.
See core.py for definitions, labels and limitations.
"""

from .core import (
    CleaningThresholdError,
    CostResult,
    FactorReportConfig,
    apply_transaction_costs,
    assign_quantiles_expanding,
    build_factor_report,
    clean_series,
    compute_ic,
    holm_adjust,
    ols_alpha_beta,
    pearson,
    render_json,
    render_markdown,
    spearman,
    turnover_stats,
)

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
