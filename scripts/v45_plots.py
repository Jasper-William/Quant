"""Render Project A's frozen outputs without rerunning any strategy."""
import argparse
from collections import defaultdict
import csv
from datetime import date
from decimal import Decimal
import json
from math import prod
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import PercentFormatter

ACTIVE = "DTS-001"
COLORS = {
    ACTIVE: "#146480",
    "BuyHold": "#916329",
    "ExposureMatched": "#5c4e90",
    "Cash": "#676f78",
}
ASSET_COLORS = {"BTC": "#146480", "ETH": "#916329"}


def read_csv(run, name):
    with (run / (name + ".csv")).open(newline="", encoding="utf8") as source:
        return list(csv.DictReader(source))


def complete_trips(trades):
    """Recover unlevered, full-lot DTS round trips from the closed ledger."""
    groups = defaultdict(list)
    entries = {}
    for row in trades:
        if row["strategy"] != ACTIVE:
            continue
        key = row["asset"], row["period"]
        amount, fee = Decimal(row["notional"]), Decimal(row["fee"])
        day = date.fromisoformat(row["execution_timestamp"][:10])
        if row["side"] == "BUY":
            if key in entries:
                raise ValueError("unexpected additional entry")
            entries[key] = amount + fee, day
        elif Decimal(row["quantity_after"]) == 0:
            principal, start = entries.pop(key)
            pnl = amount - fee - principal
            groups[key].append({"entry": str(start), "exit": str(day),
                                "return": float(pnl / principal), "pnl": float(pnl)})
    return groups


def write_attribution(run, panels, trips, assets):
    out = {}
    for asset, model in assets.items():
        out[asset] = {}
        for period in ("full", "holdout"):
            ordered = sorted(trips[asset, period], key=lambda row: row["pnl"], reverse=True)
            if not ordered:
                continue
            winners = sum(max(row["pnl"], 0) for row in ordered)
            pnl = sum(row["pnl"] for row in ordered)
            worst = min(ordered, key=lambda row: row["return"])
            marks = {row["date"]: float(row["drawdown"]) for row in panels[asset, period, ACTIVE]}
            annual = model["periods"][period]["DTS_annual"]
            out[asset][period] = {
                "complete_realized_pnl": pnl,
                "gross_winner_pnl": winners,
                "best_trade": ordered[0],
                "best_five_quote": sum(row["pnl"] for row in ordered[:5]),
                "best_share_of_realized_pnl": ordered[0]["pnl"] / pnl if pnl > 0 else None,
                "best_five_share_of_realized_pnl": sum(row["pnl"] for row in ordered[:5]) / pnl if pnl > 0 else None,
                "best_share_of_gross_winner_pnl": ordered[0]["pnl"] / winners if winners else None,
                "worst_trade": worst,
                "drawdown_change_entry_to_exit_observed": marks[worst["exit"]] - marks[worst["entry"]],
                "net_return_excluding_year_diagnostic": {
                    year: prod(1 + value for other, value in annual.items() if other != year) - 1
                    for year in annual
                },
            }
    with (run / "attribution.json").open("x", encoding="utf8") as output:
        json.dump(out, output, indent=2, allow_nan=False)


def draw(run):
    assets = json.loads((run / "metrics.json").read_text())["assets"]
    manifest = json.loads((run / "research_manifest.json").read_text())
    lines = defaultdict(list)
    for row in read_csv(run, "equity_curve"):
        lines[row["asset"], row["period"], row["strategy"]].append(row)
    trips = complete_trips(read_csv(run, "trades"))
    target = run / "figures"
    target.mkdir()
    full = manifest["splits"]["BTC"]["full"]
    sample = manifest["splits"]["BTC"]["holdout"]
    full_dates = f'{full["first"]} to {full["last"]}'
    sample_dates = f'{sample["first"]} to {sample["last"]}'
    base = "Binance Vision spot | simulated 10,000 USDT unless noted"

    def finish(fig, name, description):
        fig.text(.025, .015, base + "\n" + description, fontsize=8.5, color="#3b4550")
        fig.tight_layout(rect=(0, .085, 1, 1))
        fig.savefig(target / (name + ".png"), dpi=150)
        plt.close(fig)

    def style(ax, percent=False):
        if percent:
            ax.yaxis.set_major_formatter(PercentFormatter(1))
        ax.grid(axis="y", alpha=.22)
        ax.spines[["top", "right"]].set_visible(False)

    for asset in assets:
        fig, axes = plt.subplots(3, 1, figsize=(10.6, 8.3), sharex=True)
        for strategy, color in COLORS.items():
            rows = lines[asset, "full", strategy]
            dates = [date.fromisoformat(row["date"]) for row in rows]
            axes[0].plot(dates, [float(row["index"]) for row in rows], color=color,
                         linewidth=1.25, label=strategy)
            axes[1].plot(dates, [-float(row["drawdown"]) for row in rows], color=color, linewidth=1)
            if strategy == ACTIVE:
                axes[2].fill_between(dates, [float(row["exposure"]) for row in rows], color=color,
                                     linewidth=0, alpha=.52)
        for position, ax in enumerate(axes):
            ax.axvspan(date.fromisoformat(sample["first"]), dates[-1], color="#9dbcc5", alpha=.16)
            style(ax, percent=position > 0)
        axes[0].set_title(f"{asset} trend, benchmarks, drawdown and exposure", loc="left", fontweight="bold")
        axes[0].set_ylabel("Equity multiple (log)")
        axes[0].set_yscale("log")
        axes[0].legend(ncols=4, loc="upper left", fontsize=8)
        axes[1].set_ylabel("Drawdown")
        axes[2].set_ylabel("Market exposure")
        axes[2].set_ylim(0, 1.03)
        finish(fig, asset.lower() + "_equity_drawdown_exposure",
               f"{full_dates} | 30 bp round trip | full history | shaded: pseudo OOS | descriptive")

    fig, axes = plt.subplots(1, 2, figsize=(10.6, 4.1))
    for ax, period, title in zip(axes, ("full", "holdout"), ("Full sample", "Pseudo out of sample"), strict=True):
        for strategy, color in (("WeeklyDCA", "#916329"), ("DTS-001-MatchedFlows", "#146480"),
                                ("Cash-MatchedFlows", "#676f78")):
            rows = lines["BTC", period, strategy]
            ax.plot([date.fromisoformat(row["date"]) for row in rows], [float(row["index"]) for row in rows],
                    label=strategy, color=color, linewidth=1)
        ax.set(yscale="log", title=title, ylabel="TWR index (log)")
        ax.legend(fontsize=8)
        style(ax)
    finish(fig, "btc_matched_weekly_flows",
           f"{full_dates} | pseudo OOS: {sample_dates} | 30 bp round trip | 1 USDT flow per week, zero initial")

    fig, axes = plt.subplots(1, len(assets), figsize=(10.6, 4), sharey=True)
    for ax, (asset, details) in zip(axes, assets.items(), strict=True):
        annual = details["periods"]["full"]["DTS_annual"]
        ax.bar(annual.keys(), annual.values(), color=["#146480" if x >= 0 else "#b0483f" for x in annual.values()])
        ax.tick_params(axis="x", rotation=50)
        ax.set_title(f"{asset} annual net return", loc="left")
        ax.axhline(0, color="#676f78", linewidth=.65)
        style(ax, True)
    finish(fig, "annual_returns", f"{full_dates} | 30 bp round trip | descriptive | first and final years partial")

    fig, axes = plt.subplots(1, 2, figsize=(10.6, 4))
    for asset, color in ASSET_COLORS.items():
        costs = sorted((row for row in read_csv(run, "cost_sensitivity") if row["asset"] == asset),
                       key=lambda row: float(row["roundtrip_bps"]))
        params = [row for row in read_csv(run, "parameter_sensitivity") if row["asset"] == asset]
        for ax, rows, key in ((axes[0], costs, "roundtrip_bps"), (axes[1], params, "sma")):
            ax.plot([float(row[key]) for row in rows], [float(row["net_return"]) for row in rows],
                    marker="o", color=color, label=asset)
    axes[0].set(xlabel="Round trip (bp)", title="Execution friction and net return")
    axes[1].set(xlabel="SMA lookback (sessions)", title="Frozen parameter diagnostics")
    for ax in axes:
        ax.axhline(0, color="#676f78", linewidth=.65)
        ax.legend()
        style(ax, True)
    finish(fig, "cost_and_parameters",
           f"{sample_dates} | pseudo OOS | main cost 30 bp | zero cost and alternate SMA are diagnostic")

    fig, axes = plt.subplots(2, len(assets), figsize=(10.6, 6.7))
    bootstrap = read_csv(run, "bootstrap_distribution")
    for number, asset in enumerate(assets):
        distributions = [float(row["resampled_daily_excess"]) for row in bootstrap if row["asset"] == asset]
        stat = assets[asset]["costs"]["main"]["bootstrap"]
        counts = [row["return"] for row in trips[asset, "holdout"]]
        axes[0, number].hist(counts, bins=12, color=ASSET_COLORS[asset], alpha=.85)
        axes[0, number].set(title=f"{asset} complete net round trips", xlabel="Per-trip net return", ylabel="Trades")
        axes[0, number].xaxis.set_major_formatter(PercentFormatter(1))
        axes[1, number].hist([x * 10000 for x in distributions], bins=45, color=ASSET_COLORS[asset], alpha=.85)
        for key in ("ci_low", "mean", "ci_high"):
            axes[1, number].axvline(stat[key] * 10000, color="#171b20", linestyle="--", linewidth=1)
        axes[1, number].set(title=f"{asset} paired block bootstrap", xlabel="Resampled mean daily excess (bp)",
                            ylabel="Resamples")
        for ax in axes[:, number]:
            ax.axvline(0, color="#a32e29", linewidth=1)
            style(ax)
    finish(fig, "trade_and_bootstrap_distributions",
           f"{sample_dates} | 30 bp round trip | pseudo OOS | 10,000 paired samples, blocks of 30")

    fig, axes = plt.subplots(2, 1, figsize=(10.6, 6.3))
    for ax, asset in zip(axes, assets, strict=True):
        rows = [row for row in read_csv(run, "walk_forward_results") if row["asset"] == asset]
        values = [float(row["net_return"]) for row in rows]
        ax.bar([row["start"] for row in rows], values, color=["#146480" if x >= 0 else "#b0483f" for x in values])
        ax.set_title(f"{asset} walk-forward net return by window start", loc="left")
        ax.axhline(0, color="#676f78", linewidth=.65)
        style(ax, True)
    finish(fig, "walk_forward", f"{full_dates} input | 30 bp round trip | 36/12/12 months | rolling pseudo OOS")

    fig, ax = plt.subplots(figsize=(10.6, 3.8))
    for asset, color in ASSET_COLORS.items():
        rows = [row for row in read_csv(run, "capital_feasibility") if row["asset"] == asset]
        ax.plot([int(row["capital_cny"]) for row in rows],
                [float(row["theoretical_annual_cny_constant_fx"]) for row in rows],
                color=color, marker="o", label=asset)
    ax.axhline(0, color="#676f78", linewidth=.65)
    ax.set(xscale="log", title="Small capital illustration | constrained execution blocked",
           xlabel="Initial capital (CNY, log scale)", ylabel="Annualized theoretical P&L (CNY)")
    ax.legend()
    style(ax)
    finish(fig, "capital_scale", f"{sample_dates} | 30 bp round trip | pseudo OOS | constant FX and scalable fills")

    fig, ax = plt.subplots(figsize=(10.6, 2.2))
    ax.axis("off")
    ax.text(.02, .62, "GOLD | BLOCKED", fontsize=17, fontweight="bold", color="#323b46")
    ax.text(.02, .32, "Verified, contiguous tradable data and an exchange calendar were unavailable.", fontsize=11)
    finish(fig, "gold_data_blocked", "No sample dates, simulated capital results, or market curves available for GOLD.")
    write_attribution(run, lines, trips, assets)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    draw(parser.parse_args().run)
