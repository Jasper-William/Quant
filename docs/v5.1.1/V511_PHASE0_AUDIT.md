# Phase 0 审计

2026-12-06 北京时间。设备日志基线、GitHub API 及实际 Git fetch 的唯一远端分支 main 均为 `fba0f9defe36020e1951cf85cf11289f07c0820b`。使用独立克隆的本地 main，原 V5.0/V5.1 工作区和实测数据仓原样保留。开发工作树初始洁净。忽略规则覆盖运行目录、环境、数据、密钥与本机 TOML。既有 Linux CI 基线成功，隔离复测 231 项通过。

| 项目 | 现场与代码交叉核对 |
| --- | --- |
| 设备 | MacBook Air，Mac14,2，macOS 27.2，arm64，8 核，8 GiB 内存，约 45 GiB 余量。使用隔离 Python 3.12.16、uv 0.13.12、Apple Git 2.54.0。日志中的 uv 0.13.13 为另一轮工具版本。 |
| 网络 | 本机存在已启用 loopback HTTP/HTTPS/SOCKS 代理。脱敏公共时间探测，curl 接收 200、TLS 校验结果 0，使用锁定 Python 也收到 200。往返 443 ms、中点估计服务器时钟领先 154 ms，估计含网络非对称误差。 |
| Mac mini | MAC_MINI_HARDWARE_NOT_VERIFIED。架构、实际证书链、代理和运行条件须独立检测。 |
| A1 | `PublicOKX.get` 使用 HTTPX 0.29.0，只允许公共白名单，但固定不读代理。`feed.connect` 锁定 websockets 17.4 且抑制代理。库的正式 `proxy` 参数均存在。 |
| A2 | 实测 store7/8 的 8 次断开中 7 次在 INGEST_OVERFLOW 后约 1 秒。两个连接各有 64010 通知进入 INVALID_FRAME；显式端口探测证实 8443 返回该通知，443 收到订阅和真实行情。另有一次非溢出断开，旧代码只有 ValueError，原有证据不能归因。 |
| A3 | 现场记录给出三个百分比和 5.10 下限。历史 `CAPITAL_POLICY_DECISION` 明列权益基数、组合范围等缺证。V4.2 `capital_admission` 和 V5.1 `paper.capital` 是不同门禁调用点。正式语义和产品范围仍待用户提供。 |
| A4 | V5.0 摘要的 +23.2% 状态仍为“未验证”。现场记录引用的证据包结论为 NOT_REPRODUCED，V4.5 存档同时说明历史资金流及原回测缺失。 |
| A5 | 运行时版本 5.1.0，README 头部仍显示 5.0.0 / V5.0。 |

调用链为 `scripts/dorothy` → CLI → `research.microstructure` → `MarketREST/PublicOKX` 及 WS → `Normalizer/Book` → 独立 Store 的 Bronze、Silver 和 Gold → 已冻结因子、Beta、回放与 PAPER 账本。原 `Instrument` 模型、旧 Micro SQLite 门禁与事务、归因和候选因子仍分别由原模块维护。Terminal 使用现有鉴权，只读短周期路由。修复限定公共连接、采集验证、运行诊断、资金政策记录及文档。V4.5 和 V5.0 的原始预注册、研究代码及账本，V5.1 的候选、Beta、样本和统计定义都是保护对象。

[OKX 端口迁移公告](https://www.okx.com/en-us/help/okx-websocket-port-8443-discontinuation-announcement) · [OKX V5 技术文档](https://www.okx.com/docs-v5/en/)
