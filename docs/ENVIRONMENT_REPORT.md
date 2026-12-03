# 环境检测报告

检测时间：2026-12-03，Asia/Shanghai。执行方式：只读检测，未停止既有服务。

- Mac mini Mac14,3 / MMFJ3CH/A，Apple M2 arm64，8 核（4 性能 + 4 能效），8 GiB 统一内存。
- macOS 26.5.2 / 25F84。内置 Apple AP0256Z SSD；APFS 数据卷约 228 GiB，可用约 120 GiB；共享卷不能直接相加。
- vm_stat 页面大小 16KiB，压缩器占用约 3.26GiB、空闲约 66MiB；这是瞬时快照，不能把空闲内存视为全部可用内存。
- 系统 Python 3.9.6、Apple Git 2.50.1。PATH 及常见位置未发现 Homebrew、uv；工作目录为空 Git 仓库，无历史提交。
- 用户 uid 501，属于 admin 组；当前运行无 root 权限。沙箱允许项目与临时目录写入；用户 LaunchAgents 目录不在默认写入范围。
- 现有 TCP 监听：5000/7000 ControlCenter，61839 rapportd，39797 本地应用，53/7897 已有代理。上述服务未作变更；本项目预选 127.0.0.1:8765。
- 电源：sleep=1、displaysleep=10、autorestart=0。睡眠会中断调度，重启不能保证自动恢复；不修改这些配置。
- FileVault 状态查询失败（Unknown volume），状态未知，不推断或修改。
- 沙箱内 DNS 查询失败；沙箱外 PyPI 与 Binance 公共站均返回 HTTP 200。已有本地代理 127.0.0.1:7897 可访问 PyPI；只供本次安装连接使用，不修改系统代理。
- scutil 网络详情读取受限；不能据此判定机器断网。

## 保守资源方案

采集并发 1；Polars/数值计算线程 2；DuckDB 线程 2、内存 512MB；每页最多 1000 条；单次最多查询 366 天；API 每分钟 120 请求；单文件下载最大 64MiB；磁盘不足 20% 告警、10% 暂停采集。单日分区、逐日回填，避免五年数据全部载入内存。

## 维护边界

不安装全局 Homebrew，不使用 sudo，不变更 FileVault、防火墙、路由、电源、现有服务；运行时及依赖安装在项目本地。硬件序列号及 UUID 不写入本报告。后续资源状态由 dorothy doctor/status 读取。
