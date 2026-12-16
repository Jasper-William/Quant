# ALETHEIA PIT 双时间轴设计规格

- 状态：设计规格（供后续实施任务使用），**未实现**。本文不改变任何研究定义、冻结配置或现有代码行为。
- 基线：`Jasper-William/Quant` `main` / `defe85df2f6488f12656b9dd5b0976d5c1c8af55`。下文所有路径与行号均取自该基线文件内容。
- 借鉴来源：Qlib PIT（point-in-time）数据库设计（`date`/`period`/`value`/`_next`、发布日与所属周期分离、修订版链式追加），Qlib 为 MIT 许可证；本文仅借鉴设计思想，未复制其代码，未引入依赖。
- 规范冲突说明：仓库 `AGENTS.md` 要求新分支使用 `codex/` 前缀、阶段完成时更新 CHANGELOG/PROGRESS、不用连接器逐文件写入替代 Git 同步。本任务由任务书明确指定分支 `agent/wave1-pit-spec`、文件边界为只新增本文件、经连接器推送开 PR；`AGENTS.md` 同时规定「用户本次明确授权的范围优先于默认工作流程」，故按任务书执行并在此明示冲突，不擅自扩大文件范围。

## 0. 结论先行与核心取舍

ALETHEIA 并非从零开始：基线已有三套局部 PIT 机制（研究记录 `point_in_time.py`、FRED/ALFRED 可用性策略 `macro.py`、funding/OI 可用时间字段 `funding.py`），以及采集帧的 `received_ms`/`available_ms` 纪律。缺的不是概念，而是**统一的双时间轴语义、跨数据源的版本链规则、以及 PIT 查询进入证据链的存证格式**。本规格把现有字段收敛为一套命名与规则，后续实施以增量适配为主，不推倒重来。

核心取舍三条：

1. **可用时间以「证据分级」而非单值存在**：严格可用时间（有发布证据）与估计可用时间（策略下限）分字段存储、查询时分模式（strict/estimate），沿用现有 `known_at`/`estimated_at` 语义。宁可 strict 查询返回空，不可用估计值冒充确证值。
2. **版本只追加、永不覆盖**：修订、撤回、迟到都以新版本行追加，旧版本保留；「当前值」是查询时按可用时间选出的视图，不是存储状态。借鉴 Qlib 的链式追加，但以 `(stream, period, revision)` 复合键 + `supersedes` 指针替代其文件级 `_next` 链，以适配现有内容寻址快照。
3. **历史数据不伪造可用时间**：无发布证据的历史行，可用时间留空（strict 不可见），是否回填估计值由所有者裁决（见 §7 Q1）；回填值必须标注为估计并记录策略版本，不得回写为确证值。

## 1. 双时间轴定义与现有字段衔接（验收 1）

### 1.1 定义

每条观测同时属于两条时间轴：

- **事件/周期时间轴**（`period_start` / `period_end`，瞬时事件两者相等或 `period_end` 为空）：数值所描述的经济事件或统计周期。例：funding 结算时刻、CPI 所属月份、合约规则生效区间。
- **可用时间轴**（`available_at`）：该版本数值最早能被决策者合法使用的时刻，定义为 `available_at = max(发布时间 + 发布滞后, 本地可证接收时刻的下界)`。其中「发布时间」是发布方宣称的发布时刻，「发布滞后」是发布到可获取之间的传播延迟；两者任一无证据时，`available_at` 的确证值为空，只能给出估计下限 `estimated_available_at`。

决策时刻为 `T` 的查询，只能使用 `available_at <= T`（strict 模式）或 `estimated_available_at <= T`（estimate 模式，须显式声明）的版本。事件时间早于 `T` 不是可用性的充分条件。

### 1.2 现有字段核查（基线证据）

任务书提及的 Bronze `ts_event` / `ts_init`：**在基线全仓检索无此字段名**（`grep -rn "ts_event\|ts_init"` 无命中）。现有等价语义分布在四处，下表为核实结果，本文不虚构字段：

| 现有字段 | 位置（基线） | 核实语义 | 对应本规格 |
|---|---|---|---|
| `Record.event_time` | `src/dorothy/research/point_in_time.py:33` | 观测事件时间；校验 `event_time <= received_at`（:46-47） | `period_end`（瞬时）/ 周期锚点 |
| `Record.received_at` | 同上 :34 | 本地接收时刻 | 接收证据上界，非可用时间本身 |
| `Record.known_at` + `availability_proof` | 同上 :35、:37、:48-51 | 有时间戳证据的确证可见时刻，须满足 `event_time <= known_at <= received_at` | `available_at`（确证） |
| `Record.estimated_at` | 同上 :36、:52-53 | 估计可见时刻，不得早于事件时间 | `estimated_available_at` |
| `Record.revision` / `identity` | 同上 :38、:64-66 | 版本标识，身份键为 `(stream, event_time, revision)` | 版本键（见 §2） |
| `visibility(mode)` / `as_of(...)` | 同上 :68-73、:76-94 | strict 只认 `known_at`；estimate 退回 `estimated_at`；同刻多版本报错 | 查询语义原型（见 §2.3） |
| Bronze sidecar `fetched_at` | `src/dorothy/storage.py:14-25` | 原始内容按 SHA256 内容寻址落盘（:15-19），sidecar 记 `sha256/source/reference/fetched_at`（:22） | 原始证据层；`fetched_at` 是抓取时刻，不是可用时间 |
| 采集帧 `received_ms` / `event_ms` | `src/dorothy/research/microstructure/events.py:123`、:164-166 | 本地接收毫秒与交易所事件毫秒分离，超前标 `CLOCK_SKEW` | 事件轴/接收轴天然分离 |
| bar `available_ms` | `src/dorothy/research/microstructure/bars.py:96`、:108、:146 | bar 仅当 `available_ms <= as_of_ms` 才入选；聚合可用时间为各分量最大值 | 可用时间的聚合规则原型 |
| Candle `open/close_time_utc`、`available_at_utc`、`ingested_at` | `src/dorothy/models.py:18-19`、:28、:32、:49-50 | 周期起止与可用时间分离；非 gold 来源要求 `available_at_utc > close_time_utc` | 周期轴 + 可用轴 |
| funding `event_time_utc`、`observed/estimated/available_at_utc`、`availability_precision/evidence` | `src/dorothy/funding.py:24-28`、:56-68 | 本地接收作可用上界（`local_receipt_upper_bound`），OI archive 标 `unknown`/`time_semantics_unverified` | 可用时间 + 精度/证据分级原型 |
| FRED `realtime_start/end`、`confirmed/estimated_available_at_utc` | `src/dorothy/macro.py:32-34`、:47-58 | ALFRED vintage 区间；确证可用 = 发布时刻与 vintage 次日门控取大；估计为策略下限且注释明示「never publisher timestamps」（:10-11） | 版本有效区间 + 双分级可用时间原型 |
| 规则 `receipt_ms` / `digest` | `src/dorothy/research/microstructure/events.py:148`、`store.py:253` | 规则回执时刻晚于帧接收时刻则规则不适用（`rule=None`） | 规则类数据的可用时间原型 |

结论：现有语义与本规格方向一致，衔接方式是**命名映射 + 补齐缺口**，不是改名重构。实施时保留现有字段名，在文档与查询层建立上表映射；是否做物理改名列入未决问题 Q7。

### 1.3 哪些天然满足、哪些需补可用时间

天然满足（采集时刻即合法可用下界，且已落盘）：

- 实时采集帧与由其聚合的 bar：`received_ms`/`available_ms` 已分离事件与可用（events.py:123、bars.py:96）。
- 规则回执：`receipt_ms` 已作适用性门控（events.py:148）。
- 本地实时接收的 funding/OI snapshot：`observed_available_at_utc` 为接收上界（funding.py:57-65）。

需补可用时间或证据分级（当前为空、为估计、或语义未核实）：

- funding/OI **历史回补**行：抓取时刻远晚于事件时刻，`fetched_at`/接收时刻只能证明「不晚于抓取时已知」，不能证明当时可用；须按 §3 保守假设给估计值或留空。
- `oi_archive`：现标 `time_semantics_unverified`、可用时间为空（funding.py:58-67），维持 strict 不可见，直至语义核实。
- 宏观序列：已有确证/估计双分级（macro.py:51-57），但覆盖序列仅 `POLICIES` 六条（macro.py:12-19），新增序列必须先登记策略，禁止无策略入研究集（现代码已报错，macro.py:29-30，应保留）。
- 交易所规则/费率/合约规格**变更历史**：现仅有采集期规则回执，无「公告时刻—生效时刻—本地获知时刻」三段记录，须新增（见 §3）。
- 一切以文件导入的历史数据（如 gold 手工导入）：导入时刻不是可用时刻，须由来源证据单独声明。

## 2. 版本与修订（验收 2）

### 2.1 存储模型（设计，非实施）

逻辑行 = 一个版本，字段：

```
stream        (venue, instrument, field, frequency)   # 沿用 point_in_time.py:60-62
period_start, period_end                               # 事件/周期轴
revision_id                                            # 版本标识，流内唯一
supersedes     revision_id | null                      # 指向被替代版本（链式追加）
status         ACTIVE | CORRECTED | WITHDRAWN          # 撤回以新版本表达，不删旧行
values         数值载荷
published_at   发布方宣称发布时间 | null
available_at   确证可用时间 | null                    # 对应 known_at
estimated_available_at  估计可用下限 | null           # 对应 estimated_at
availability_proof  证据引用（raw SHA / 回执 id）| null
received_at    本地接收时刻
raw_sha256     Bronze 原始内容哈希                      # 衔接 storage.py:15-22
policy_version 可用时间策略版本（估计值必填）
```

借鉴 Qlib 的对应关系：其 `period` ≈ 本规格 `(period_start, period_end)`，`date`（发布日）≈ `available_at` 的日期粒度退化，`_next` 链 ≈ `supersedes` 指针。差异：Qlib 以文件偏移链组织同一周期的多版本；ALETHEIA 已有内容寻址快照与 manifest（point_in_time.py:126-173），故用显式键与指针，不引入其文件格式。

### 2.2 追加与保留规则

- 修订版**追加新行**，`supersedes` 指向前一版本；旧版本永不修改、永不删除。`merge_vintages` 现行为（macro.py:62-72，按 ingested 顺序以新响应刷新 vintage 有效性）是内存视图合并，实施时不得演变为覆盖存储。
- 同一 `(stream, period)` 允许多版本共存；身份键沿用 `(stream, event_time, revision)`（point_in_time.py:64-66），重复身份键写入必须报错（现 `as_of` 已如此，:82-83），不得静默去重。
- 撤回（withdrawal）：追加 `status=WITHDRAWN` 版本，数值载荷为空或保留原值加撤回标记（二选一，见 Q4）；查询在撤回可用时刻之后返回「无值」而非回退到撤回前版本——回退会把已撤回信息重新喂给决策，属前视的一种。
- 重复发布（同值重发）：若数值与可用证据均未变，视为幂等重放，不产生新版本，但记录一次接收事件；若数值未变而可用证据增强（如估计升级为确证），追加新版本且仅更新可用字段，`supersedes` 指向旧版。
- 迟到数据（事件时间很早、可用时间很晚）：正常追加；其可用时间决定它能进入哪些决策时点的查询，不因事件时间早而获得「追溯可见」资格。
- 时间戳精度：存储保留来源原始精度并显式标注（毫秒/微秒/日）。日粒度来源（如 ALFRED vintage 日）转换可用时间时取**该日结束之后**的保守门控，沿用 macro.py:47、:51 的「vintage 次日」做法；禁止把日粒度时间当作当日零点可用。所有时间 UTC、带时区，沿用 `utc()` 校验（point_in_time.py:21-24）。

### 2.3 「as known at time T」查询语义与伪代码

语义：给定流集合、周期范围、决策时刻 `T`、模式 `mode ∈ {strict, estimate}`，对每个 `(stream, period)` 返回在 `T` 时刻**已可用且未被更新版本替代**的唯一版本；无可用版本则该周期缺失（不以未来版本填充）。

```
def as_known_at(rows, T, mode):            # 设计伪代码，非实施代码
    visible = {}
    for row in rows:                        # rows 为该流全部版本行
        t_avail = row.available_at if mode == 'strict' \
                  else (row.available_at or row.estimated_available_at)
        if t_avail is None or t_avail > T:
            continue                        # 尚未可用：不可见
        key = (row.stream, row.period_start, row.period_end)
        cur = visible.get(key)
        if cur is None or t_avail > cur.t_avail:
            visible[key] = row              # 取可用时间最晚的已可用版本
        elif t_avail == cur.t_avail and row.revision_id != cur.revision_id:
            raise AmbiguousRevision         # 同刻多版本：报错，不猜测
    return {k: v for k, v in visible.items() if v.status != 'WITHDRAWN'}
```

与现有实现的关系：`as_of`（point_in_time.py:76-94）已实现同一语义（strict/estimate、同刻冲突报错、与输入顺序无关），实施时以其为原型扩展周期区间与撤回状态，不另写第二套。聚合可用时间取分量最大值（bars.py:146、point_in_time.py:119 的 `available=max(...)`），多源拼接时同理：任一分量不可用，拼接结果在该时点不可用。

## 3. 数据源清单（验收 3）

下表「发布滞后/修订频率」仅填写有仓库证据者；无可靠证据者标**未知**并给保守假设，假设均为待核实项，不得当作确定数字引用。

| 数据源 | 事件/周期轴 | 发布滞后 | 修订情况 | 信息来源（仓库证据） | 保守假设（待核实） |
|---|---|---|---|---|---|
| 实时采集帧/bar（OKX 等） | 交易所 `ts` | 接收延迟实测门控（`max_lag_ms` 默认 3000，events.py:110） | 不修订；异常以状态标记 | events.py:123、:164-166；bars.py:96 | 无需假设，天然满足 |
| funding 历史（Binance USDⓈ-M） | `fundingTime` 结算时刻（funding.py:154） | **未知**（历史接口发布时间无仓库证据） | 是否事后修订**未知** | funding.py:22-34、:56-68 | 估计可用 = 结算时刻 + 1 个 funding 周期；strict 留空，直至取得发布证据 |
| OI history/snapshot | 采样时刻 | 未知 | 未知 | funding.py:33-34（`provider_sample_5m`/`provider_snapshot`） | 同 funding；snapshot 本地接收者以接收上界为确证 |
| OI archive | 标签语义未核实 | 未知 | 未知 | funding.py:58-67 明示 unverified | strict 永久不可见，直至语义核实 |
| 宏观 FRED/ALFRED | 观测期 + vintage 区间 | 策略下限（政策估计，非发布方时间戳，macro.py:10-19）；确证值需发布证据（:37-44） | ALFRED vintage 即修订版链 | macro.py:27-90；collectors.py:174-179 | 沿用现有策略下限为估计；无发布证据不升级确证 |
| 交易所规则/费率变更 | 生效区间 | **未知**（公告到生效的间隔无仓库记录） | 规则以回执 digest 版本化（events.py:148） | 仅采集期回执，无变更历史 | 可用 = 本地获知时刻（回执）；公告时刻无证据时不前推 |
| 合约规格变更（tick/lot/乘数等） | 生效区间 | 未知 | 同上 | store.py:253 规则构造 | 同规则变更；规格变更须与行情同流版本化，禁止用现行规格解释历史行情 |
| 手工导入历史（gold 等） | 来源声明周期 | 未知 | 来源决定 | models.py:16、:32 | 可用时间由导入时提交的来源证据声明；无证据 strict 不可见 |

新增数据源准入规则（设计）：登记事件轴定义、可用时间证据类型、修订行为、精度粒度四项后方可入研究集；缺任一项，strict 查询默认不可见。此规则与 macro.py:29-30「无策略报错」同构，应推广。

## 4. 证据链：PIT 查询存证（验收 4）

### 4.1 现状核查

仓库已有 Evidence Engine 账本：`src/dorothy/research/forward/ledger.py` 为追加式 SQLite 证据账本（:1），`Ledger`（:51）+ `Transaction.add(key, kind, when, payload, data_hash=..., reason=...)`（:176-195），行含 `event_time`、`data_hash`、`payload`、`prev_hash` 哈希链（:189）、`recorded_at`，checkpoint 含 `head_hash` 与 `anchor_status='LOCAL_HASH_CHAIN_ONLY'`（:198-205）。PIT 快照侧已有 manifest + 内容哈希：`snapshot()` 记录 `raw_sha256`、`parquet_sha256`、`code_sha`、行数与 strict 行数，`snapshot_id` 为 manifest 哈希（point_in_time.py:147-155），`read_snapshot` 回读校验哈希（:176-188）。

未核实处：账本 `kind` 的完整枚举与 PIT 查询是否已有现成 kind，本次未逐一核查全部调用方；实施前须核查，不得假设可直接复用某个 kind 名。

### 4.2 存证方案（设计）

每次进入研究结论的 PIT 查询，向账本追加一条事件（建议 `kind='pit_query'`，最终命名实施时核查后定），`payload` 至少包含：

```
query_id            幂等键（同 ledger key 语义，ledger.py:176 的 key）
decision_time_T     查询的 as-known-at 时刻
mode                strict | estimate
streams             查询的流与周期范围
policy_versions     所用可用时间策略版本集合
selected_versions   [(stream, period, revision_id, available_at, raw_sha256), ...]
result_hash         查询结果规范序列化后的 SHA256
code_sha            查询代码版本
queried_at          实际执行查询的墙钟时刻（与 T 严格区分）
```

`data_hash` 字段填 `result_hash`，与现有 `add(..., data_hash=...)` 接口对齐。复核方式：凭 `selected_versions` 的 `raw_sha256` 回 Bronze 取原始内容（storage.py:14-22 内容寻址），按 §2.3 语义重跑查询，比对 `result_hash`；任一版本行被改动都会使哈希或选择集不一致。`queried_at` 与 `T` 分离是关键：事后复核允许在任何时刻重跑，但选择集只能由 `T` 决定。

## 5. 迁移路径（验收 5）

分步实施，每步独立可回滚；本任务只交付设计，以下为后续任务的建议顺序：

1. **字段映射文档化**：把 §1.2 映射表落入数据字典，零代码改动。兼容性：无影响。回滚：删文档段落。
2. **版本行模型落地（新数据先行）**：新接入/新抓取的数据按 §2.1 写版本行；旧快照只读保留，查询层双读（旧快照视为单版本行，可用时间取其 `known_at`/`estimated_at`）。回滚：停写新模型，查询退回旧路径。
3. **规则/规格变更历史补录**：自实施日起记录公告/生效/获知三时刻；历史变更无证据者可用时间留空。回滚：该流 strict 不可见，不影响其他流。
4. **PIT 查询存证接入**：研究结论路径的查询统一走 §4.2 存证。回滚：停发新事件，旧账本只读可验（哈希链自洽）。
5. **历史回填（可选，所有者裁决）**：对历史行批量补估计可用时间，标注策略版本。回滚：按策略版本整批撤销估计值，确证值不受影响。

所有者裁决项：历史是否回填估计值（Q1）、estimate 模式可否进入正式研究结论（Q2）、撤回行数值载荷去留（Q4）。未裁决前默认取保守侧：不回填、estimate 不进正式结论。

## 6. 反例：设计如何阻断 lookahead（验收 6）

**反例一：修订后数据回测。** 某宏观指标 3 月初值公布、4 月修订上修。研究者 5 月用最新下载序列回测「3 月决策」，若按观测期取数，3 月决策会用到 4 月才存在的修订值，虚增信号质量。本设计下：初值与修订值是同一周期的两个版本行，修订版 `available_at` 在 4 月；`as_known_at(T=3月决策时刻)` 只能选初值（§2.3），且 §4.2 存证记录所选 `revision_id`，事后审计可发现任何绕过。现有 ALFRED vintage + `as_of_rows`（macro.py:75-90）已部分实现此阻断，本规格将其推广到全部数据源。

**反例二：未发布数据决策。** funding 结算时刻为 08:00，历史接口在 08:00 后某未知时刻才可查；回测假设 08:00 整点已按该 funding 值调仓，等于使用未发布数据。本设计下：历史 funding 行确证可用时间为空、估计可用为结算后一个周期（§3 保守假设）；strict 查询在 08:00 返回缺失，estimate 查询也须等到估计时刻之后，且存证标注 mode=estimate，结论不得冒充确证。本地实时接收的 funding 则以接收上界为确证可用（funding.py:57-65），与历史回补严格区分——同一数值、不同证据等级、不同可用时间。

**反例三（补充）：现行规则解释历史行情。** 合约 tick size 变更后，用现行规格重算历史订单簿价位。本设计下规则按生效区间版本化、可用时间为获知时刻（§3），历史时点查询只能选当时已获知的规则版本，与现行 `receipt_ms` 门控（events.py:148）一致并延伸到历史。

## 7. 未决问题（验收 7）

共 10 项。每项含影响、推荐选项、裁决者。裁决者「所有者」指 Calloway；「Doro」指验收方。

| # | 未决问题 | 影响 | 推荐选项 | 裁决 |
|---|---|---|---|---|
| Q1 | 历史行是否回填估计可用时间 | 决定历史研究样本 strict 可见范围 | 不回填确证值；估计回填须单独批准并标策略版本 | 所有者 |
| Q2 | estimate 模式可否进入正式研究结论 | 结论证据等级 | 不可；estimate 仅探索，正式结论 strict | 所有者 |
| Q3 | funding 历史发布滞后的确证证据从何取得 | funding strict 可见性 | 先以估计运行，另立任务核实交易所发布时间证据 | Doro |
| Q4 | 撤回版本保留原数值还是置空 | 审计可追溯性 vs 误用风险 | 保留原值 + WITHDRAWN 状态，查询层屏蔽 | Doro |
| Q5 | 同刻多版本冲突是报错还是按来源优先级裁决 | 查询可用性 vs 静默猜测风险 | 维持现有报错（point_in_time.py:92-93） | Doro |
| Q6 | 日粒度可用时间的门控取次日零点还是次日结束 | 宏观数据可用时刻差一天 | 沿用现有次日门控（macro.py:47、:51），不放宽 | Doro |
| Q7 | 现有字段物理改名为统一命名还是仅文档映射 | 改动面与回归风险 | 仅文档映射 + 查询层别名，不改存储字段 | 所有者 |
| Q8 | PIT 查询存证的 ledger kind 命名与是否复用现有 kind | 与账本现有调用方兼容 | 实施前核查 kind 枚举后新增 `pit_query` | Doro |
| Q9 | 版本行存储载体（Parquet 快照扩展 vs SQLite） | 查询性能与现有快照兼容 | 扩展现有内容寻址快照，不新建数据库 | 所有者 |
| Q10 | 规则公告时刻的证据来源（交易所公告抓取是否合规/可行） | 规则可用时间能否前于获知时刻 | 无合规证据前以获知时刻为可用，不抓取公告 | 所有者 |

## 8. 边界与非目标（验收 8）

- 本任务只交付本设计文档：**不实现**数据库、查询 API、迁移脚本，不写代码，不改现有模块、冻结配置与研究定义。
- 不对任何真实因子或策略作收益结论；文中反例为机制说明，非实证结果。
- 不引入新依赖；Qlib 仅借鉴设计（MIT），未复制代码。
- 实盘保持 `DISABLED`；本设计不涉及下单、私有账户 API 或真实采集。
- §3 中标注「未知/保守假设」的滞后与修订信息均为待核实假设，后续实施引用时必须保留标注，不得转述为确定事实。
- 后续实施须按 §5 分步、每步独立验收；Q1/Q2/Q7/Q9/Q10 未裁决前，相关步骤不得以默认假设推进到正式结论路径。
