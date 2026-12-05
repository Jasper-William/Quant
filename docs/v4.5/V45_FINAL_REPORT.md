# DOROTHY V4.5 Project A 最终报告

## A. 执行摘要

工程完成了可用数据范围内的实现、真实 BTC/ETH 样本回放、审计和测试，完整程序状态为 `PARTIALLY_COMPLETED`。主检验 `INCONCLUSIVE`，BTC 固定伪样本外按 30 bp 往返成本后亏损 23.98%，平均完整交易净收益 -2.33%，相对 B3 日均净超额 +0.61 bp，95% CI [−8.31, +9.25] bp/日。现有证据不支持正净期望或可持续被动超额。ETH 同期净亏 8.95%，黄金缺数据。小额可执行性受阻。Project A 不准入下一阶段。

## B. 历史证据

[V4.5 现有系统审计](V45_EXISTING_SYSTEM_AUDIT.md) 逐条核实 Muse 的十二项输入。短周期和 Funding 尚未建立严格可证优势，已有局部日线研究和 OI 档案，不能外推更广泛结论。历史八场、两轮和 BTC 定投五年 +23.2% 的原始可复算证据缺失。现有公开档案的查阅已纳入样本污染审计。

## C. 核心结果

时间为 2017-08-17 至 2026-12-04。两市场固定历史伪样本外为 2025-01-24 至 2026-12-04，680 日低于 24 自然月。BTC 完整交易 10 笔、有效区块 22，达到相应最低门槛。BTC 最大回撤 31.15%，通过 35% 暂定门槛。ETH 最大回撤 42.07%，两个市场零成本路径亦为负。黄金无可用实验结果。[完整指标](V45_BACKTEST_RESULTS.md) · [样本外](V45_OOS_VALIDATION.md) · [统计](V45_STATISTICAL_VALIDATION.md) · [成本](V45_COST_ANALYSIS.md) · [数据质量](V45_DATA_QUALITY_REPORT.md)

## D. 基准

固定本金 BTC 的持有、B3 和现金伪样本外净收益分别为 −56.28%、−24.11%、0%。相同每周资金流的定投 TWR −56.01%、DTS TWR −23.30%、现金 TWR 0%。全历史等资金流组中，定投 TWR 较高，DTS XIRR 较高。完整资金流、终值、成本和风险指标按各自口径独立发布。[基准报告](V45_BENCHMARK_ANALYSIS.md)

## E. 本金

¥200、¥300、¥500 的 BTC 比例口径年化约为 −¥27.37、−¥41.06、−¥68.43，ETH 约为 −¥9.82、−¥14.73、−¥24.55。全部七档实际约束实验为 `EXECUTION_FEASIBILITY_BLOCKED`。[本金报告](V45_CAPITAL_FEASIBILITY.md)

## F. 工程与复现

新增独立研究包、冻结配置、数据哈希清单、报告、绘图脚本和自动化测试，复用现有账本、成本、原生数据标准化与统计校正。179 项测试通过。复验 `20261205T134125Z-c8ea045c` 和初次正式运行有独立 ID，保留全部结果。正式复验的代码 SHA 是 `e5000eef43add1b003ef837dfb4b4a0394192a83`。版本保持本地提交。GitHub Actions 未运行 V4.5。[测试](V45_TEST_REPORT.md) · [复现](V45_REPRODUCIBILITY.md) · [变更记录](V45_CHANGELOG.md) · [设备交接](../DEVICE_HANDOFF.md)

## G. 独立红队

没有发现同日收盘信号提前成交或研究模块进入实盘路径。主要限制是已见数据、同日界执行近似、真实摩擦缺失、收益集中、单场所样本与低样本功效。BTC、ETH 各 6 个滚动窗口，其中各 2 个为负，最后一窗均亏损。真实盘口、成本与未见观察未验证。[十项红队复核](V45_RISK_AUDIT.md) · [滚动](V45_WALK_FORWARD_REPORT.md) · [鲁棒性](V45_ROBUSTNESS_REPORT.md)

## H. 最终判定

```text
ENGINEERING_STATUS: PARTIALLY_COMPLETED
RESEARCH_VERDICT: INCONCLUSIVE
ROBUSTNESS_STATUS: PARTIAL_NO_GOLD
CAPITAL_FEASIBILITY: EXECUTION_FEASIBILITY_BLOCKED
LIVE_TRADING_STATUS: DISABLED
NEXT_RESEARCH_RECOMMENDATION: 不准入。保留证据，等待真正独立且满足预注册长度的研究样本。
```

[研究判定与限制](V45_RESEARCH_DECISION.md) · [冻结范围](V45_SCOPE_FREEZE.md) · [预注册](V45_PROJECT_A_PREREGISTRATION.md) · [策略规格](V45_STRATEGY_SPECIFICATION.md) · [数据清单](V45_DATA_MANIFEST.json)
