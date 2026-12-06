# V5.1.1 冻结边界

V5.1.1 只处理设备兼容、公共行情摄取及回放准备、已裁定的 PAPER 资金政策和文档问题。因子、Beta 模型、标签、研究日历和统计方法沿用 V5.1。V5.0 冻结预注册配置和正式账本以原证据验证，正式前向 `NOT_STARTED`。旧历史研究资料保留。设备采集为工程测试，未激活任何正式研究窗口。

| 门禁 | 值 |
| --- | --- |
| LIVE_TRADING_ENABLED | false |
| REAL_ORDER_ENDPOINTS_ENABLED | false |
| PRIVATE_ACCOUNT_API_ENABLED | false |
| WITHDRAWAL_ENABLED | false |
| MARGIN_ENABLED | false |
| AUTOMATIC_LEVERAGE_ENABLED | false |
| PRODUCTION_DEPLOYMENT_ENABLED | false |

真实设备测试使用显式的前台时限和公共白名单。无账户鉴权、真实交易请求、自动部署或计划任务。设备报告和原始行情归本机，Git 只同步工程与脱敏文档。
