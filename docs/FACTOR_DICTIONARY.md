# 因子字典

`t` 为当前已收盘的 UTC K 线，`C/H/L/V` 分别表示收盘、最高、最低价和 BTC 成交量。除注明排除当前柱的公式外，滚动窗口包含当前柱。`sd` 为样本标准差，使用 `ddof=1`。最少柱数含当前柱，必须连续。所有因子版本初始为 `1.0.0`，可用时间为该柱开盘加周期。默认数值参数可在 TOML 中按实例覆盖。

| ID / 名称 | 类别 | 参数默认值 | 数学定义 | 输入及最少柱数 | 输出含义 |
| --- | --- | --- | --- | --- | --- |
| `simple_return` · Simple Return | 收益率 | 固定一周期 | `C[t]/C[t−1]−1` | C，2 根 | 单期收益，小数 |
| `log_return` · Log Return | 收益率 | `window=1` | `ln(C[t])−ln(C[t−n])` | C，n+1 根 | n 期对数收益 |
| `rolling_return` · Rolling Return | 收益率 | `window=20` | `C[t]/C[t−n]−1` | C，n+1 根 | 窗口累计收益，小数 |
| `sma` · SMA | 趋势 | `window=20` | `mean(C[t−n+1:t])` | C，n 根 | 移动均价，USDT |
| `ema` · EMA | 趋势 | `window=20` | `E[t]=E[t−1]+2/(n+1)×(C[t]−E[t−1])` | C，n 根 | 指数移动均价，USDT |
| `macd` · MACD | 趋势 | `fast=12`、`slow=26`、`signal=9` | `L=EMA(C,fast)−EMA(C,slow)`，`S=EMA(L,signal)`，`H=L−S` | C，趋势线需 slow 根，完整输出需 slow+signal−1 根 | 趋势线、信号线、柱值，USDT |
| `rsi` · RSI | 动量 | `window=14` | `100×W(gain)/(W(gain)+W(loss))`，`gain=max(ΔC,0)`，`loss=max(−ΔC,0)` | C，n+1 根 | 0–100，涨跌均为零时取 50 |
| `roc` · ROC | 动量 | `window=10` | `C[t]/C[t−n]−1` | C，n+1 根 | 相对价格动量，小数 |
| `momentum` · Momentum | 动量 | `window=10` | `C[t]−C[t−n]` | C，n+1 根 | 绝对价格动量，USDT |
| `atr` · ATR | 波动率 | `window=14` | `W(max(H−L, abs(H−Cprev), abs(L−Cprev)))` | H、L、C，n 根，片段首柱用 H−L | 平滑真实波幅，USDT |
| `historical_volatility` · Historical Volatility | 波动率 | `window=20`、`annual_days=365` | `sd(Δln C,n)×sqrt(年周期数)` | C，n+1 根 | 年化波动率，日线年周期数=annual_days，小时线=24×annual_days |
| `rolling_std` · Rolling Standard Deviation | 波动率 | `window=20` | `sd(Δln C,n)` | C，n+1 根 | 周期对数收益的样本标准差 |
| `obv` · OBV | 成交量 | 无 | `OBV[t−1]+sign(ΔC)×V[t]` | C、V，1 根初始化 | 片段内累计有符号量，BTC |
| `volume_ratio` · Volume Ratio | 成交量 | `window=20` | `V[t]/mean(V[t−n:t−1])` | V，n+1 根 | 当前量相对历史均量的倍数 |
| `volume_zscore` · Volume Z-Score | 成交量 | `window=20` | `(V[t]−mean(V,n))/sd(V,n)` | V，n 根 | 成交量标准分数 |
| `zscore` · Z-Score | 均值回归 | `window=20` | `(C[t]−mean(C,n))/sd(C,n)` | C，n 根 | 价格标准分数 |
| `bollinger` · Bollinger Bands | 均值回归 | `window=20`、`width=2` | 中轨 `SMA(C,n)`，上下轨 `SMA(C,n) ± width×sd(C,n)` | C，n 根 | 中、上、下轨价格，USDT |
| `price_deviation` · Price Deviation | 均值回归 | `window=20` | `C[t]/SMA(C,n)−1` | C，n 根 | 相对均价偏离，小数 |

EMA 和 Wilder 平滑用各自前 n 个有效观测的算术均值初始化。Wilder 平滑的更新权重为 `1/n`。OBV 在每个连续有效量片段的第一根从 0 开始。未知量传递到需要该观测的量因子，价格信号继续使用可用价格。预热不足、零分母及数值不可定义结果留空。简单收益、滚动收益和 ROC 在窗口相等时数学值相同，分别表示一周期收益、累计收益和相对动量。

Gold 单值因子列为 `f__<实例名>__value`。MACD 使用 `line`、`signal`、`histogram`；布林带使用 `middle`、`upper`、`lower`。六类因子的实际参数、输入与输出以 `dorothy factor list` 为准。
