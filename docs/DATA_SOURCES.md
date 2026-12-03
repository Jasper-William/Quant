# 数据源与使用边界

核验日期：2026-12-03。只使用公开只读行情端点；不连接订单接口。

## Binance

[官方归档说明](https://github.com/binance/binance-public-data)、[归档条款](https://github.com/binance/binance-public-data/blob/master/TERMS_AND_CONDITIONS.md)、[REST 文档](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/market)。归档提供 daily/monthly ZIP 及 SHA256；daily 通常次日更新，monthly 按官方月度发布安排更新。2025 年起现货归档时间为微秒，REST 默认毫秒，代码逐行判断。行情 Kline 请求最多 1000 行，当前按 1 请求/秒保守限速；实际限额由官方请求权重及响应决定，429 遵守 Retry-After，403/451 不绕过。

本版只采集 BTCUSDT 现货，量为 BTC 基础资产量。历史按月下载、按日发布；最近两天使用公开只读 REST，并排除尚未收盘 K 线。网络和地域可用性可能变化。保留出处、个人研究使用，不再分发；公开发布或商业使用前重新确认条款。

## Dukascopy

[官方历史导出](https://www.dukascopy.com/api/data/get/historical-data-export)、[使用条款](https://www.dukascopy.com/swiss/english/legal-pages/terms-of-use/)。官网允许个人非商业下载，同时网站自动获取条款要求事先书面许可；当前没有该许可，自动采集默认 BLOCKED。未使用官网指南提及的 Requester Pays S3，因为可能产生费用。

保留已有 2026-11-30 的真实 XAUUSD Bid/Ask 样本与原始 SHA256，不进一步下载。适配器使用分钟报价归档构建小时/日线，不获取全量 ticks。价格缩放配置为 1000，当前样本价格约 3694 USD；价格数量级检查不是完整供应商规格验收。黄金不是交易所统一成交量，volume=null、volume_type=unavailable，报价来源 market=dukascopy_otc_quote，不能当成黄金期货或其他黄金 CFD 拼接。未完成供应商日历验证的短柱需复核。

仅在获得适用于该下载端点的书面许可后，才可由用户设置 automation_authorized=true。未知文件 404 只记录 NO_DATA_REVIEW，不伪装成功；周末、节假日、停市和真实缺失必须区分。目前不承诺黄金全历史连续性。

## FRED / ALFRED

[观测接口](https://fred.stlouisfed.org/docs/api/fred/series_observations.html)、[实时版本语义](https://fred.stlouisfed.org/docs/api/fred/realtime_period.html)、[限速](https://fred.stlouisfed.org/docs/api/fred/errors.html)、[使用条款](https://fred.stlouisfed.org/docs/api/terms_of_use.html)。需用户自行注册免费密钥，写入 .env 的 FRED_API_KEY，当前 BLOCKED。配置包含 FEDFUNDS、DGS10、DFII10、CPIAUCSL、DTWEXBGS、VIXCLS，保留各序列原频率；请求 1/秒低于文档的 120/分钟上限，仍处理429。月度利率/CPI与日度金融序列按发布节奏更新，调度每日检查。

请求全部 realtime 范围，保留 observation_date、realtime_start、realtime_end、空值和原始响应；后续修订不覆盖既有版本。realtime_start 为版本有效日期，不能冒充精确发布时间；release_date/release_time_utc 未获得时为 null。当前仅可用于日期级版本研究；严禁未经补充发布时刻验证用于日内回测。底层系列可能有第三方版权，不能默认对外分发。

## 扩展源

CoinGlass、Coinbase、Kraken、ETF、链上、经济日历与新闻只预留统一采集器边界；当前不安装付费 SDK、不申请外部账户、不订阅服务。
