# DOROTHY TERMINAL V2.0

Terminal 是现有 FastAPI 同源提供的本机只读界面。静态 HTML、CSS 和 JavaScript 随 Python 包发布，图表在 Canvas 中按真实 UTC 标签绘制。服务继续绑定 `127.0.0.1`，生产 API Bearer 鉴权继续提供给原有 CLI 和 API 客户端。

## 本机运行

1. 在准备好的工程目录使用 `uv sync --locked --python 3.12.16` 安装该提交的本地依赖。
2. 在受保护的本机环境变量或 `.env` 设置 `DOROTHY_TERMINAL_PASSWORD`，至少 16 个字符，与 API Token 独立。凭据文件仅限当前用户访问。
3. 运行 `./scripts/dorothy serve`，访问 [Terminal](http://127.0.0.1:8765/terminal)。该端口已有生产 API 时，按运维变更流程另择维护窗口；独立副本可通过 `uvicorn dorothy.api:create_app --factory --host 127.0.0.1 --port 18765` 验证。

会话 Cookie 为随机不透明标识，具有 HttpOnly、SameSite=Strict 和限时有效性。登录及退出校验 Origin，浏览器只允许同源受保护的只读 API。口令及生产 API Token 不进入浏览器持久存储、页面源码和 URL。静态资源使用固定文件名单，无公网 CDN。校验、限流及数据存取保留在 FastAPI。网页只在本机 HTTP 回环使用。

## 页面

| 页面 | 实际接口与证据 |
| --- | --- |
| 总览 | 读 `/health`、`/system/status`、`/data/coverage`、`/data/sources`。CPU、内存、磁盘、备份数量、任务、质量及调度新鲜度来自接口。 |
| 比特币 | `/market/ohlcv`、`/market/latest`。现货 K 线与 BTC 量，UTC 日期范围、日小时分钟切换、分页、放大、十字光标及最近已收盘时点。 |
| 黄金 | `/data/gold`。真实 XAU/USD Bid/Ask 样本、来源、日历及采集限制，人工数据按已登记展示许可筛选。 |
| 合约 | `/data/futures/funding` 和 `/data/futures/open-interest`。归档、REST 统计及快照渠道独立，资金费率为单次结算比例，持仓量区分 BTC 和 USDT。 |
| 宏观 | `/data/macro`、`/data/macro/series`。六组序列、版本及严格/估算/归档查询，保留缺测。 |
| 因子 | `/research/factors`、`/research/factor-series`、`/research/experiments`、`/research/datasets`。显示注册表、选定快照因子曲线、既有实验和样本区间。 |
| 数据仓库 | `/data/warehouse`。按层统计文件体量，查询已有覆盖及数据质量；范围受保护接口限制。 |
| 系统监控 | `/system/status`、`/jobs/history`、`/data/quality`。显示真实运行状态、资源、备份数量及最近错误。 |

图表时间轴保留真实间距。缺测由数据质量状态以及空值呈现。研究界面使用既有评价结果，参数和实验执行入口留在 CLI。

## 验证

`tests/terminal_browser.mjs` 需要支持 WebSocket 的 Node 和本机 Chrome/Chromium。将 `DOROTHY_TERMINAL_TEST_HOME` 指向受保护的隔离测试目录，可通过 `DOROTHY_TERMINAL_URL` 指定该测试实例的回环 URL。CI 使用 `tests/terminal_browser_fixture.py` 创建合成隔离库。真实数据截图由 Mac mini 上的隔离还原副本生成。详见 [V2.0 集中验收](V2.0_RELEASE_REPORT.md)。

## V5.0 前向研究视图

沿用现有同源登录与回环服务。新增只读模拟组合、基准、归因和证据展示。[V5.0 指南](v5.0/V50_TERMINAL_GUIDE.md)
