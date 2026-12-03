# 安装

检测结果见 ENVIRONMENT_REPORT.md。使用 Apple Silicon Python 3.12.16 和项目内 uv 0.13.12；依赖由 uv.lock 精确锁定。来源为 PyPI 和 uv 官方支持的 python-build-standalone。未安装 Homebrew，因为当前没有必要引入全局包管理器。

运行 `sh infrastructure/bootstrap/install.sh`。网络需要代理时，在当前终端显式设置 HTTPS_PROXY，或在项目 .env 中设置采集器使用的 HTTPS_PROXY；不改变系统代理。工具下载需遵守本机执行权限。

资源：下载串行，计算 2 线程，DuckDB 512MB，API 单进程。本机 8GB 内存已有较高占用，先维持此配置。项目移动后需重新生成 launchd 并重装 editable 环境。

用户级自启动：`dorothy launchd` 生成两个 plist；先查看 ProgramArguments、WorkingDirectory、环境变量及日志路径，再把这两个 plist 复制到 ~/Library/LaunchAgents（只允许复制本项目命名文件，禁止覆盖未知文件），运行 `dorothy start`。LaunchAgent 使用当前登录用户权限，不需要 root；退出登录、关机、睡眠期间不可用。FileVault 启用时，重启后需要人工解锁并登录。不关闭 FileVault、不改自动登录及电源设置。

卸载自启动应先 `dorothy stop`，再由用户确认移除这两个 plist；数据和项目保留。
