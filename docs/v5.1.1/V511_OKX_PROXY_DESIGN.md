# Phase 1 · OKX 公共代理

保留既有 PublicOKX 请求、限速、白名单和响应大小限制。HTTPX 0.29.0 的 `Client(proxy=..., verify=True)` 和 websockets 17.4 的 `connect(proxy=..., ssl=...)` 均经锁定环境签名核验。REST 和 WS 接收同一版本化配置，允许独立代理，重连使用同一配置。默认 disabled。explicit 严格经指定代理。system 通过 Python 的系统代理发现获取 HTTP/HTTPS/WSS 转发配置，缺路由即阻断，除非明确许可无路由时直连。已选择的代理连接失败时直接返回诊断码。

优先级为命令 `--proxy-mode`、`ALETHEIA_OKX_*` 环境变量、未跟踪的 `config/local/okx.toml`、安全默认值。可通过 `--network-config` 选择本机配置。TOML 由顶层 `schema = 1` 与 `[network]` 组成。代理 URI 支持锁定依赖原生可用的 HTTP 和 HTTPS。凭据字段只留在本机设置，诊断仅给协议、脱敏主机和端口。TLS 必须校验证书。不会改变系统代理或证书。

使用短周期命令的 `network`、`test-rest` 和 `test-websocket` 检查。单次公共网络验证与离线回归分别记录。[HTTPX 代理](https://www.python-httpx.org/advanced/proxies/) · [websockets asyncio 客户端](https://websockets.readthedocs.io/en/stable/reference/asyncio/client.html)
