# V4.5 复现手册

固定研究协议提交为 `67ae9e1`，复验运行 `20261205T134125Z-c8ea045c` 的源码提交为 `e5000eef43add1b003ef837dfb4b4a0394192a83`。正式运行会记录实际干净 HEAD、协议、数据清单与时间切分哈希。使用最终交付源码也可复算，研究代码与正式复验一致，输出 run_id 和源码 HEAD 会更新。源码和报告位于 Git，原始行情、标准化文件、输出数据和图位于独立本机 `.runtime/v4_5`。

## 验证已有快照并复算

从独立、干净的 Git 工作树运行，迁移时只提供该研究所需文件及核验来源。计划、数据清单与快照任一校验失败均中止，原运行保留。

```sh
uv sync --locked --python 3.12.16
env -u FRED_API_KEY -u DOROTHY_API_TOKEN -u DOROTHY_TERMINAL_PASSWORD .venv/bin/pytest -q -ra
cmp docs/v4.5/V45_DATA_MANIFEST.json .runtime/v4_5/daily/manifest.json
shasum -a 256 docs/v4.5/V45_DATA_MANIFEST.json docs/v4.5/frozen_windows.json
PYTHONPATH=src .venv/bin/python -m dorothy.research.v4_5.run run \
  .runtime/v4_5/daily docs/v4.5/frozen_windows.json .runtime/v4_5/runs
```

运行目录包含规范所需 `metrics.json`、`trades.csv`、`equity_curve.csv`、`daily_returns.csv`、`benchmark_returns.csv`、`cost_sensitivity.csv`、`walk_forward_results.csv`、`parameter_sensitivity.csv`、`capital_feasibility.csv`、`research_manifest.json`、`test_results.json` 和 `decision.json`。额外保存 `primary_frozen.json`、`bootstrap_distribution.csv`、`attribution.json`、pytest JUnit 和图表。新复算使用唯一 ID。测试汇总需要对应这次复算的 JUnit 证据。

静态出图使用隔离 Python 3.13.5、Matplotlib 3.11.2，只读取已写出的结果。将 `RUN_DIRECTORY` 设为上一步返回的新目录。

```sh
uv run --isolated --no-project --python 3.13.5 --with 'matplotlib==3.11.2' \
  python scripts/v45_plots.py "$RUN_DIRECTORY"
```

图表目录有 BTC/ETH 固定本金净值、回撤与暴露，等资金流 BTC 基准，所有年度，成本/参数敏感性，交易与 Bootstrap 分布，滚动表现，资本比例及黄金阻塞图。

## 用固定原始资料重新标准化

```sh
PYTHONPATH=src .venv/bin/python -m dorothy.research.v4_5.run freeze-data \
  .runtime/v4_5/official .runtime/v4_5/daily-verified
cmp .runtime/v4_5/daily-verified/manifest.json docs/v4.5/V45_DATA_MANIFEST.json
PYTHONPATH=src .venv/bin/python -m dorothy.research.v4_5.run freeze-windows \
  .runtime/v4_5/daily-verified .runtime/v4_5/windows-verified.json
cmp .runtime/v4_5/windows-verified.json docs/v4.5/frozen_windows.json
```

如果已没有原始快照，公开源可按冻结 UTC 截止日期重新抓取。新抓取时间与历史修订会影响哈希和清单。记录为新数据版，先对账再复验，不覆盖原始证据。

```sh
PYTHONPATH=src .venv/bin/python -m dorothy.research.v4_5.capture \
  .runtime/v4_5/official-new --cutoff 2026-12-05T00:00:00+00:00
```

黄金需要来源及许可、具体工具、真实交易日历、原始文件和 SHA256 证据。OKX 小额执行需要带生效时间的最小订单与精度、实际适用费率、FX 及价差来源。对应真实数据复验尚无通过记录。
