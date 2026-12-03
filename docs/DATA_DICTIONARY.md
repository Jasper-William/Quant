# 数据字典

标准行情由 src/dorothy/models.py 的 Candle 定义，字段名与 API 相同。

instrument_id 是不可合并的供应商资产主键；symbol 为可读交易对；asset_class 是 crypto/precious_metal；market 为具体市场或供应商报价域；source 保留供应商；interval 为 1m/1h/1d；open_time_utc/close_time_utc 均为 UTC 且闭合结束点为下个周期前一微秒。

open/high/low/close 为 Float64 研究价格，禁止用来进行精确订单结算；volume 为可空数值；volume_type 说明含义；quote_currency 必须区分 USD 与 USDT；quote_type 区分 trade/bid/ask；ingested_at 为采集时间；data_version 为模式版本 1.0.0；quality_status 为 validated、provider_placeholder 或 calendar_review_required；raw_reference 为 Bronze SHA256。

主键为 instrument_id + source + interval + quote_type + open_time_utc。价格需为有限正数并满足 OHLC 边界，量不得为负，开盘时间需对齐 UTC 周期。

资产 metadata 包含名称、类别、市场、报价货币、时区、交易时间、tick_size、供应商、updated_at。未知 tick_size/updated_at 为 null，不能伪造；行情实际更新时间来自 partitions.updated。BTC 最小价格单位尚未通过 exchangeInfo 同步，不能用于下单。

宏观：series_id、observation_date、realtime_start、realtime_end、release_date、release_time_utc、value、ingested_at、raw_reference、point_in_time_precision。未知发布时刻为空；缺测 value 为 null，禁止填0。
