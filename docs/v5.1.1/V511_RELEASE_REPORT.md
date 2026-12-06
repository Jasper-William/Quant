# ALETHEIA V5.1.1 工程发布报告

结论 **PARTIAL**。代理、盘口、分段、双架构和已裁定的资金政策均已落码并经过自动化验证。用户将 MacBook 实测改为 15 分钟，实际完成 15 分 1.824 秒。1m 覆盖 92.86% 低于 95% 目标，15m 窗口因 UTC 边界而无完整评估格。办公室 Mac mini 实机待验收。

| 模块 | 交付与证据 |
| --- | --- |
| 版本与基线 | 最新远端基线 `fba0f9defe36020e1951cf85cf11289f07c0820b`。隔离本地 main 构建，版本 5.1.1。仅向既有 GitHub main 快进。精确发布 SHA 和文件清单见该报告所在提交。 |
| A1 | HTTPX 0.29.0 与 websockets 17.4 原生可配置代理；四产品 REST、公共和 business WS 冒烟通过。 |
| A2 | 旧端口通知、队列溢出、耦合重启与过短回放窗口均有证据。实测单一盘口连接、序列缺口 0。成交单独回退一次。 |
| 连续采集 | 298,328 帧，8 个有数据分段、7,490 个完整性回执。15 分钟实测、覆盖率和固定 PAPER 样本见设备报告。 |
| 兼容与测试 | macOS arm64、Rosetta x86_64 在同一 MacBook 上各通过 256 项。Terminal 浏览器、静态与依赖检查通过。CI 以本提交的实际页面为证。 |
| A3 | 单腿名义口径与 5.10 USDT 取整前下限由用户确认。仅新建版本化 PAPER 会话采用新政策，既有风控继续执行。 |
| A4/A5 | 周定投摘要订正为 NOT_REPRODUCED，保留原证据。README 使用真实 CI 徽章与单一版本元数据。 |
| 冻结与安全 | V5.0 正式账本的原 SHA-256 校验通过，正式前向 NOT_STARTED。V5.1 的研究配置、候选、Beta 和统计定义保留。 |

[Phase 0](V511_PHASE0_AUDIT.md) · [代理](V511_OKX_PROXY_DESIGN.md) · [盘口](V511_ORDERBOOK_LIFECYCLE.md) · [会话](V511_CAPTURE_SESSION.md) · [设备兼容](V511_DEVICE_COMPATIBILITY.md) · [资金政策](V511_CAPITAL_POLICY.md) · [勘误](V511_V50_BASELINE_ERRATA.md) · [测试](V511_TEST_PLAN.md) · [15 分钟实测](V511_DEVICE_TEST_REPORT.md) · [冻结与安全](V511_SCOPE_FREEZE.md) · [GitHub Actions](https://github.com/Jasper-William/Quant/actions)
