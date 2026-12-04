# DOROTHY FACTOR ENGINE V1.0

因子引擎读取 Binance 现货 BTC/USDT 的 Silver 日线和小时线，计算收盘时点已知的 18 个基础因子，并将不可变快照发布到 Gold。引擎通过现有 `dorothy` 入口运行。黄金和宏观可在未来实现独立输入适配，前者需要获准的报价数据和交易日历，后者需要可验证的发布及修订时点。

## 命令

```sh
./scripts/dorothy factor list
./scripts/dorothy factor list --factor roc
./scripts/dorothy factor calculate --interval 1h --factor sma --factor rsi
./scripts/dorothy factor calculate --interval 1d --start 2021-12-03 --end 2026-12-02 --rebuild
./scripts/dorothy factor inspect --interval 1h --limit 5
./scripts/dorothy factor validate --interval 1h
./scripts/dorothy factor preregister --interval 1h --hypothesis "预先定义的研究假设"
./scripts/dorothy factor evaluate --interval 1h
./scripts/dorothy factor report --format markdown
```

`calculate` 默认计算当前配置的全部因子，从可用历史起点预热。显式日期为包含首尾的 UTC 开盘日期，日期区间同时限定预热原点。可用 `--as-of 2025-01-01T12:00:00Z` 截至非未来的 UTC 时刻。相同规格与输入版本返回原快照。已有快照传入 `--rebuild` 时执行完整重算和逐值比较，变更日期、参数或输入版本会产生新快照。读命令默认选最新发布的快照，`--snapshot <SHA256>` 可锁定历史版本。计算返回快照 ID，检查默认返回清单，指定 `--limit` 后显示有限行数。

`--config` 放在子命令前，例如 `dorothy factor --config config/local/my-factors.toml calculate`。命名实例可并存，覆盖默认同名实例时沿用其 ID。自定义配置可通过以下方式增加一个实例。

```toml
[factors.rsi_7]
id = "rsi"
window = 7
```

默认参数见[因子字典](FACTOR_DICTIONARY.md)。新增算法时创建 `Factor`，提供输入、参数、预热、输出与无未来依赖的计算函数，通过 `Registry.register()` 注册，再将 registry 传给 `selections()`。核心存储与评价通过注册记录获取计算函数和输出字段。计算语义改变时提升因子版本，Gold 格式或评价语义改变时提升对应版本。目录使用规范化参数和版本的哈希，同名实例的历史结果可以并存。

## 分层读写与恢复

1. 在统一 `writer.lock` 下读取 SQLite 分区索引，连接为只读。校对 Silver 路径、文件 SHA256、行数、主键、标准 Candle 模型和 Bronze 原始引用格式。Gold 清单保留完整分区及输入哈希，逐行保留原始引用、源数据版本及入库时间。
2. 仅使用 `quality_status=validated` 的 Binance 现货成交柱，记录 USDT 报价与 BTC 基础资产量。可见时刻为开盘加周期，`available_at_utc <= as_of` 后才可计算。遇到缺柱时启动新的连续片段。已知缺口与未知量保留为空或缺行。
3. 锁内比较兼容版本的分区清单并复用未变前缀。有限窗口只带入必要历史重算后缀。EMA、MACD、RSI、ATR、OBV 具有递归状态，受影响的连续片段从其起点重播以保证完全重算一致。很长的连续片段可能需要重播大部分输入。每次仍核验所选 Silver 分区，并发布一个完整快照。
4. 在 `storage/gold/factors/<interval>/<snapshot-id>/` 下存放 `bars.parquet` 与 `manifest.json`。Parquet 写到同一文件系统的临时目录，回读校验、同步文件和目录，再以目录重命名发布。进程中断留下的隐藏暂存目录不参与读取，重试可发布同一输入的结果；已发布文件校验失败会报错，需要从已验证备份恢复。Gold 不需要额外 SQLite 表。现有备份与采集共享同一把锁。
5. 用独立 DuckDB 内存连接读取指定 Gold 文件，配置本机查询资源限制和文件许可名单，关闭其它外部访问。Polars 处理 Parquet 与时序，NumPy 用于滚动、递归和统计计算。因子 CLI 无需载入 `.env`。

Gold 的 `computed_at` 表示计算时间，`ingested_at` 表示本地历史数据入库时间。归档研究按理论收盘边界对齐信号，历史供应商首发延迟及修订可见时点仍无法从当前 Silver 重建。

## 评价与复现

```sh
./scripts/dorothy factor calculate --interval 1d --momentum-study
./scripts/dorothy factor calculate --interval 1h --momentum-study
./scripts/dorothy factor preregister --momentum-study --hypothesis "过去相对动量与后续收益有统计关联"
./scripts/dorothy factor evaluate --momentum-study
./scripts/dorothy factor report --experiment <实验SHA256>
```

复现实验时可通过 `--snapshot-1d` / `--snapshot-1h` 指定报告里的两个 Gold ID。`evaluate` 记录每个已声明的因子输出、预测期和数据段，包括不可估计的格子。实验 JSON 保存在 `storage/gold/factors/experiments/`，以数据快照、评价配置和评价版本寻址。JSON 包含原始及校正 p、HAC 带宽、分组边界、前瞻收益分布摘要、同距自相关和每个滚动窗口。重新提交相同实验规格读取原记录。详情见[首轮真实研究报告](FACTOR_RESEARCH_REPORT.md)。

- 默认 60% / 20% / 20% UTC 时间切分。信号及未来标签的终点必须落在同一数据段。目标需要全段连续的 K 线。验证和样本外沿用训练因子的分位阈值。重复阈值可能留下空组。
- 每段分别在时间轴上计算 Pearson 和平均秩 Spearman。显著性来自标准化单变量回归的 Bartlett HAC sandwich 标准误，非重叠和重叠样本使用相同的真实时距。缺行的分数在协方差求和中按无观测处理。双倍带宽报告敏感性。
- Holm 按数据段校正，族覆盖同次评价所声明的全部频率、因子、预测期和两种相关统计量。不可估计的检验仍计入族规模。滚动窗口步长为窗口的四分之一，窗口末端剔除越界标签。ICIR 由对应非重叠窗口 IC 的均值除以样本标准差，未年化。
- 首轮组合的参数先于研究读取固定，三段结果全部记录。后续参数研究应使用训练和验证，参数冻结后另用未参与选择的样本外区间。现有历史覆盖及输入版本详见实验清单。

## V1.1 研究规范

当前评价是**单资产时间序列 IC**，沿 BTC/USDT 的不同时间比较信号与未来收益。因子自身的自相关单独报告。横截面研究使用 `CrossSectionalEvaluator` 接口预留的同一时点多资产输入，需先校对资产池和各资产数据可见时间，再分别计算逐时点截面 IC。

18 个同源价量指标进入冻结期。后续优先研究资金费率、持仓量、宏观和链上等异源信号。每次新评价前，使用 `factor preregister` 固定假设、Gold 快照和评价配置。建议在登记假设中写明方向、主要检验与排除规则。重复规格不能改写假设，既有 V1 实验仍可读取。用 `--snapshot` 固定指定快照可避免计算与评价之间自动选择到另一个版本。

实验记录的 `extensions` 留出净值、换手、成本模型和回测结果字段。当前记录中的这些字段为空。
