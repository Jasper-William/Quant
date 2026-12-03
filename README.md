# DOROTHY CORE 1.0.0

这是运行在你 Mac mini 上的私人金融数据基础设施。它把公开数据保存为可校验的原始文件和标准行情，再通过命令行及本地 API 供研究使用。没有网站前端，没有真实交易功能，也不需要购买服务。

## 日常操作

在项目目录执行；所有命令支持 `--help`。无需激活虚拟环境或全局安装。

```sh
./scripts/dorothy status
./scripts/dorothy doctor
./scripts/dorothy data sources
./scripts/dorothy data coverage
./scripts/dorothy data validate
./scripts/dorothy start
./scripts/dorothy stop
./scripts/dorothy logs
```

`start` 加载已生成的用户级 LaunchAgent，`stop` 只停止本项目两个服务。未安装登录自启动配置时，可以运行 `./scripts/dorothy serve` 前台启动 API，用 Ctrl-C 停止；调度器为 `./scripts/dorothy scheduler`。

查看行情：本地 API 地址 `http://127.0.0.1:8765`，`/health` 不需要密钥，其余接口使用 `.env` 中的 `DOROTHY_API_TOKEN` 作为 Bearer Token。不要把密钥贴进聊天、浏览器 URL、截图或 Git。Python 查询示例见 API 文档。

## 如何判断正常

`status` 显示 API 服务状态、调度心跳、资源、最近任务、覆盖范围及失败率；`data validate` 检查文件校验与缺失。真实数据覆盖范围以 `data coverage` 为准，代码支持不代表已下载完整历史。

## 各模块有什么用

- `config`：资源、源地址、存储及周期；`src/dorothy`：实际可运行的采集、存储、API 和调度代码。
- `storage/bronze`：带 SHA256 的原始文件；`silver`：标准 UTC Parquet；`gold`：可复算的研究示例；`metadata`：SQLite 任务及资产记录。
- `infrastructure`：本地安装脚本与 launchd；`logs`：运行记录；`backups`：一致性恢复副本。
- `engines`、`services`、`applications`：未来模块边界说明，避免生成无用途的空应用。

## 安装、更新和恢复

首次安装运行 `sh infrastructure/bootstrap/install.sh`。环境已在当前项目内建立；不依赖 Homebrew、Docker 或 sudo。更新前停止服务并创建备份，审阅代码和锁文件，再执行 `.tools/bin/uv sync --frozen --python 3.12.16` 和 `.venv/bin/pytest -q`，通过后恢复服务。切勿直接修改生产虚拟环境中的库。

备份执行 `./scripts/dorothy backup create`，校验执行 `backup verify 路径`，恢复执行 `backup restore 备份路径 全新目录`。恢复命令拒绝覆盖现有目录。详细重建步骤见 docs/BACKUP_RECOVERY.md。

## 扩展

添加数据源先核实官方接口和条款，再实现采集器、资产元数据和测试；通过统一写入接口发布标准模型，保留原始引用。未来量化模块只能消费已校验、带可见时间和版本的数据，并独立计算手续费、滑点和日历；此版本没有真实交易授权。

## 当前限制

Dukascopy 自动采集需要供应商书面许可，默认关闭；已有单日真实样本保留审计链。FRED 密钥已配置并实测通过，六个序列已采集约五年数据和范围内修订，每日调度更新；精确发布时间仍待补充。系统闲置会睡眠；登录前无法保证服务运行。同盘备份不是灾难恢复。详见 docs/PROGRESS.md、DATA_SOURCES.md 和 ROADMAP.md。
