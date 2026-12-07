# 实施进度

## 2026-12-07 V5.1.2 Mac mini 工程验收

Mac mini 原生 arm64 的锁定环境和 OKX 公共接口探测通过。实测发现设备唤醒后有帧进入已过 UTC 截止的会话，独立分支补上截止门禁并在隔离测试验证。原始采集保留在本地，正式策略实验须等待数据准入与设备证据补齐。

Phase 0：已检测硬件、权限、端口、电源与网络，已生成环境报告。
Phase 1/2/4/5：基础功能已运行验证；Phase 3：真实BTC已验收，黄金及FRED有明确阻塞；Phase 6：已执行测试与文档交付。整体按下述BLOCKED事项保留未完成状态。以实际执行的验证更新状态，不把适配器实现等同于真实数据验收。

实施顺序：本地环境与 CLI → 事务元数据/Parquet → 三类数据源 → 监控/备份/调度 → 认证 API → 自动化及真实样本验收。

Phase 1：CLI init/doctor/--help 与 compileall 实际运行；依赖环境建立。测试发现缺失 pytz，已补充。

Phase 2：完成 SQLite、Bronze 和按日 Parquet；DuckDB 强制 UTC；22 项测试通过，其中包含写入中断与恢复校验。

Phase 3：BTC 真实归档及黄金单日 Bid/Ask 样本已入库；首次回填检测到2023-03-24少一根小时柱，未补造。FRED 缺少 Key、黄金自动获取缺少供应商许可，均 BLOCKED。

Phase 4：已创建并校验 launchd plist；本地 API LaunchAgent 成功加载，备份创建/校验成功，恢复及源文件隔离测试通过。调度服务待五年回填结束后加载。当前27项自动化测试通过。

Phase 5：launchd API 的真实HTTP测试完成：health=200、未认证行情=401、认证BTC日内查询24行、黄金最新Bid1行、system/status报告RUNNING。未开放公网。

历史验收：2021-12-03至2026-12-02 BTC日线1826条、小时线43823条（应有43824，2023-03-24官方缺1根，实际强制补录后仍23根，保留PARTIAL）。单日BTC分钟线1440条；黄金同一原始样本离线生成日线2条、小时48条、分钟2880条（均含Bid/Ask）。重复采集已完成日返回SKIPPED。

后台：API与scheduler两个LaunchAgent已注册；API异常终止后约3秒恢复；调度开始执行行情增量、宏观权限检查、完整性与备份。31项自动化测试通过，1条上游弃用警告。

最终完整性：3657个分区，仅1个已确认源缺口；备份4403文件验证、恢复后真实查询24根成功。密钥及运行文件排除检查通过。测试详情与未完成验收见 TEST_REPORT.md。

最终服务复测：修复launchd异步卸载竞态，完整重启后认证API与调度心跳再次验证通过；后台保持运行。

## 2026-12-03 FRED后续验收

用户提供密钥后，已保存至权限600的.env且未进入Git。首次发现既有代理TLS故障及全历史版本日期超过FRED JSON的2000上限；改为FRED独立直连并限定五年版本范围后，六序列7300条版本记录真实入库。重复采集后行数不变、主键无重复，版本与原始引用复核通过。FRED权限阻塞解除；精确发布时间、宏观API查询与常规覆盖审计尚待实现。33项自动化测试通过。

## 2026-12-04 GitHub同步准备

- 本地起点：main / 7a7398e，共8个提交，未配置remote；README.md与docs/TEST_REPORT.md处于用户删除状态。
- 已通过GitHub连接器确认Jasper-William/Quant为Private且有push权限。远程main为a416a15cdaf9817912e3e044462ebd9fd1857c30，不包含在本地历史，禁止直接覆盖。
- 本机Git无可用HTTPS凭据，也未发现可用SSH agent身份；连接器授权不能自动作为本机Git凭据。
- 本地全部对象审计与33项自动化测试通过；新增工程规范及文档，强化ignore。README按用户任务重新编写，保留docs/TEST_REPORT.md删除状态，不修改业务实现或运行配置。
- 状态：BLOCKED，未推送、未合并、未重写历史。待明确授权历史整合及完成本机认证后再复审。

## 2026-12-04 GitHub Integration Recovery

用户完成本机认证并明确授权保留双方历史的合并。已fetch远程main，确认远程4个提交、本地9个提交、无共同祖先；使用普通双父merge连接两条历史，未改写原提交。README的add/add冲突合并保留远程规划及本地操作和安全说明。

本次为版本管理任务，不开发业务功能、不改运行配置、不停止服务。主工作区docs/GITHUB_SYNC_REPORT.md和docs/TEST_REPORT.md的已有删除不纳入合并提交，继续保留用户状态。此前BLOCKED记录为历史情况；本次详细审计与测试结果见GITHUB_INTEGRATION_RECOVERY.md。最终远程一致性在推送后核对，交付以实际远程main SHA为准。

## 2026-12-04 Factor Engine V1.0

开发分支为 `codex/factor-engine-v1`，基于 `74ac0e4`。增加 18 个因子、可配置注册表、Gold 版本快照和 6 个 CLI 子命令。两种频率均完成真实数据完整重算，小时线保留原始缺口。BTC/USDT 动量实验记录全部 24 个组合，6 小时动量与未来 1 小时收益的样本外 Rank IC 为 −0.0461，Holm 校正 p 为 0.000721。分组结果尚不足以支持可交易收益。

全套测试 45 项通过，包括原有 33 项，保留 1 条既有弃用警告。真实运行仅发布本机 Gold 结果，PR 候选文件限于代码、无密钥配置、测试和文档。见[研究报告](FACTOR_RESEARCH_REPORT.md)及[测试报告](FACTOR_TEST_REPORT.md)。

## 2026-12-04 V1.1 工程强化

完成合约历史适配、FRED 点时安全规则、配置冲突检测、最近行情修复及研究预注册。Mac mini 已完成 Vision 真实样本和同盘隔离恢复，REST、独立目标恢复及整机重启仍受阻。基线 45 项，本次隔离回归 72 项全部通过。详见 [集中验收报告](V1.1_HARDENING_REPORT.md)。

## V1.1.1

核心补丁基于 PR #2。合约严格查询依赖本机可证实的接收时点，历史 OI 时标保留待核实。

## V1.2

已实现黄金合规人工导入、本地查询和版本追溯。黄金数据覆盖仍限定为已有样本，自动采集待授权。

## V2.0 Terminal

八页经真实隔离副本和本机浏览器验证。源码、临时认证和生产数据隔离。96 项本机测试通过。见 [集中验收](V2.0_RELEASE_REPORT.md)。

## V3.0 Research

资金费率首轮协议固定为日线、月度归档均值及 1/5/20 个预测期。旧历史作为探索研究，严格时点样本依赖实际接收证明。

Funding 冻结了 60 个月包和 1,826 根现货日线。严格时点无可配对样本，20 日历史估算 Rank IC −0.056，Holm p 0.842。104 项测试通过。

## V4.0 Quant

已完成五个固定策略、两时段实盘外回放对账及隔离公开报价模拟。115 项本地测试通过。验收和阻塞见 [集中报告](RESEARCH_QUANT_REPORT.md)。

## V4.1 Micro Quant

从 V4 PR #7 的验收分支继续。共享资金与逐仓模拟、时间约束、SQLite 事件恢复、组合分配和本机 Terminal 已实现隔离工程验证。真实多资产研究数据和 Mac mini 验收见 [集中报告](MICRO_QUANT_REPORT.md) 与 [设备交接](DEVICE_HANDOFF.md)。

## V4.2 Quant Hardening

完成后端资金锁、逐仓单位及风险和费用预检加固。OKX 公开数据与离线 Demo 分开。历史规格和原始 Muse 证据见 [阶段报告](V4.2_HARDENING_REPORT.md)。

## V4.3 Data Expansion

小范围公开样本完成原生解析，增加时点、市场状态、不可变快照和只读覆盖。长历史及严格合约研究依赖继续显式标记。 [实测](V4.3_DATA_REPORT.md)

## V4.4 Strategy Validation

增加不可变回执、已见窗口限制与点时诊断，保留零信号与失败场次。真实日内成交和独立净优势的前提待补。 [研究报告](V4.4_STRATEGY_VALIDATION_REPORT.md)

## 2026-12-05 V4.5 Project A

离线正式复验完成 BTC、ETH 的冻结日线实验与报告，179 项回归通过。BTC 伪样本外未达到 24 自然月，净收益为负，相对 B3 的 95% 区间跨零，判定 INCONCLUSIVE。黄金与带真实约束的小额本金实验受数据阻塞。实盘保持关闭。[交付报告](v4.5/V45_FINAL_REPORT.md)

## 2026-12-05 GitHub 历史整合

以通过同 SHA CI 的 main 作为工程和设备接续基线。合并保留 V4 远端 README 两个原始提交与 V4.5 已有提交。研究判定继续为 INCONCLUSIVE，交易台 BLOCKED，实盘禁用。既有研究运行记录对应各自的冻结代码版本。

## V5.0 Evidence Engine

只读 Terminal、隔离前向回放和账本恢复已验证。既有 DTS-001 历史结论仍为 INCONCLUSIVE，新增正式前向为 NOT_STARTED。Mac mini 仍待验收。[交付](v5.0/V50_RELEASE_REPORT.md)

## V5.1 Short-Horizon Alpha/Beta

独立的数据捕获、分层回执、四周期聚合、候选特征、Beta、统计、模拟执行及只读 Terminal 已纳入工程。笔记本公共连接验证阻塞，确认性研究仍缺数据。详见 [V5.1 工程报告](v5.1/V51_RELEASE_REPORT.md)。

## V5.1.1 工程修复

按阶段核实了公开代理、盘口异常、连续会话、双架构依赖、资金政策与 V5.0 摘要勘误。真实设备数据质量和远端验收以 [V5.1.1 报告](v5.1.1/V511_RELEASE_REPORT.md) 为准。
