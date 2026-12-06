# Phase 4 · 同一工程兼容 macOS 两种架构

`.python-version` 声明 3.12.16，`pyproject.toml` 约束 3.12 系列。使用 PATH 上的 uv 执行 `uv sync --frozen`；仓库无需 Linux 用户目录、外置代理垫片、系统 Python 或修改 shell/证书。CPython 3.12 的两个 macOS 架构均有锁文件列出的 DuckDB、NumPy、Polars runtime、psutil、Pydantic core 和 websockets 二进制轮包。

```sh
uv sync --frozen
./scripts/dorothy system doctor
./scripts/dorothy system doctor --network --proxy-mode system
./scripts/dorothy system device-report --format markdown
./scripts/dorothy system compatibility-test
```

`doctor` 默认离线，公开联网时单列 REST、WS、时钟及 TLS。配置指纹仅涉及平台、架构和运行时选项，设备报告本地保存。运行路径从项目内定位，个人采集根目录通过 `--root` 指定。不同设备的代理设置、队列、批量和存储容量通过命令行或未跟踪配置明确提供。研究配置、UTC、数据 schema 与数值计算共享。已有固定输入的金额使用 Decimal 对比，浮点 Beta 模型以测试内明确的数值容差比较。

MacBook 原生 arm64 已跑锁定安装、doctor 及固定夹具。Intel 支持的运行测试以设备报告为准。Mac mini 状态为 `MAC_MINI_HARDWARE_NOT_VERIFIED`。
