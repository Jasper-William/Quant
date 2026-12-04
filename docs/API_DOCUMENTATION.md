# 本地 API

默认 http://127.0.0.1:8765。GET /health 返回最小存活状态，其他端点包括 /docs、/openapi.json 必须提供 Authorization: Bearer 密钥。密钥由 init 生成于权限600的 .env。

成功格式 {ok:true,data:...}，失败格式 {ok:false,error:...}。401 认证、422 参数、429 超限、500 内部错误。每分钟120个认证请求，每页1–1000条，偏移最多100000，最多读取配置上限天数。未显式指定日期时查询最近366天分区；历史研究请明确指定日期。区间按 UTC 日期包含两端。

端点：/system/status、/system/resources、/data/sources、/data/assets、/data/coverage、/data/quality、/market/ohlcv、/market/latest、/jobs/status、/jobs/history。数据质量返回最近后台审计结果，避免 HTTP 触发全盘扫描。任务历史 limit/offset 支持分页。

行情参数：instrument_id、interval、start、end、limit、offset、quote_type。黄金必须选择 DUKASCOPY:XAUUSD 和 bid 或 ask；BTC 默认 BINANCE:SPOT:BTCUSDT / trade。latest 仅表示已保存数据的最新闭合 K 线，不等于实时市场状态。

安全读取示例（在项目根目录执行，不打印密钥）：

```python
from dorothy.core import Settings
import httpx
s = Settings()
r = httpx.get('http://127.0.0.1:8765/market/ohlcv',
    headers={'Authorization': 'Bearer ' + s.secret('DOROTHY_API_TOKEN')},
    params={'start': '2026-11-30', 'end': '2026-11-30', 'limit': 24},
    trust_env=False)
r.raise_for_status()
print(r.json())
```

V1 无写接口、无 CORS 开放、无代理转发、无自定义 SQL；单一只读 Token，尚无多用户权限管理。/openapi.json 是经认证的标准 OpenAPI，/docs 返回入口说明。未绑定域名，未启用 Tailscale，未监听公网。


## V1.1.1 研究接口

受保护新增接口包括 `/data/futures/funding`、`/data/futures/open-interest`、`/data/macro`、`/data/macro/series`、`/data/gold`、`/research/factors`、`/research/experiments` 和 `/research/datasets`。列表提供返回时间边界、数量及分页信息。合约默认严格按时点过滤，`mode=historical` 仅供查看档案。宏观默认严格查询，`daily_estimates=true` 允许保守日频估算，`mode=archive` 查询全部存档版本。日期范围与行数沿用本机资源限制。

V2.0 增加 `/data/warehouse` 与 `/research/factor-series`，并提供同源 Terminal 会话及受保护数据查询。查询日期和页长仍受原系统设置限制。参见 [Terminal](TERMINAL.md)。

## Micro Quant 本机模拟接口

`GET /micro/status` 返回净值、资金、持仓与会话状态。 `GET /micro/events` 支持 `session`、`limit` 与 `before`，`GET /micro/history` 返回最近会话，`GET /micro/timeline?session=<会话ID>` 返回有上限的净值、回撤和敞口点。 `POST /micro/configure`、`POST /micro/start` 和 `POST /micro/session/{pause|resume|close|end|tick}` 要求 `X-Idempotency-Key`。 `POST /micro/preview` 接收最多两腿并返回当时风控结果。浏览器写请求须来自本机认证同源会话。本机脚本可使用项目 Bearer 认证。行情、合约规则、回放和研究由隔离 CLI 管理。
