# 实施进度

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
