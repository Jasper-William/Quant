


Personal Financial Data Infrastructure & Quantitative Research Platform

[![GitHub Actions CI](https://github.com/Jasper-William/Quant/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Jasper-William/Quant/actions/workflows/ci.yml)

> Own the Data. Own the Compute. Own the Intelligence.

| 项目属性 | 当前状态 |
| --- | --- |
| 当前工程版本 | V5.1.1，版本来源为 [Python 包元数据](src/dorothy/__init__.py) |
| 最近验收日期 | 2026-12-05（北京时间） |
| 部署环境 | Mac mini / macOS，本地单节点 |
| 研究对象 | BTC/USDT 现货、BTCUSDT 永续归档、XAU/USD、美国宏观经济数据 |
| 当前阶段 | V5.1.1 工程修复。短周期 Alpha 尚未验证，V5.0 正式前向为 NOT_STARTED。 |
| 交易模式 | 隔离模拟与历史研究。INTRADAY_PAPER_ONLY，交易台 BLOCKED，实盘禁用 |
| 工程验收 | [V5.1.1 完整报告](docs/v5.1.1/V511_RELEASE_REPORT.md) |

本文档合并远程人工整理的项目规划与本地已实现工程说明。当前状态为验收快照，并非实时服务器状态；后续版本与开发任务为规划，不代表已经实现。

## GitHub工程同步

工程基线为 [Jasper-William/Quant 的 main](https://github.com/Jasper-William/Quant/tree/main)，设备交接使用通过同 SHA [CI](https://github.com/Jasper-William/Quant/actions?query=branch%3Amain) 的提交。2026-12-04 的历史整合保留于[恢复审计记录](docs/GITHUB_INTEGRATION_RECOVERY.md)。本次 V4.5 同步沿用[既有研究交付](docs/v4.5/V45_FINAL_REPORT.md)与[冻结协议](docs/v4.5/V45_PROJECT_A_PREREGISTRATION.md)，版本维护遵循 [AGENTS.md](AGENTS.md)。

开发验证：`.venv/bin/pytest -q`。纯文档/Git任务不得运行安装、初始化、生产采集、服务管理或更改现有运行配置。

## 1. 项目愿景

ALETHEIA CORE 是运行在个人 Mac mini 上的 Local-first 金融数据基础设施。它将外部公开金融数据采集、校验、标准化、存储，并通过命令行和本地 API 提供给上层研究应用。

项目的长期目标是形成一套由个人控制的数据、计算、研究和决策系统，建立从市场数据到因子研究、策略验证、风险评估及模拟交易的完整闭环。系统不以保证投资收益为目标，不把 AI 预测或历史回测结果当作盈利承诺。


## 2. 项目生态

| 模块 | 定位 | 状态 |
| --- | --- | --- |
| ALETHEIA CORE | 存储、调度、监控、备份、安全及内部 API | 核心已验收 |
| ALETHEIA DATA | 金融数据采集、清洗、质量管理 | BTC 与 FRED 已接入；黄金受限 |
| ALETHEIA TERMINAL | 私人金融数据及系统状态可视化 | VERIFIED（隔离实例），生产待授权 |
| ALETHEIA RESEARCH | 因子分析、统计研究、跨资产研究 | BTC/USDT Factor Engine V1.0 已验证，跨资产待扩展 |
| ALETHEIA QUANT | 策略回测、风险控制、模拟交易 | 规划中 |
| ALETHEIA AGENT | AI 辅助研究、报告及自动化分析 | 远期规划 |

上述模块是逻辑上的项目边界，并非已经存在的多个独立部署服务或仓库。

## 3. 系统架构

```mermaid
flowchart TD
    B[Binance: BTC/USDT] --> E[Data Engine]
    F[FRED: Macro] --> E
    X[Dukascopy: XAU/USD - 自动采集关闭] -. 单日样本 .-> E
    E --> R[Bronze: 原始数据与 SHA256]
    R --> S[Silver: 标准化 UTC Parquet]
    S --> G[Gold: 可复算的研究数据]
    S --> D[DuckDB: 分析查询]
    G --> D
    D --> A[FastAPI: 本地 API]
    M[SQLite: 元数据与任务状态] <--> E
    M --> A
    L[macOS launchd: 调度与服务管理] --> E
    L --> A
    A --> C[CLI / 本地查询]
    A --> T[本机只读 Terminal]
    T -. 后续 .-> Q[Research / Quant / Agent]
```

Mac mini 是物理计算和存储节点；现有独立域名暂不绑定，未开放公网接口。当前系统已在本地部署，不依赖 Homebrew、Docker 或 sudo。

### 技术栈

| 层级 | 技术 |
| --- | --- |
| 运行环境 | macOS、Python 3.12.16、uv 0.13.12 |
| 数据处理 | Python、Polars |
| 分析与存储 | DuckDB、Parquet、SQLite |
| 服务接口 | FastAPI、本地 HTTP API、Bearer Token |
| 自动化 | macOS 用户级 LaunchAgent / launchd |
| 工程管理 | Git（保留本地与远程双方历史）、uv.lock、pytest |
| 安全与恢复 | 文件权限、SHA256 校验、一致性备份及隔离恢复 |

### 数据分层

- **Bronze**：保留原始文件、数据来源与校验值，支持追溯。
- **Silver**：标准化 UTC 行情及宏观数据，保留来源、版本及质量信息。
- **Gold**：存放可复算研究示例、版本化因子快照和时间序列评价记录。
- **Metadata**：SQLite 保存任务状态及资产记录。

## 4. 已有金融数据资产

以下为 2026-12-03 验收报告披露的记录，不含后续增量行情。

| 数据源 | 数据类型 | 已验收时间范围 | 记录数 |
| --- | --- | --- | ---: |
| Binance BTC/USDT | 日线 | 2021-12-03 至 2026-12-02 | 1,826 |
| Binance BTC/USDT | 小时线 | 同上 | 43,823 |
| Binance BTC/USDT | 分钟线样本 | 2026-11-30 | 1,440 |
| Dukascopy XAU/USD | 日线 Bid/Ask 样本 | 2026-11-30 | 2 |
| Dukascopy XAU/USD | 小时线 Bid/Ask 样本 | 同上 | 48 |
| Dukascopy XAU/USD | 分钟线 Bid/Ask 样本 | 同上 | 2,880 |
| FRED | 六组宏观序列及修订版本 | 请求范围 2021-12-03 至 2026-12-03 | 7,300 |
| **合计** | **跨频率、报价方向及版本的记录总数** | | **57,319** |

记录数不等同于独立观测时点数量，不同时间精度的数据存在重叠。首次完整性扫描检查了 3,657 个行情分区，生产数据约 35.2 MB（当时的行情阶段统计，不含备份及恢复副本，不是当前全部数据占用）。

### 宏观经济因子库（FRED）

| 序列 | 含义 | 版本记录数 | 不同观测日期数 |
| --- | --- | ---: | ---: |
| FEDFUNDS | 联邦基金利率 | 60 | 60 |
| DGS10 | 美国10年期国债收益率 | 1,305 | 1,303 |
| DFII10 | 美国10年期实际收益率 | 1,303 | 1,303 |
| CPIAUCSL | 美国消费者价格指数（季调） | 183 | 59 |
| DTWEXBGS | 广义美元指数 | 3,145 | 1,301 |
| VIXCLS | VIX 波动率指数 | 1,304 | 1,303 |

FRED 已于 2026-12-03 补充验收解除密钥及真实下载阻塞，保留修订版本与缺测值。精确发布时间尚未补充，不得将观测日期直接当作可交易信息的可见时间，也不得直接用于日内回测。

### 已知数据质量限制

- BTC 在 2023-03-24 缺少一根小时柱，官方日归档复取仍缺失，系统保留 `PARTIAL` 状态，不插值、不伪造。
- 黄金只有单日样本，自动采集默认关闭。须取得供应商书面许可或接入合规替代源，并核验报价缩放、交易日历和占位报价，才能开展完整历史研究。
- BTC/USDT、BTC/USD 以及现货黄金、黄金期货、黄金 CFD 均不是可直接互换的交易标的。
- 实际数据覆盖范围以 `data coverage` 和对应宏观文件为准；宏观数据尚未纳入常规行情 coverage API。

## 5. 当前项目目录

目录已与当前Git文件树核对；storage、logs、backups和.env为本地运行内容，不随代码仓库分发。

```text
DOROTHY-CORE/
├── config/               # 系统、数据源、存储、周期配置
├── src/dorothy/          # 实际采集、存储、API、调度实现
├── infrastructure/       # 安装脚本及 launchd
├── storage/
│   ├── bronze/           # 原始数据
│   ├── silver/           # 标准化数据
│   ├── gold/             # 因子快照与研究记录
│   └── metadata/         # SQLite 元数据与任务状态
├── engines/              # 引擎模块边界
├── services/             # 未来服务模块边界
├── applications/         # 未来应用模块边界
├── scripts/dorothy       # 命令行入口
├── logs/                 # 运行日志
├── backups/              # 本地恢复副本
├── docs/                 # 工程文档
├── .env                  # 本地密钥，不得提交 Git
├── uv.lock               # 锁定依赖
└── README.md
```

## 6. 快速开始与日常操作

以下命令来自已经交付的工程说明。请在 Mac mini 项目根目录运行，不需要激活虚拟环境。

```sh
# 检查系统、API、调度器、任务及资源
./scripts/dorothy status
./scripts/dorothy doctor

# 检查数据源、覆盖范围与质量
./scripts/dorothy data sources
./scripts/dorothy data coverage
./scripts/dorothy data validate

# 服务管理
./scripts/dorothy start
./scripts/dorothy stop
./scripts/dorothy logs
```

`start` 加载本项目用户级 LaunchAgent，`stop` 仅停止本项目的两个服务。可用 `./scripts/dorothy serve` 前台启动 API，`./scripts/dorothy scheduler` 前台运行调度器；避免与已运行的同类服务重复启动。所有命令支持 `--help`。

### BTC/USDT 因子研究

```sh
./scripts/dorothy factor list
./scripts/dorothy factor calculate --interval 1d
./scripts/dorothy factor validate --interval 1d
./scripts/dorothy factor preregister --interval 1d --hypothesis "预先定义的研究假设"
./scripts/dorothy factor evaluate --interval 1d
./scripts/dorothy factor report
```

Factor Engine V1.0 支持日线和小时线的 18 个基础因子。首轮固定动量研究覆盖 1,826 根日线及 43,823 根小时线，共 24 个组合。操作和复现参见[引擎指南](docs/FACTOR_ENGINE.md)、[因子字典](docs/FACTOR_DICTIONARY.md)、[研究报告](docs/FACTOR_RESEARCH_REPORT.md)和[测试报告](docs/FACTOR_TEST_REPORT.md)。

### V1.1 合约与宏观研究

```sh
./scripts/dorothy futures backfill --start 2026-11-30 --end 2026-11-30
./scripts/dorothy futures validate
./scripts/dorothy data macro --series CPIAUCSL --as-of 2026-12-04T00:00:00Z --daily-estimates
```

合约历史补录走 Binance Vision，REST 增量验收仍受 Mac mini 直连超时阻塞。合约定时采集默认关闭。FRED 默认只提供可核实版本时刻的观测；日频估算需显式启用。工程状态、测试证据和授权事项见 [V1.1 集中验收报告](docs/V1.1_HARDENING_REPORT.md)。

### 黄金人工导入

黄金引擎支持受许可的 CSV、JSON 和 Parquet 文件导入及 UTC 会话校验。现有 XAU/USD 单日 Bid/Ask 样本可本机查询。参见 [黄金引擎指南](docs/GOLD_ENGINE.md)。

### 本地 API

默认地址：`http://127.0.0.1:8765`

```sh
curl --fail http://127.0.0.1:8765/health
```

`/health` 无需认证，其余接口使用 `.env` 中的 `DOROTHY_API_TOKEN` 作为 Bearer Token。已验收认证行情查询及 `system/status`；完整接口、参数和 Python 查询方式参见项目原有 API 文档。不要把密钥写入 URL、截图、聊天或 Git。

### 安装与更新

仅在首次安装或重建环境时执行：

```sh
sh infrastructure/bootstrap/install.sh
```

更新前停止服务、创建备份、审阅代码及锁文件，再执行：

```sh
.tools/bin/uv sync --frozen --python 3.12.16
.venv/bin/pytest -q
```

通过后再恢复服务；不要直接修改生产虚拟环境内的依赖库。

### 备份与恢复

```sh
./scripts/dorothy backup create
./scripts/dorothy backup verify "<备份路径>"
./scripts/dorothy backup restore "<备份路径>" "<全新目录>"
```

恢复命令拒绝覆盖已有目录。保留默认七份备份的策略，裁剪需要显式确认；后台不会自动删除。详情见 `docs/BACKUP_RECOVERY.md`。

## 7. V1.0.0 工程验收

| 能力 | 验收状态 |
| --- | --- |
| 自动化测试 | PASS：33 项，1 条上游弃用警告 |
| BTC 历史及增量采集 | PASS：五年日线及小时线，已知源缺口保留 |
| FRED 宏观数据及修订版本 | PASS：六组序列真实采集；精确发布时刻仍缺失 |
| XAU/USD 数据 | PARTIAL：单日样本，持续采集受许可限制 |
| API 与身份认证 | PASS：本地 HTTP 与认证测试；仅监听回环地址 |
| 服务管理及故障恢复 | PASS：用户级 LaunchAgent、调度心跳、进程故障恢复 |
| 本地备份与恢复 | PASS：文件校验及 SQLite 完整性检查，恢复后真实查询 |
| 整机重启及全天无人值守 | PENDING：未测试整机重启、退出登录或 FileVault 解锁 |
| 独立介质灾难恢复 | PENDING：现有备份仍在同一块磁盘 |
| 网站、模拟交易及实盘 | OUT OF SCOPE：本版本未实现 |

验收证据来自项目自身报告。API 曾在 SIGTERM 后约 3 秒恢复，不代表整机或网络故障的恢复时间。报告中的首次 FRED BLOCKED 记录已被文末补充验收更新，不应继续当成当前密钥阻塞。

## 8. 开发路线图（建议）

### V1.1 – V1.2 — 基础设施强化与数据扩展

目标：在扩大系统规模前，让现有 Mac mini 服务的状态、连续运行条件和数据质量可验证。

- [ ] 运行 status、doctor、coverage、validate 和现有测试，记录最新运行基线。
- [ ] 检查定时任务、数据新鲜度、睡眠、登录与断网条件；经用户授权后完善电源配置及恢复测试，不关闭 FileVault。
- [ ] 建立独立物理介质或加密异地备份，并验证恢复。
- [ ] 评估黄金合规数据源及授权成本；没有授权不得恢复自动采集，不阻塞 BTC 研究。
- [ ] 完善宏观可见时间、覆盖审计和 API 文档。

验收：输出实际测试报告，明确连续运行边界、备份位置、数据缺口和未解除的阻塞。没有独立备份或未验证重启时，必须保留 PENDING 状态。

### V2.0 — DOROTHY TERMINAL

本机只读终端已在隔离数据副本验证，具备八个功能页。正式生产部署待授权。参见 [启动与访问](docs/TERMINAL.md) 和 [集中验收](docs/V2.0_RELEASE_REPORT.md)。

- 系统状态、任务心跳、数据源状态及更新时间。
- BTC 历史行情 K 线、查询和覆盖范围。
- FRED 六组宏观序列图表，明确观测日期与版本。
- 黄金样本展示，明确标注样本及采集受限，禁止伪造行情。
- 先完成 Mac mini 本地只读页面；私有远程访问和域名接入在身份认证、网络安全及数据使用权确认后实施。

验收：界面调用真实数据与状态接口，不展示伪造的行情、收益或服务状态。

### V3.0 — DOROTHY RESEARCH

BTC/USDT 的固定版本数据集、基础因子、时间序列评价和首轮动量实验已交付 Factor Engine V1.0。跨资产研究按数据许可和可见时间要求继续推进。

- 从 BTC 日线或小时线构建第一份固定版本研究数据集。
- 实现收益率、滚动均值、动量、波动率等基础因子。
- 建立数据可见时间、因子计算参数、代码版本及实验记录。
- 研究宏观与 BTC 的关系；仅使用对应时点已知的数据，黄金历史不足时延后跨资产研究。

V3 的 Funding 双口径预注册、因果市场状态和数据使用登记已验证。严格 Funding 历史样本为空，估算研究保留完整阴性结果。见[集中验收报告](docs/RESEARCH_QUANT_REPORT.md)。

### V4.0 — DOROTHY QUANT

目标：建立可解释的历史回测和模拟交易体系。

- 回测引擎先支持 BTC 现货、无杠杆、仅做多或空仓的研究基准。
- 双均线、动量、突破等策略作为实验假设，而非盈利承诺；与买入持有基准比较。
- 使用已完成 K 线生成信号，在下一可执行时点成交；纳入手续费、滑点、缺失行情及仓位限制。
- 按时间划分训练、验证及样本外测试，防止过拟合。
- 输出收益率、最大回撤、夏普比率、交易成本及交易记录。
- 经验证后加入 Paper Trading，使用模拟资金而非真实账户。

验收：能从固定数据快照复现完整回测及风险报告，并区分样本内、样本外与模拟交易结果。任何实盘能力均需独立设计、安全审查及明确授权。

V4 的本机现货历史回放、成本、风险、绩效归因及公开报价模拟步骤已验证。研究报告包含固定结果和限制，实盘与生产自动部署另行授权。详见 [Research 与 Quant 集中验收](docs/RESEARCH_QUANT_REPORT.md)。

### V4.1 — MICRO QUANT

V4 扩展分支新增 BTC/ETH 小额模拟、120–180 分钟会话、组合风险及逐仓压力研究。使用 `dorothy micro --help` 查看 CLI，并在本地 Terminal 打开“模拟组合”。真实市场证据和 Mac mini 接续条件参见 [集中验收](docs/MICRO_QUANT_REPORT.md) 与 [设备交接](docs/DEVICE_HANDOFF.md)。

V4.2 加固参见 [金融模型与安全](docs/V4.2_HARDENING_REPORT.md)。可用证据和阶段依赖见 [审计追踪](docs/V4_AUDIT_TRACEABILITY.md)。

V4.3 与 V4.4 状态见 [数据覆盖](docs/V4.3_DATA_REPORT.md) 和 [策略验证](docs/V4.4_STRATEGY_VALIDATION_REPORT.md)。交易台依赖 [原始门禁复核](docs/TRADING_DESK_GATE_REVIEW.md)。

### V5.1.1 — 设备、行情与资金政策修复

macOS 支持证据涵盖 arm64 与 x86_64 的统一锁定环境。通过 PATH 中的 uv 执行 `uv sync --frozen` 后，可运行 `./scripts/dorothy system doctor`。需要公共代理的设备可指定 `--proxy-mode system`，或在未跟踪的本机 TOML 中配置显式代理。Mac mini 实机仍为 `MAC_MINI_HARDWARE_NOT_VERIFIED`，所有真实交易接口关闭。[设备与代理命令](docs/v5.1.1/V511_DEVICE_COMPATIBILITY.md)

### V5.0 — ALETHEIA Evidence Engine

冻结前向协议、连续模拟账户、证据账本、归因研究和只读 Terminal 已纳入本版。Mac mini 生产运行待独立授权。[交付报告](docs/v5.0/V50_RELEASE_REPORT.md) · [隔离复现](docs/v5.0/V50_REPRODUCIBILITY.md)

### V5.1 — ALETHEIA Short-Horizon Alpha/Beta

独立研究 OKX BTC/ETH 现货与 USDT 永续，支持 5s、1m、5m、15m 公共事件聚合、盘口和成交候选特征、滚动 Beta 及虚拟执行。V5.1 当时的公共行情连接验收为 `CAPTURE_BLOCKED`。历史 K 线无法恢复逐笔订单流和 L2。研究证据与 V5.0 日线实验隔离，真实账户与订单保持关闭。[工程报告](docs/v5.1/V51_RELEASE_REPORT.md)

### 早期 DOROTHY AGENT 路线记录

目标：使用 AI 辅助金融研究、数据质量检查和报告生成。

Agent 默认只读，不自行获取交易密钥、不修改生产策略、不执行真实订单。所有研究实验及建议应具有可追踪的数据来源和审批边界。

## 9. 基础设施运维待办（含历史 Sprint）

V2.0 的源码与隔离验收已交付。生产启动更新、独立备份及整机重启需要单独授权。以下为原工程运维范围，状态以集中验收为准。

| 顺序 | 任务 | 交付物 |
| --- | --- | --- |
| 1 | 现有系统基线检查 | `docs/V1_1_BASELINE.md` |
| 2 | 连续运行、数据新鲜度与恢复能力审计 | 明确服务状态、更新延迟、睡眠与重启限制 |
| 3 | 备份及黄金数据源方案 | 备份恢复计划、授权或替代源评估 |
| 4 | 确认 Terminal 所需真实接口 | API 字段、可用数据、权限与缺失功能清单 |
| 5 | 复测并锁定版本 | 测试报告、待办与下一阶段实施计划 |

第一步可以立即在项目目录执行；涉及系统设置、账户授权、外部存储采购等操作需用户确认。建议以 `docs/V1_1_BASELINE.md` 作为本次 Sprint 首个交付物，不先扩大开发范围。

## 10. 安全、数据主权与风险边界

- 所有密钥留在本地，`.env` 权限为 600（验收快照）；原始数据、日志、数据库、备份不提交代码仓库。
- 代码托管于已核验的GitHub私有仓库。合并保留双方历史，推送必须通过历史审计、测试及快进检查；禁止强制推送。
- API 默认仅监听 127.0.0.1，不直接对公网开放数据库和系统管理接口。
- 禁止未经许可自动采集或再分发受限金融数据；不通过替换接口绕过供应商条款。
- 禁止把历史数据回测、模型预测或模拟收益当成未来实际盈利保证。
- 未经明确授权，不连接真实交易账户、不下单、不订阅付费服务、不修改重要系统配置或删除生产数据。
- 本地备份不能代替独立介质或异地灾难恢复。

## 11. 文档导航

| 文档 | 用途 |
| --- | --- |
| `README.md` | 项目总览、当前状态、日常操作及路线图 |
| `AGENTS.md` | 全仓库Codex工程规范 |
| `docs/GITHUB_INTEGRATION_RECOVERY.md` | 2026-12-04历史整合、安全和测试记录 |
| `docs/TEST_REPORT.md`（2026-12-03历史验收报告） | 真实数据、自动化测试、补充验收与阻塞项证据；按实际项目路径查阅 |
| `docs/PROGRESS.md` | 项目进度 |
| `docs/DATA_SOURCES.md` | 数据源、许可及限制 |
| `docs/ROADMAP.md` | 原有工程路线图及阻塞解决条件 |
| `docs/BACKUP_RECOVERY.md` | 备份、校验与恢复步骤 |
| `docs/V1_1_BASELINE.md` | 下一阶段建议新增，尚未创建 |

每次完成一个版本后更新验收日期、真实数据覆盖、测试结果、已知限制和下一项开发任务。未实际运行的测试不得标记为通过，规划中的功能不得标记为已上线。

---

**ALETHEIA CORE · Local First / Personal Infrastructure**

先拥有可靠的数据，再建立可验证的研究能力，最后才考虑自动化交易决策。
