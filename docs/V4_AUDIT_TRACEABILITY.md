# V4 审计追踪

原始 21 项问题、8 项 P0 门禁与 7 条交易台要求均为 `EVIDENCE_MISSING`。可访问的工程附件、当前 Git 源码和既有报告仅提供转述与旧验收快照。以下为本项目自建的 PROVISIONAL 编号。[旧实验限制](RESEARCH_QUANT_REPORT.md)

| 编号 | 层级 | 证据及验收 | 状态 |
| --- | --- | --- | --- |
| PROVISIONAL-01 | B 资金 | 附件转述 ¥100 阈值。后端账本、预览及升级挂单拒绝覆盖。裁定逻辑等原文 | 锁定 PASS，原裁定 BLOCKED |
| PROVISIONAL-02 | B 账本 | V4.1 历史以原事件模型对账，V4.2 新流水标号。并发预留、恢复、部分成交测试 | 隔离 PASS |
| PROVISIONAL-03 | B 合约 | OKX 标记价、结算费率、张数档位、逐仓手算。账户费率、版本有效性与真实强平拆解仍待证据 | PARTIAL |
| PROVISIONAL-04 | C 成本 | 往返成本、各项预算及隔离预检。20x 费用占亏损的流水不存在于当前证据 | 工程 PASS，旧案 NOT_REPRODUCIBLE |
| PROVISIONAL-05 | C 风险 | 起始净值双侧熔断、峰值回撤、50x/100x 压力门禁。79% 分母和数据待证实 | 工程 PASS，旧案 NOT_REPRODUCIBLE |
| PROVISIONAL-06 | A 策略 | 固定事件型与状态型入口 ID，因果与重复信号用例。A/B/C 原始快照与完整流水缺失 | 工程 PASS，净优势 BLOCKED |
| PROVISIONAL-07 | D 数据 | 数据依赖表、历史覆盖、时点、许可和长历史 | PARTIAL，10 份真实档案已核验，严格时点与真实执行不足 |
| PROVISIONAL-08 | E 交接 | PR #1–#8 为既有堆叠；main 正式集成需授权。设备备份及恢复证据待 Mac mini | MERGE_BLOCKED / DEFERRED_MAC_VALIDATION |

## 8 项 P0 原始门禁

工程附件能交叉标识四个主题，仍缺原始编号及全文。¥100 原裁定与精确验收、main 正式集成、原生永续价与资金费和真实档位、日内方向裁定分别跟踪。其余四项未知。原始验收通过数未知。

## 7 条原始交易台要求

从附件可知默认 Paper 且开启成本、常驻成本与盈亏平衡及强平距离、净值连续、显示空仓原因、冻结会话与生成回执共五个主题。其余两条未知。等待原始要求和用户发布授权。

已核对 [V4.3 真实归档](V4.3_DATA_REPORT.md) 与 [V4.4 预登记结果](V4.4_STRATEGY_VALIDATION_REPORT.md)。交易台仍为 BLOCKED。
