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

## Muse 十二项逐条对照

| 序号 | 审计状态 | 核实结果 |
| --- | --- | --- |
| 1 | PARTIALLY_VERIFIED | V4.4 严格可见样本为零，无法按要求确认短周期方向优势。八场与两轮的原始实验账本、配置和净期望 UNVERIFIED。 |
| 2 | PARTIALLY_VERIFIED | V4.4 锁定测试已通过。缺乏方法可以从旧记录量化代码、因子数量和界面的相对瓶颈程度。 |
| 3 | VERIFIED | 已检查的旧风控门禁和研究报告未建立可交易的统计优势。曾运行的不同估算口径不能合并作严格证据。 |
| 4 | PARTIALLY_VERIFIED | 18 个同源价量因子及旧实验存在，无法由此穷尽整个价量因子空间。 |
| 5 | VERIFIED | 旧 Funding 冻结研究未验证方向有效性。严格时间可见样本缺失，进一步归因 UNVERIFIED。 |
| 6 | PARTIALLY_VERIFIED | OI 原始档案局部存在，严格时点历史 BLOCKED。链上已完成实验缺少证据，两者对本次回放为 NOT_APPLICABLE。 |
| 7 | PARTIALLY_VERIFIED | V4 已试验过 BTC 日线趋势。历史跨市场、跨时间尺度的普适性未由旧仓库独立验证。 |
| 8 | UNVERIFIED | 交易越少通常扣款越少的条件性关系可以复算，历史低换手对该本金具有经济优势缺乏成交证据。 |
| 9 | UNVERIFIED | 定投 +23.2% 及唯一正收益的口径和范围无法核实。旧 BTC 全窗口报告有其他策略的毛/净正收益记录，和“唯一”的说法需要原始试验边界才能比较。 |
| 10 | VERIFIED | 杠杆约束存在并可测试。旧记录未给出杠杆产生独立 Alpha 的证据。 |
| 11 | PARTIALLY_VERIFIED | ¥200–¥500 作为附件限定的情景档位，账户真实余额未经核实。 |
| 12 | VERIFIED | 旧冻结和验证回执可查。完整 Project A 的旧预注册不存在于已审基线，本次新建。 |

旧策略可交易准入为 FAILED。黄金覆盖、时点数据和相同条件复算受缺失证据约束，保持各自 BLOCKED。
