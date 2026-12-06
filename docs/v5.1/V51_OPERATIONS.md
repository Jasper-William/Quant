# V5.1 运行、交接和 Terminal

依赖通过项目锁文件安装。以下命令用独立仓库工作树。可用全局参数 `--root` 指定新建的私有本机目录。默认 `.runtime/v51-microstructure`。根目录及分区需为 0700 且无符号链接。代码文件通过 Git 分发，行情、账本、密钥和报告原始输入保留在本机。

```sh
./scripts/dorothy research microstructure --help
./scripts/dorothy research microstructure status
./scripts/dorothy research microstructure instruments --refresh
./scripts/dorothy research microstructure capture --seconds 30
./scripts/dorothy research microstructure health
./scripts/dorothy research microstructure factors
./scripts/dorothy research microstructure preregister --code "$(git rev-parse HEAD)"
./scripts/dorothy research microstructure paper-report
```

- 限时 capture 在前台运行，Ctrl-C 停止。生产调度、launchd、系统电源及代理无需操作。单次上限 120 秒/50,000 帧，队列 128，单帧不超过 500,000 字节，最多 64 帧/批，存储预算 2 GiB、100,000 文件和至少 1 GiB 设备余量。超过边界拒绝继续。自动清理被禁用。
- `build-bars --interval 5|60|300|900 --start ... --end ... --as-of ...` 接收明确 UTC，分钟版可选 `--compare-native`。Gold 绑定数据回执、配置哈希及源码哈希。先构建连续的 1m Gold，再按 `study-window` 以已注册的整 5 分钟区间逐段封存样本，`evaluate` 使用同一注册聚合已封存样本。仅有少量片段时研究报告维持数据或样本阻塞。
- `archive --kind history-trades|trade|book|oi|funding --symbol ...` 为单次公开下载，历史可见性未证明。
- `replay --symbol ... --side ... --native ... --decision ... --rule ...` 以留存行情离线回放。可选写入已启动的 PAPER 账本。使用 `paper-start --virtual-usdt ... --code ...`、`paper-stop` 和 `paper-report`。
- Terminal 的 V5.1 短周期研究在已鉴权的现有界面打开。支持四个产品、四个周期、行情与因子、统计、Beta、基差、独立模拟账户、净值和本地 JSON 导出。无法读取证据或缺样本时显示阻塞或缺数据。

办公室 Mac mini 仍为 `DEFERRED_MAC_VALIDATION`。在独立工作树先核验锁定依赖、磁盘容量、时钟、四产品规则和公开订阅。取得短期真实连续样本后，用新目录运行校验、检查回压、断线重连、容量和恢复。目前未在办公室设备启动任何调度。
