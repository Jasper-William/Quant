# DOROTHY V4 跨设备交接

V4.5 起，周一从 [main](https://github.com/Jasper-William/Quant/tree/main) 的同 SHA [CI](https://github.com/Jasper-William/Quant/actions?query=branch%3Amain) 已核验提交接续。

历史交付记录为 2026-12-05 的 V4.2–V4.4 堆叠分支，旧设备验收以 [草稿 PR #11](https://github.com/Jasper-William/Quant/pull/11) 的核验 SHA 为基线。其历史依赖分别为 [V4.3 PR #10](https://github.com/Jasper-William/Quant/pull/10)、[V4.2 PR #9](https://github.com/Jasper-William/Quant/pull/9) 和 [V4.1 PR #8](https://github.com/Jasper-William/Quant/pull/8)。本机回归 169 通过。V4.1 原版写出的隔离账本经 SQLite backup 后可以由 V4.4 验证和暂停，现金与持仓保持一致。具体验收待办公室设备。 [最新 CI 状态](https://github.com/Jasper-William/Quant/pull/11/checks)

## V4.1 原始交接

2026-12-04 北京时间。开发仓库为私有 `Jasper-William/Quant`，默认分支 `main`。V4.1 使用 `codex/v4-1-micro-quant`，目标基线为 `codex/v4-quant` 的 `f3473e5fc08b9ba3acbfe87cbe9c9d91fa002bda`。V4 PR #7 依赖 V3 PR #6，向下依赖开放的 PR #1–#5。V4 分支包含 `main` 的 `74ac0e44fe2bde820ace57c2a0b5a17edc484f9a` 并领先 16 个提交。[基线 PR](https://github.com/Jasper-William/Quant/pull/7) · [基线 CI](https://github.com/Jasper-William/Quant/actions/runs/47308887276)

笔记本为 macOS arm64。以 GitHub 的 Git 对象恢复完整历史，按对象哈希核对 30 个提交、261 个文件对象、30 个根树，`git fsck --full` 通过。原项目目录含独立空 Git 工作区，新副本在其下独立开发。锁定 Python 3.12.16、uv 0.13.12。基线自动测试 115 通过。V4.1 测试及证据见 [集中验收](MICRO_QUANT_REPORT.md)。[开发分支 CI](https://github.com/Jasper-William/Quant/actions?query=branch%3Acodex%2Fv4-1-micro-quant)

本轮全量回归 151 通过，0 失败、0 跳过。隔离浏览器和锁定依赖审计完成。首阶段提交 `e133a2bb32d44e2ada1a94347735a5757bf8c855` 已同步，锁定测试与 [分支 CI](https://github.com/Jasper-William/Quant/actions/runs/47329963251)、[PR CI](https://github.com/Jasper-William/Quant/actions/runs/47333757127) 通过。开发成果叠加于 [草稿 PR #8](https://github.com/Jasper-William/Quant/pull/8)。本文件随交付提交发布，精确头部以 Git 引用及最终交付消息为准。[当前 Checks](https://github.com/Jasper-William/Quant/pull/8/checks)

## 2026-12-07 在 Mac mini 接续

1. 在现有副本执行 `git status --short --branch`、`git branch -vv` 和 `git fetch origin --prune`，记录本地修改及未推送提交。若使用独立验证目录，先确保目标目录不存在。
2. 核对交接时提供的完整 SHA 与远程 main 一致，打开同 SHA 的 CI。用 `git worktree add --detach <新验证目录> <核验后的完整SHA>` 检出。原工作区只有干净且可快进时才允许按原分支适用的快进规程同步。
3. 在验证目录运行 `uv sync --locked --python 3.12.16` 和 `.venv/bin/pytest -q -ra`。使用仓库内独立 fixture 建一个临时工作目录，供本机回环 API、Terminal 和账本验收。

   ```sh
   fixture_parent="$(mktemp -d)"
   export DOROTHY_TERMINAL_TEST_HOME="$fixture_parent/home"
   .venv/bin/python tests/terminal_browser_fixture.py "$DOROTHY_TERMINAL_TEST_HOME"
   DOROTHY_HOME="$DOROTHY_TERMINAL_TEST_HOME" .venv/bin/python -m uvicorn dorothy.api:create_app --factory --host 127.0.0.1 --port 18765
   ```

   另一个终端指向同一夹具目录运行 `node tests/terminal_browser.mjs`，随后关闭本次前台进程。运行夹具前确认当前 shell 无旧的 `DOROTHY_STORAGE`、`DOROTHY_BACKUPS` 和交易或数据源凭据。使用已有的项目配置及 TLS 许可流程时仍以办公室设备状态为准。
4. 核查现有 V4 实验、行情库、生产服务和备份。Micro 模拟采用独立 schema v2，使用 `.runtime/micro-quant/ledger.sqlite3`，生产行情及 V4 的文件账本无需 schema 迁移。已存在首阶段的 Micro v1 账本时先保留一致性副本。在独立临时工作目录先运行 `dorothy micro migrate`，比对原流水和投影。只在此副本核对通过并取得生产迁移授权后才对运行账本使用 `dorothy micro migrate --apply`。随后用 `dorothy micro validate` 再验证事件、净值、持仓和待成交。隔离测试已验证 dry-run 的数据库字节不变，迁移后原始事件与余额一致。禁止用新账户替换旧余额。
5. 初次隔离启动可使用现金会话。实时市场能力依赖已核验规则、数据许可及本机已对账的公开回放，状态见集中报告。生产服务切换、备份目标、FileVault、重启及生产数据迁移独立验收。

回滚时停止本次新启动的独立 API，保留新账本和只读验证记录，继续使用原服务和原数据。若已获后续生产切换授权且遇到故障，按既有备份恢复规程从验证过的升级前快照恢复到独立目标，校验后再决定是否切换。[既有备份规程](BACKUP_RECOVERY.md)

GitHub 和源码 ZIP 用于工程交接。生产行情、模拟账户状态、密钥、配置、日志、备份和独立介质均留在运行设备。

## V4.2 后端加固接续

2026-12-05 从 PR #8 的 `6667358dcad43b97633eaf57619e254570c68a80` 建堆叠分支 `codex/v4-2-quant-hardening`。依照上文在独立工作树恢复锁文件。升级前用 SQLite backup API 建账本副本，再运行 `dorothy micro validate`，记录事件数与期末现金。V4.2 数据库结构仍为 v2，新事件标记算法版本，原事件重放合同保留。产生 V4.2 事件后，使用升级前账本快照与原源码回滚。Mac mini 状态为 DEFERRED_MAC_VALIDATION。 [加固报告](V4.2_HARDENING_REPORT.md)

## V4.3 公开档案与时点

V4.3 依赖 V4.2 [PR #9](https://github.com/Jasper-William/Quant/pull/9)。新格式复用写锁和 Bronze，Gold 新建独立研究快照目录，无生产数据库 schema 迁移。Git 工作树只有代码和文档。Mac mini 复制任何档案前需核对许可与校验和，先在隔离根目录用 `dorothy research data-readiness` 和 `pit-regime` 复验。 [实际覆盖](V4.3_DATA_REPORT.md)

## V4.4 策略研究交接

依次检出 V4.2、V4.3、V4.4 的已审提交或最终交付 SHA。V4.4 以 V4.3 的 `ee4a2740` 为父级，不要求在原工作区切换。研究使用隔离快照与账本副本，持久化预注册回执。运行 `dorothy research validation-register <协议.json> --code <核验SHA>`，再运行 `dorothy research validation-evaluate <回执ID>`。生产 SQLite 及行情服务无需迁移；Micro 原账本升级前依旧保留一致性副本。 [策略验证](V4.4_STRATEGY_VALIDATION_REPORT.md) · [准入门禁](TRADING_DESK_GATE_REVIEW.md)

## V4.5 Project A 离线研究

V4.5 研究源头为 [已有本地交付提交](https://github.com/Jasper-William/Quant/commit/31ac614b6fc34d387bdac755d5db6a5aaba7f37f)，继承 V4.4 PR #11。仓库整合保留原提交流水。当前工程交接以 main 的 CI 为准，旧 PR 的 CI 只适用于对应旧版 SHA。

Git 中保留 V4.5 提交历史、冻结预注册和时间边界。本机 `.runtime/v4_5` 研究结果和原始快照单独核验与交接。私有数据迁移和研究数据复制需分别核实来源与校验和。周一在办公室设备建立隔离工作树及环境，运行锁定依赖测试。按 V4.5 复现手册校验清单并写入一个新运行目录。原生产账户、行情数据库、服务设置与凭据无需参与。主研究结论为 `INCONCLUSIVE`，继续保留实盘禁用。[完整报告](v4.5/V45_FINAL_REPORT.md) · [复现手册](v4.5/V45_REPRODUCIBILITY.md)

## V5.0 Evidence Engine 接续

保留 V4.5 冻结文件和所有本机旧账本。先在独立副本检出 GitHub main 核验提交，完成锁定测试和 V5.0 只读检查。V5.0 使用独立研究根，原生产库无迁移步骤。正式 T0、FileVault、异盘恢复及服务切换仍待独立验收。[操作与复现](v5.0/V50_REPRODUCIBILITY.md)

## V5.1 短周期研究接续

Git 分发工程文件、配置和过程说明。办公室设备先在独立工作树上核验最新提交与依赖，隔离目录继续验收四个 OKX 产品，保持 V5.0 正式证据与运行目录隔离。笔记本公共连接验证未取得行情数据，Mac mini 状态为 `DEFERRED_MAC_VALIDATION`。[V5.1 操作与验收](v5.1/V51_OPERATIONS.md)

## V5.1.1 Mac mini 接续

在 Mac mini 用同一 main、Python 声明和锁文件。按 PATH 定位 uv，运行 `uv sync --frozen`、`system doctor` 和离线兼容测试；需要公共代理时通过本机配置选择系统代理或显式 HTTP/HTTPS 代理。确认网络、时钟和磁盘后，在独立数据根运行 `capture-session --minutes 30`。MacBook 的原生与 Rosetta 测试是双架构代码证据，办公室设备仍为 `MAC_MINI_HARDWARE_NOT_VERIFIED`。[设备命令与边界](v5.1.1/V511_DEVICE_COMPATIBILITY.md)
