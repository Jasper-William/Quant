# 数据库设计

SQLite storage/metadata/core.sqlite 使用 WAL、30秒 busy timeout、事务提交及异常回滚。jobs 保存任务状态和起止时间；partitions 保存按日文件的主键、记录数、校验值及更新时间；raw 记录内容哈希与采集来源；assets 保存独立资产 metadata；state 保存完成检查点、调度时钟及最近质量检查。

Bronze 为 source/SHA256.raw，旁边 json 保存出处、采集时间与版本，重复内容不重复创建。不可变性由应用规则实现，不是操作系统 WORM；校验可检测外部损坏。

Silver 行情按 source/instrument/interval/day.parquet 分区。写前模型验证、检查批内重复；合并时按主键替换；临时文件回读和 fsync 后 os.replace。文件与 SQLite 无跨资源原子事务，崩溃窗口会造成校验不一致或孤儿分区，audit 报告后通过 force 回填修复。损坏旧分区不参与合并。所有写入和备份必须持有 writer.lock。

DuckDB 使用独立内存连接及 UTC 会话，查询 Parquet，不维护多人同时写的 DuckDB 文件。查询最多指定天数、行数和分页偏移；不支持执行用户自定义 SQL。

FRED 独立 source/series Parquet，按系列/观测日/实时有效期去重；真实采集需 API Key。当前宏观分区未纳入行情 coverage 和按日审计，本次已离线复核六序列的覆盖、修订主键、有限数值、版本日期次序及原始引用；常规宏观API覆盖/审计接口仍待扩展。
