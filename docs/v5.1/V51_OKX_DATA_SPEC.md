# OKX 公共行情、事件架构与数据就绪

白名单为 BTC-USDT、ETH-USDT、BTC-USDT-SWAP、ETH-USDT-SWAP。REST 仅使用固定 HTTPS 主机及显式公共 GET 路径，拒绝重定向。WS 仅使用 OKX 公共与 business URL，优先 `trades-all`。失败后重订阅 `trades`，并永久保留该来源的 `AGGREGATED_TRADES` 标签。独立订阅 `books`、`books5`、`bbo-tbt`。OI、Funding 仅用于对应永续。业务与公共连接独立，失败、回压和重连有证据。产品规则原报文、回执时间与哈希单独保存，Spot 数量为币，线性 USDT Swap 的币数量为张数乘 ctVal 与 ctMult，名义值为币数量乘价格。

## Bronze、Silver 与 Gold

- Bronze 不可变 gzip JSONL，记录原始 UTF-8/二进制帧、SHA-256、来源、会话、接收 UTC 和原始顺序。
- Silver 为带类型的 Parquet，记录产品、频道、事件 UTC、接收 UTC、规则和原始 SHA，载荷保留 normalized Decimal 字符串。全深度用于盘口校验，供研究的盘口快照保留前 20 档。
- 先写 Bronze/Silver，再发布哈希回执。数据耐久时间单独记录，只有已提交清单进入回放搭建。中断留下的孤立文件可计数，正常读取跳过它们。校验发现篡改时阻断。
- `books` 按快照及 prevSeqId/seqId 重建；回退、跨序、交叉、空边或校验失败使序列失效，直到有效快照。可用时执行非零 CRC 校验。`books5` 和 `bbo-tbt` 是独立快照，不补写 L2 增量历史。
- 5s、1m、5m、15m 都从成交事件独立按 UTC 左闭右开生成。无成交必须有连续订阅和覆盖证据。无覆盖记 `DATA_GAP`，还有未到截止的 `BAR_PARTIAL`。交易数量、基币量、USDT 名义量以及主动买卖分开存。已确认的 OKX 分钟 K 线只用于重叠时的交叉核查。

## 实际数据就绪

笔记本对四个产品的产品规则请求分别返回一次 ConnectTimeout、三次 ConnectError。18 秒 WebSocket 尝试收到 0 个行情/订阅帧，记录 4 次连接失败；程序触发降级，未收到 `trades` 订阅确认。此次没有真实盘口、OI、Funding 或任一周期的有效行情。合成数据验证了断序和降级路径。

OKX 历史逐笔 REST 的文档窗口为近三个月。历史下载命令仅归档真实接收时点，标记 `PIT_UNPROVEN`。本次没有确认本地可用回放区间。现时 REST 订单簿快照无法恢复历史 L2，历史 OHLCV 不能生成逐笔、盘口 OFI 或 microprice。[OKX API 文档](https://www.okx.com/docs-v5/en/)
