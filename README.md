# DOROTHY CORE 1.0.0

运行于 Mac mini 的私人金融数据基础设施：在本地采集、校验和保存金融数据，通过 CLI 与只读 API 支持研究。当前没有网站、模拟交易或实盘接口。

仓库：[Jasper-William/Quant](https://github.com/Jasper-William/Quant)，2026-12-04 已通过连接器确认 Private。**本地与远程历史尚未整合，当前未完成工程推送**，详情见[同步审计报告](docs/GITHUB_SYNC_REPORT.md)。

## 能力与已知限制

- Python 3.12、uv锁定依赖；Bronze原始数据、Silver Parquet、Gold研究示例与SQLite任务元数据；DuckDB负责受限分析查询。
- 已验收BTC五年日线和小时线，保留2023-03-24的一根小时柱源缺口；FRED六序列及修订版本已接入。数据数量属于2026-12-03验收快照，实际覆盖需本地查询。
- 黄金仅有单日Bid/Ask样本；持续自动采集需供应商书面许可。FRED精确发布时间仍未知，不能直接用于日内回测。
- API仅监听127.0.0.1；后台服务使用用户级launchd，睡眠、退出登录或重启未解锁会影响运行。同盘备份不能替代独立介质灾难恢复。

## 安装与验证

在已有部署上不要重复安装、初始化或重启。首次全新部署使用：

```sh
sh infrastructure/bootstrap/install.sh
```

密钥在本机.env或环境变量中配置，不在仓库分发。当前部署的密钥不会随clone获取。安装与用户级服务配置详见[安装说明](docs/INSTALLATION.md)。

开发验证：

```sh
.venv/bin/pytest -q
```

2026-12-04实际运行结果：33 passed，1条上游TestClient弃用警告。测试使用隔离临时目录，无需生产金融数据或真实密钥。

## 日常管理

```sh
./scripts/dorothy status
./scripts/dorothy doctor
./scripts/dorothy data sources
./scripts/dorothy data coverage
./scripts/dorothy data validate
./scripts/dorothy logs
```

API默认地址为 http://127.0.0.1:8765；/health 无需密钥，其他接口使用本地 DOROTHY_API_TOKEN 作为Bearer Token。[API文档](docs/API_DOCUMENTATION.md)包含查询示例、参数和限制；宏观数据目前直接读取本地Parquet，尚未纳入行情coverage接口。

已有部署需要服务管理时可用 `./scripts/dorothy start`、`stop` 或 `restart`；这些命令改变运行状态，本次Git同步任务没有执行。前台API为 `serve`，前台调度为 `scheduler`，避免与后台服务重复启动。

## 更新、备份与恢复

更新代码前先审阅改动并备份；依赖按uv.lock同步，执行测试，通过后在获准的维护窗口重启服务。不要通过升级全局Python或改写生产库完成代码更新。

```sh
./scripts/dorothy backup create
./scripts/dorothy backup verify '<备份目录>'
./scripts/dorothy backup restore '<备份目录>' '<全新恢复目录>'
```

恢复拒绝覆盖现有目录；旧备份裁剪默认只预览，永久删除需显式确认。[备份恢复](docs/BACKUP_RECOVERY.md)说明完整步骤与同盘备份局限。

## 工程结构与后续开发

| 路径 | 作用 |
| --- | --- |
| src/dorothy/ | 采集、校验、存储、CLI、API和调度实现 |
| config/ | 可提交的无密钥配置 |
| infrastructure/ | 安装与launchd生成逻辑 |
| engines/、services/、applications/ | 模块边界和未来扩展说明 |
| tests/ | 隔离自动化测试 |
| docs/ | 中文架构、数据字典、操作、安全与进度 |
| storage/、logs/、backups/、.env | 仅本地保存，禁止上传 |

新增数据源先核实官方接口、使用许可、时间和量的语义，再接入统一模型与写入接口并测试。未来量化模块应从固定版本数据消费，记录输入与参数，先验证离线回测及模拟交易；本版本不包含真实交易授权。

[AGENTS.md](AGENTS.md)是后续Codex工程规范；[路线图](docs/ROADMAP.md)、[进度](docs/PROGRESS.md)、[变更记录](CHANGELOG.md)、[架构](docs/ARCHITECTURE.md)和[同步审计](docs/GITHUB_SYNC_REPORT.md)为开发导航。原docs/TEST_REPORT.md在本次开始时已被用户删除，保持该删除状态；2026-12-03原始验收可从历史提交7a7398e读取。
