# 数据字典

标准行情由 src/dorothy/models.py 的 Candle 定义，字段名与 API 相同。

instrument_id 是不可合并的供应商资产主键；symbol 为可读交易对；asset_class 是 crypto/precious_metal；market 为具体市场或供应商报价域；source 保留供应商；interval 为 1m/1h/1d；open_time_utc/close_time_utc 均为 UTC 且闭合结束点为下个周期前一微秒。

open/high/low/close 为 Float64 研究价格，禁止用来进行精确订单结算；volume 为可空数值；volume_type 说明含义；quote_currency 必须区分 USD 与 USDT；quote_type 区分 trade/bid/ask；ingested_at 为采集时间；data_version 为模式版本 1.0.0；quality_status 为 validated、provider_placeholder 或 calendar_review_required；raw_reference 为 Bronze SHA256。

主键为 instrument_id + source + interval + quote_type + open_time_utc。价格需为有限正数并满足 OHLC 边界，量不得为负，开盘时间需对齐 UTC 周期。

资产 metadata 包含名称、类别、市场、报价货币、时区、交易时间、tick_size、供应商、updated_at。未知 tick_size/updated_at 为 null，不能伪造；行情实际更新时间来自 partitions.updated。BTC 最小价格单位尚未通过 exchangeInfo 同步，不能用于下单。

宏观：series_id、observation_date、realtime_start、realtime_end、release_date、release_time_utc、value、ingested_at、raw_reference、point_in_time_precision。未知发布时刻为空；缺测 value 为 null。V1.1 分列真实发布日期、证据、估算可见时间与经版本日期约束的严格可见时间，并记录规则版本和异常标记。

合约行情按独立永续主键和采集渠道入库，分别保留结算时间、采样标签或快照时间。资金费率为每次结算的小数比例，持仓量为 BTC、名义价值为 USDT。Vision OI 的时标含义待核实，保存归档文件日期。

合约分开保存供应商时标、本机接收上界、估算和严格可见性、原始引用与版本。黄金人工导入包含明确美元/金衡盎司、报价方向、源时区、日历状态和本机接收上界。

## Micro Quant

账户用 USDT 结算，CNY 等值采用登记的换算时间与来源。行情事件分别记录 `observed_at` 和 `available_at`，现货采用 Bid/Ask，永续另需标记价和指数价。规则含版本、有效期和档位。模拟账户按事件记录原始输入、资金流水、会话及投影视图。合成证据和公开报价证据分别标记。详见 [集中报告](MICRO_QUANT_REPORT.md)。
