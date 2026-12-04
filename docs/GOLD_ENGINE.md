# DOROTHY 黄金数据引擎 V1.2

黄金资产使用 Silver 行情分层。研究计算结果使用独立的 Medallion Gold 层。已有样本主键为 `DUKASCOPY:XAUUSD`，人工导入为 `MANUAL:<供应商>:SPOT:XAUUSD`。COMEX GC、MGC、黄金 ETF、CFD、LBMA 定盘基准分别保留独立标识，当前导入器接受现货 XAU/USD。

## 数据源与权限

| 来源 | 资产与数据能力 | 授权及状态 |
| --- | --- | --- |
| Dukascopy | 现有 Bid/Ask 单日样本，含日线、小时和分钟。官方网页提供历史导出。 | 本地历史样本可查，自动获取仍需供应商授权。 [官方导出](https://www.dukascopy.com/api/data/get/historical-data-export) · [使用条款](https://www.dukascopy.com/swiss/english/legal-pages/terms-of-use/) |
| ICE IBA / LBMA | 伦敦营业日 AM、PM 美元每金衡盎司拍卖基准。历史数据由 IBA 提供。属于定盘基准，不能加入 Bid/Ask K 线。 | 许可取决于具体使用，历史数据可得性、费用、自动存储、可视化及再分发需核定。未接入。 [LBMA 说明](https://www.lbma.org.uk/prices-and-data/about-lbma-dauly-auction-prices) · [IBA 授权](https://www.theice.com/publicdocs/IBA_LBMA_Gold_Price_Licensing_FAQ.pdf) |
| Metals.Dev | 有 XAU Spot Bid/Ask 与历史 API，供应商提供免费账户选项。历史 Bid/Ask OHLC 深度、请求额度和精度待实测。 | API Key 及长期存储、个人展示、再分发授权待核定，未接入。 [官方接口](https://www.metals.dev/docs) · [FAQ](https://metals.dev/faq) |

## 查询与导入

```sh
./scripts/dorothy gold sources
./scripts/dorothy gold coverage
./scripts/dorothy gold validate
./scripts/dorothy gold latest --interval 1h --quote-type bid
./scripts/dorothy gold inspect --interval 1d --quote-type ask
./scripts/dorothy gold import input.csv --profile config/local/xau.local.toml
```

人工导入配置示例。供应商名称、价格规格、源时区、原始文件和授权证据由实际文件决定。CSV、JSON、Parquet 都使用同一列映射。JSON 包裹对象可指定 `record_key`。

```toml
provider = "vendor_alias"
instrument = "XAU/USD"
market_type = "spot_quote"
interval = "1h"
quote_type = "bid"
timezone = "America/New_York"
price_unit = "USD/troy_ounce"
price_scale = 1.0
volume_type = "unavailable"

[columns]
time = "open_time"
open = "open"
high = "high"
low = "low"
close = "close"

[license]
lawful_source = true
local_storage = true
private_research = true
local_display = false
acquisition = "填写官方文件取得方式"
evidence = "填写许可凭证引用"
```

授权证据保存在本地导入记录。合约、ETF 与 CFD 拒绝导入。未知量留空，tick 及提供商报价量分别建模。可显式标注供应商派生的 Mid；导入器不会根据单侧数据推算另一侧或 Mid。 `[calendar.week]` 按 `mon` 至 `sun` 配置一个或多个 `HH:MM-HH:MM` 会话，分段表示日内休市，支持跨夜。以日期为键的 `[calendar.overrides]` 记录假日、部分交易日或维护时段，空数组表示完全关闭。验证后的日历填写 `calendar.evidence`。缺少规则时标记 UNKNOWN；歧义或不存在的夏令时时点要求提供明确偏移。

原始文件 SHA256 与字段、时区、价格和权限配置对应。Bronze 原件不会覆盖既有来源，Silver 原子发布并记 SQLite 恢复日志，历史修订的旧 Parquet 单独保存。人工数据的本地接收时间作为保守可见时间。受保护 API 对当前人工作者本机展示权限另行检查。已有单日样本与新增数据的来源独立。
