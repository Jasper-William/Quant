# V5.1 Phase 0 架构审计

- 远端基线为 Jasper-William/Quant 的唯一分支 main，提交 `ef847b7919c0d1f685e67ceb88f6124d3c1616c9`。基线 CI 47603878955 成功，隔离依赖环境中 205 项 pytest 通过。
- 已检查旧工作树的未提交品牌改动。V5.1 独立检出远端基线，旧工作树保留。
- V4.1 已有强类型合约规则、受限 OKX 公共 GET、模拟账本及资金门禁。V5.1 复用公共请求约束和账本校验，单独处理实时原始事件、动态合约规则和执行窗口。
- V5.0 `research/attribution.py`、`research/forward` 与定时任务适用于既有日线研究，V5.1 使用独立运行目录、数据清单、风险模型和账本。DTS-001、V4.5 研究证据、OI 阻塞和 Residual Momentum 诊断状态沿用原记录。
- 核对了原有存储锁、原子写入、备份、调度器和 Terminal 的同源鉴权。V5.1 复用原子写入与账本事务，无生产调度入口。Terminal 使用现有只读鉴权边界。
- 当前笔记本为 Apple Silicon，审计时可用空间约 45 GiB，未在本机访问办公室生产数据。办公室 Mac mini 的运行负载和连续捕获验收为 `DEFERRED_MAC_VALIDATION`。
