# 服务边界

API、scheduler、health 的实现分别在 src/dorothy/api.py、scheduler.py、monitor.py；服务间仅共享可读配置和 SQLite 任务元数据。行情文件原子发布；写入和备份使用同一文件锁。一个 API 进程和一个调度进程，避免多个独立 DuckDB 写进程。
