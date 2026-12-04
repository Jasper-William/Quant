# 系统架构

L1 为 M2 本机；L2 为项目内 Python/uv、轮转日志、用户 launchd 服务和备份；L3 为不可变 Bronze、按日 Silver Parquet、Gold 因子快照与 SQLite 元数据；L4 为 Polars 转换及独立 DuckDB 内存分析连接；L5 为绑定 127.0.0.1 的只读 Bearer API；L6 只预留应用边界。

写入流程：限速 HTTP → 原始响应按 SHA256 寻址 → 标准模型验证 → 临时 Parquet → 回读验证 → 原子替换 → SQLite 记录任务及来源。用文件锁串行化数据写入与备份；DuckDB 不使用共享可写文件。查询可以与原子文件替换并行，读者得到完整旧版或新版。

接口边界：collectors 返回标准行；storage 负责持久化；pipeline 按日期编排；scheduler 只调用 CLI 作业；API 只读。应用通过 API 或存储查询接口扩展，不直接写 Bronze/Silver。未来量化模块必须区分资产/来源、记录输入版本、成本和可见时间；禁止连接真实交易。

用户 LaunchAgent 在登录后运行，退出登录停止。重启后需解锁 FileVault（若启用）并登录，睡眠时不调度；恢复后逐日补录。当前不采用需要管理员权限的 LaunchDaemon。不会更改电源或安全机制。

因子引擎作为独立 CLI 研究模块，在现有写锁内核验 Silver 后发布 Gold 快照。评价只读快照并将参数、数据版本与全部组合结果持久化。详见[因子引擎指南](FACTOR_ENGINE.md)。

V2.0 的 Terminal 静态资源和同源短期会话由原 FastAPI 提供。统一数据覆盖连接现货、永续、宏观与黄金。分区发布日志衔接原子文件替换与 SQLite 提交，生产调度可通过独立子进程执行带预算任务。

V4.1 模拟账本运行于 `.runtime/micro-quant`，与生产行情和 V4 实验持久化分离。SQLite 单事务落地幂等输入事件、资金流水与状态视图。历史回放与实时模拟共用同一事件引擎。现有 FastAPI 和 Terminal 登录保护回环地址上的模拟状态及控制。
