# Phase 8 · 自动化测试与兼容性矩阵

| 检查 | MacBook 原生 arm64 | MacBook Rosetta x86_64 |
| --- | --- | --- |
| 统一 Python 3.12.16 + uv 0.13.12 | PASS | PASS |
| `uv sync --frozen` | PASS | PASS |
| 离线 doctor、代理/TLS 配置、安全检查 | PASS | PASS |
| 全量 pytest | 256 通过，0 失败、0 跳过 | 256 通过，0 失败、0 跳过 |
| 固定 K 线、Alpha/Beta、费用及 PAPER 账本夹具 | PASS | PASS |

初次 Rosetta 测试暴露了旧 CPU 运行时提示和 Apple Git 启动器的 xcrun 子库不匹配。macOS x86_64 按 PEP 508 marker 安装官方 `polars[rtcompat]`，锁定兼容运行时 1.44.2，原 Polars 版本不变。重跑时 PATH 优先使用本机 Command Line Tools 的实际 Git 可执行文件。该调整只用于本机 Rosetta 试验，不改变系统配置。Intel Mac mini 实机仍待验证。[Polars 官方兼容说明](https://docs.pola.rs/user-guide/installation/)

额外通过 Python compileall、Shell/Node 语法、Git diff、Terminal 浏览器和 OSV 锁依赖审计。OSV 审核 31 个发布包，未报告已知漏洞或不良状态。两种架构均收到一条原有 Starlette TestClient 弃用提示。网络测试单列于设备报告。
