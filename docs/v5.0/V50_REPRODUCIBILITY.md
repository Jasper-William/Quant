# V5.0 隔离复现

在干净工作树用现有锁和 Python 3.12.16 启动隔离验证。以下操作生成独立 REPLAY，全部行情为合成夹具。

```sh
uv sync --locked --python 3.12.16
env -u FRED_API_KEY -u DOROTHY_API_TOKEN -u DOROTHY_TERMINAL_PASSWORD .venv/bin/pytest -q -ra
umask 077
mkdir -p .runtime
root="$(mktemp -d .runtime/v50-replay.XXXXXXXX)"
.venv/bin/dorothy research forward-replay --repo . --root "$root" --isolated
.venv/bin/dorothy research forward-status --root "$root"
.venv/bin/dorothy research forward-step --root "$root" --dry-run
.venv/bin/dorothy research forward-report --root "$root" --save
.venv/bin/dorothy research forward-backup --root "$root" --target "$root-restore"
.venv/bin/dorothy research forward-verify --root "$root-restore" --anchor "$root-restore/checkpoint.json"
```

以下只登记正式协议和当前代码，写入保护状态为 NOT_STARTED 的本机回执。登记不访问数据。

```sh
.venv/bin/dorothy research forward-register --repo . --root .runtime/v5-forward
.venv/bin/dorothy research forward-verify --root .runtime/v5-forward
```

未来独立授权后才可在指定隔离环境调用 `forward-activate --isolated` 和 `forward-step --isolated`。启用表示预备，首个真实 BTC 合格决策后才冻结 T0。源准备、设备、独立锚点和持续运维仍须验证。不要把合成回放账本移到正式目录。生产数据库无需迁移。
