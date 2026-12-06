# V5.0 基线审计

仓库基线为 `bdc426d762bd53fcfc06aa931fd12d3a3279c66e`。同 SHA 的历史 CI 第 2 次通过，GitHub 初查仅有 main。独立工作树以 Python 3.12.16、uv 0.13.12 的现有锁安装。基线复跑 179 项通过，1 项 Starlette 上游弃用警告。锁 SHA256 为 `9f92c003919af8590dc9571f16092c60afb3f63c3f0cc852a798ec03253d666c`。[历史 CI](https://github.com/Jasper-William/Quant/actions/runs/47532140578)

V4.5 原工程为 PARTIALLY_COMPLETED，研究 INCONCLUSIVE，跨市场 PARTIAL_NO_GOLD，小额 EXECUTION_FEASIBILITY_BLOCKED。BTC 的旧伪样本外 680 日，30 bp 往返净收益 −23.98%，对 B3 +0.61 bp/日，区间 [−8.31,+9.25] bp/日，10 笔完整往返及 22 个主区块。历史窗口、BTC 定投不同资金流和 ETH 探索结果均保留原身份。BTC 五年周定投 +23.2% 的审计状态为 `NOT_REPRODUCED`。Muse 原始多场材料未验证。[V5.1.1 勘误及依据](../v5.1.1/V511_V50_BASELINE_ERRATA.md) 历史 Funding 严格样本与 OI 已有归档覆盖不能替代严格可见证据。[前版历史证据](../v4.5/V45_EXISTING_SYSTEM_AUDIT.md) · [研究判定](../v4.5/V45_RESEARCH_DECISION.md)

复用 V4.5 SMA、成本、Book、DCA 与收益统计，以及既有时点约束、Supervisor、Terminal 和认证。不会迁移正在使用的 Micro 账本。恢复在隔离副本执行。
