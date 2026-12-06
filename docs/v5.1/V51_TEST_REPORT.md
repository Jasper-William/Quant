# V5.1 测试与安全验收

| 项目 | 结果 |
| --- | --- |
| 隔离基线 | 205 通过，0 失败，0 跳过。 |
| 全量 pytest | 231 通过，0 失败，0 跳过。包括 26 项新增短周期测试。有一条 Starlette TestClient 弃用提示。 |
| Python 与 Node | Python compileall、Terminal JS 与浏览器脚本语法检查通过。 |
| 本机浏览器 | 旧页面及 V5.1 页面通过。覆盖登录、周期切换、初始空状态、证据异常、注销、API 保护。 |
| 测试数据复现 | 固定合成输入可复算 bar、因子、低风险执行、回归、UTC 样本与统计。空 Gold 与无样本报告可重复生成同一哈希。 |
| 依赖安全审计 | 锁定环境审核 30 个包，未报告已知漏洞或异常项目状态。 |
| V5.0 冻结证据 | 本机既有正式账本与既有 SHA-256 对照通过。 |
| 真实接口 | 四产品 REST 连接失败，WS 收到 0 订阅/行情帧。原失败尝试的 4 批记录通过一致性校验，隔离试运行目录约 52 KiB。 |
| Mac mini | DEFERRED_MAC_VALIDATION。 |
| GitHub CI | 主分支公开检查以 [工作流记录](https://github.com/Jasper-William/Quant/actions) 为准。 |

完整目标及仍阻塞的研究和数据结论见[工程报告](V51_RELEASE_REPORT.md)。
