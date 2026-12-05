# V4.5 现有系统与历史证据审计

审计基线为 `00c9c2729fabfb5b99c6d0a6d828fefe215a3d93`，对应 [PR #11](https://github.com/Jasper-William/Quant/pull/11) 及同 SHA 的 [CI](https://github.com/Jasper-William/Quant/actions/runs/47519007034)。默认分支 `main` 为 `74ac0e4`。原 V4.4 工作区干净，V4.5 独立开发。使用锁定 Python 3.12.16、uv 0.13.12，基线实跑 169 通过。规范 SHA256 为 `9e9f16d29d238e4dce8b5ab0d17e572967ef274f177aac92ff4ba9bb406b082e`。

| 项目 | 文件位置 | 历史结论 | 复现与状态 | V4.5 用法 |
| --- | --- | --- | --- | --- |
| 八场模拟、两轮大样本、3 小时净期望 | [旧研究](../RESEARCH_QUANT_REPORT.md)、[门禁](../TRADING_DESK_GATE_REVIEW.md) | V4.4 严格时点样本为零。附件转述的原始成交、配置和统计不在已查基线 | 旧仓库结论 VERIFIED，Muse 原始实验 UNVERIFIED | 保留历史失败，禁作本次日线证据 |
| 价量因子消耗 | [因子报告](../FACTOR_RESEARCH_REPORT.md) | 有 18 个同源因子。弱 6h ROC 结果曾被查看，不能外推为净优势或证明全部价量空间耗尽 | PARTIALLY_VERIFIED | 冻结因子集 |
| Funding 方向 | [V3/V4 报告](../RESEARCH_QUANT_REPORT.md)、[V4.4](../V4.4_STRATEGY_VALIDATION_REPORT.md) | 已冻结局部研究未给出可验证净优势。严格重建样本为零，估算结果另列 | VERIFIED 为限制，广义结论 UNVERIFIED | 本轮不开展 |
| OI 与链上 | [数据矩阵](../DATA_READINESS_MATRIX.md) | V4.3 有 BTC OI 档案 288 条，严格历史可见仍缺。无合规链上实验 | PARTIALLY_VERIFIED | NOT_APPLICABLE |
| 日线趋势与低换手 | [V4 报告](../RESEARCH_QUANT_REPORT.md) | 五种日线 V4 策略曾看过 BTC 历史。主回放持有与趋势存在收益，末段及成本结果不稳定 | PARTIALLY_VERIFIED，DTS-001 尚未检验 | 只比较冻结的 SMA200 和被动基准 |
| BTC 周定投 +23.2% / 五年 | Git 历史及源码、既有研究报告 | 未见历史定投实现、资金流、费率、起止日期或净值 | UNVERIFIED | 使用独立预注册 B2 与等资金流对照 |
| 本金与杠杆 | [加固报告](../V4.2_HARDENING_REPORT.md) | 既有模拟隔离与杠杆限制通过。实际账户金额为附件描述 | PARTIALLY_VERIFIED | 仅独立模拟，经济可行性分开 |
| 数据线索 | [V4.3](../V4.3_DATA_REPORT.md) | 本机有 10 个隔离快照。BTC 首日、近期 BTC/ETH 样本。旧 BTC 研究长段和共同名义数据已看过，黄金已知单日证据 | VERIFIED 覆盖碎片，完整来源 BLOCKED | 同场所现货单序列，保守污染标记 |
| 工程与安全 | `quant/simulation.py`、`cost.py`、`point_in_time.py`、`okx.py` | V4 Book 严格晚于可见时刻，默认会使重合日界下单晚一日。复用记账与成本，新增明确区分先收盘、后开盘事件的日线研究调度。现有实盘未开放 | VERIFIED | 不改旧时序，不连接账号及生产服务 |
| 研究流程 | [V3 登记](../RESEARCH_QUANT_REPORT.md) 与 V4.4 回执 | 有冻结证据和探索性登记，无可核验的更早 Project A 预注册 | VERIFIED | Phase 1 冻结新协议 |
