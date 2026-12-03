# 故障处理

- 找不到 dorothy：使用项目 scripts/dorothy，或 .venv/bin/dorothy；不要安装同名全局命令。
- 网络错误：先验证源地址及既有代理，不关闭 TLS 验证，不绕过403/451；重新运行原日期范围即可续传已完成批次。断点为已验证的月/日文件级，未实现 HTTP 字节 Range 续传。
- FRED BLOCKED：自行注册免费密钥写入 .env，不把密钥发送到聊天。FRED 不可用时不以最新 CSV 冒充历史版本。
- 黄金 BLOCKED：取得供应商书面自动采集许可后再启用；不会用其他来源默默替换。
- 文件 checksum_or_missing：先备份其余完好数据，再 --force 回填该日；原始文件损坏会拒绝使用。不能通过删除校验值掩盖损坏。
- 任务已在运行：等待另一写任务结束；不要删除锁文件来绕过锁。检查 jobs/history 与日志。
- API 401：检查 Authorization 头和 .env，不将密钥放 URL；422 表示日期/分页/周期不符合约束。
- launchctl bootstrap 失败：查看 launchctl print gui/$(id -u)/local.dorothy.api；确认登录图形会话、项目路径、虚拟环境及日志目录；已有标签时先 dorothy stop 再 start。
- 本机睡眠或重启：唤醒/解锁并登录后补录。系统电源设置未更改，无人值守连续运行当前不保证。
- 时区：DuckDB 必须 SET TimeZone=UTC，测试曾发现默认使用 Asia/Shanghai，现已修复。库升级后重跑测试。
