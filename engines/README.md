# 引擎边界

本版本实际代码集中在 `src/dorothy`，避免空包装层。data_engine 对应 collectors/pipeline/storage/models；compute_engine 对应 storage.gold_example 的 NumPy 示例；factor_engine/quant_engine 仅预留边界，不执行交易。

新增采集器需实现逐批返回 Candle 行及原始数据校验引用，声明访问权限、时间单位、价格刻度、量类型、日历和重试语义；通过同一写锁发布数据，不直接写 SQLite 或已发布的 Parquet。
