# Changelog

All notable changes to this project are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/), versioning: SemVer.

## [5.0.0] — 2026-12-14

### Changed
- Live exit geometry switched to target-price exits: TP1 (1.5R) closes 30% by reduce-only LIMIT at TP1, TP2 (2.0R) closes remaining 70% by LIMIT at TP2; if TP2 is not reached, the first return to TP1 after moving beyond TP1 flattens the remaining 70% (quote-tick monitor + 15m bar backstop); original SL stays, no breakeven move.
- Risk-control update (2026-12-14): rolling halt changed from 20 exit legs to **30 closed rounds** (one result per `_finalize_round`); halt when SL/loss round rate **>= 50%** (win rate <= 50%, boundary included), writing `/logs/halt.json`. Added PnL decay monitor parameters (30-round window, warn when rolling net PnL <= 0 USDT or peak-to-trough cumulative realized PnL drawdown >= 300 USDT; warning only, published in `runtime_state.json`). `research/monitor_guard.py` aligned to the same 30-round rule.
- Data lake volume backfill (2026-12-14): official OKX `history-candles` `vol` backfilled into the 4×1488 governed SMC-window parquets; volume parity vs OKX 1488/1488 exact per symbol; replay `volume_ratio` matches all 1288 live governed decisions at 2 decimals, vs 902/1288 before. Existing tape-derived `volume` was missing up to 3.01% in affected hours; full-bars factor check changed 10/5548 ready bars' 25-pt volume score and removed 2 BTC signals.
- Added rejected-signal shadow logger (`v5/deploy/rejected_signal_shadow.py` + `okx-rejected-shadow.service`) on VPS: logs `SIGNAL ... Gate Passed: False` candidates to `/opt/nautilus/logs/rejected_signals_shadow.jsonl` with bar-level v5 TP1/TP2/SL shadow outcomes and summary JSON.
- Added 5-hour VPS watchdog (`v5/deploy/watchdog_5h.py` + `okx-watchdog-5h.service`) started 2026-12-14 15:18:06 UTC, observing container/shadow services, errors, signals, trades, runtime state and rolling risk controls every 60s.
- 5h watchdog run completed (15:18:06Z-20:18:06Z): 301 polls, 0 container restarts, 24 signals (22 rejected, 2 gate passed), 22 shadow rows / 7 closed (mean -0.1643R), SOL and BTC shorts open with 0 closed rounds/PnL; known noise only (3 startup reconcile ERROR, 9 WebSocket WARN). Fixed shadow logger ANSI/nanosecond timestamp bug (`84e5ac0`) and future watchdog `_TRADE_RE` to capture `ENTRY CONFIRMED ON_ORDER_FILLED`.
- Added env-configurable account/OKX environment (`OKX_ENVIRONMENT`, `OKX_ACCOUNT_ID`) to v5 strategy, `--container/--log-dir` to shadow logger, and `NAUTILUS_BASE_DIR/OKX_SIMULATED` to snapshot server.
- Deployed parallel live dayuan instance (`nautilus-okx-live-dayuan`, account `OKX-DAYUAN-001`, OKX live environment) alongside demo instance; same v5 strategy/risk controls, separate logs/state; live shadow and read-only snapshot services active on port 8788.
- Critical sizing fix: verified OKX swap specs (BTC/ETH/SOL minSz=lotSz=0.01 contract, BNB minSz=lotSz=1 contract; BTC min order 0.0001 BTC); replaced integer `max(1, contracts)` sizing with USDT-equity/risk-budget derived fractional contracts aligned to lotSz, skip if below minSz; updated strategy, both VPS instances, declared specs in `v5/configs/okx_instrument_specs.json` and runtime_state. Demo open BTC 10-contract position rehydrated intact.
- Pending-entry timeout and exit cancellation now track Order objects and cancel via ClientOrderId; exit legs are matched by client order id (TP1/TP2 limit orders, flatten order).
- Dashboard and snapshot API updated to SMC v5; stats can be reset at cutover via `/opt/nautilus/logs/version.json` (`stats_since_utc`) filtering old fills/positions/funding and equity history.

### Added
- `v5/` versioned deployment artifact (`strategy/`, `configs/`, `deploy/cutover_reset.py`, `deploy/snapshot_server.py`, `dashboard/`, README).
- `v5/deploy/cutover_reset.py` to cancel pending orders, market-close positions, verify flat during version reset.

## [4.3.0] — 2026-12-15

### Added
- 看板左侧 `demo` / `live` 两个账户标签，对应 OKX-DEMO-001 与 OKX-DAYUAN-001 两套快照服务（8787 / 8788）。
- 看板新增页面：总览、策略、单策略详情（累计盈亏、回撤、月度盈亏热力图、按方向盈亏、交易记录）、交易记录（策略/方向/日期筛选与分页）、风险与归因占位页。
- 快照服务新增 `/analytics`（策略级指标、累计盈亏曲线、月度盈亏、交易列表）与 `/tickers`（OKX 公共行情），以及 `?account=` 对端代理。
- Vercel 函数支持 `account` 参数，并新增 `SNAPSHOT_URL_LIVE` / `SNAPSHOT_TOKEN_LIVE`。

### Changed
- 看板布局对齐 Quant-Performance-Dashboard 的面板划分，原有板块全部保留，面板文字中文化。
- 快照服务统一为单一版本：环境变量配置数据目录、OKX 模拟盘开关、版本统计起点。

## [4.2.0] — 2026-12-13

### Added
- qlib Alpha158 风格的 30+ 因子单轮挖掘（IS 2024-01..2025-06，OOS 2025-07..2026-12）。
- 因子 AUC/IC 评估、IS 80 分位过滤、IS/OOS 55/55 门禁检验。
- `research/factor_mining.py`、`mined_factors.csv`、`mining_report.md`。

### Findings
- 仅 `VMA5` 通过 IS AUC 初筛（0.528），OOS AUC 0.499，无样本外区分度。
- 过滤后 IS 47.6%、OOS 44.5%，未通过 55/55 门禁。
- 单轮挖掘不足；需要多轮 RD-Agent/AlphaGPT 搜索与新数据源。

## [4.1.0] — 2026-12-13

### Added
- 波动率/指数因子研究：DVOL-BTC/ETH、BVIV/EVIV、CMC20 日频因子（IC、分位、复合过滤）。
- 2024–2026 Binance 15m 长周期 Nautilus 回测（7,376 回合）。
- 成本/复利/滑点、月度 IS/OOS、自然年、蒙特卡洛分析。
- 滚动胜率停机与再训练门禁：`research/monitor_guard.py`。
- 独立多智能体审计（前视、费用、部分止盈、监控排序）并修复。

### Findings
- 净胜率 39.9%，毛 +42.5k，费用+滑点 -234.4k，净 -191.8k；复利权益归零。
- 36 个月中 0 个月满足 IS/OOS 双 55% 门禁；近 20 笔胜率 45%，触发停机。
- 因子过滤把净亏损从 -107k 收窄到 -7.3k，但胜率仍仅 41%。
- 结论：现有规则不足以覆盖成本，需要 RD-Agent/AlphaGPT 级别的新因子搜索。

## [4.0.0] — 2026-12-13

### Retained / Changed
- **保留分支 IF-1b**：TP1 触发时平掉 50% 仓位，剩余仓位止损移至保本，余仓持有至 TP2。
- **保留单标的 3 连亏冷却**：连续 3 笔亏损后暂停该标的 48 根 15m K 线（12 小时），到期自动解封。
- 实盘脚本回退到日志基线波动参数：止损 `1.5×ATR14`、回踩阈值 `0.50×ATR14`。
- 保留日志实测主参数：`risk_pct=1%`、`min_score=60/58`、`u_max=0.35`、`c_max=0.40`、`tp2_r=2.0`、`limit_offset=0.20×ATR`。

### Added
- 完整 NautilusTrader 回测/复现套件：因果特征复刻、冷启动对齐、信号逐 bar 对账、逐笔对齐、情景矩阵。
- CryptoHFTData 逐笔 → 15m 治理湖管线（原始层 / 治理层 / manifest / 不变量审计 / OKX 官方 K 线对账）。
- 逐笔与逐时 CSV 台账：`trades_detail_*`、`roundtrips_*`、`compare_*`、`compare_summary.csv`。
- 优化过程与参数溯源文档（README §5）。

### Results (reproduction window 2026-10-02 → 2026-10-15)
- 信号：151 个日志事件，严格一致 69（45.7%），方向一致 119（78.8%），门控一致 118。
- 冷启动：8 组 WARMUP 中 7 组完全一致（含启动瞬间未完成柱）。
- 保留分支回测：171 个持仓回合，净 **+8,064.34 USDT**，胜率 **58.11%**，最大回撤 **-6,262.01**。
- 逐笔匹配（±1 根 15m，按标的）：48/127 = 37.80%，方向 100%，出场原因 93.75%，入场价中位差 0.079 bps。

## [3.4.0] — 2026-12-13

### Added
- IF 情景矩阵：
  - IF-1a：TP1 = 1.5R 全额止盈 → 净 -3,888.38，胜率 45.24%，回撤 -10,679.78；
  - IF-1b：TP1 平 50% + 保本 → 净 +8,064.34，胜率 58.11%，回撤 -6,262.01；
  - IF-2：取消 3 连亏冷却 → 净 -4,839.70，胜率 36.74%，回撤 -13,264.30。

### Findings
- 冷却机制是正贡献：取消后收益转负、回撤接近翻倍。
- TP1 全额止盈会砍掉 2R 主浪；半仓 + 保本显著优于全额与不启用。

## [3.3.0] — 2026-12-13

### Added
- 运行时参数反推实验：`SL=1.64×ATR`、`pullback=0.55×ATR`。
- 对照回测：净 +1,258.42（基准出场）/ +1,561.32（IF-1b + 冷却）。

### Findings
- 校准后评分与 u 的绝对差中位数降为 0，但逐笔匹配未改善（40.16% vs 基准 42.52%）。
- 结论：校准只修正了特征标度，不解决 volume 漏捕与撮合差异。已回退，仅保留为对照。

## [3.2.0] — 2026-12-13

### Added
- `signal_parity.py`、`warmup_check.py`、`align_report.py`、`export_and_compare.py`。
- 治理数据与 OKX `history-candles` 逐根对账报告。

### Findings
- 4 标的 × 1488 根 15m，缺失 0；OHLC 99.0%–100% 精确一致，volume 16.3%–98.3% 一致。
- 信号方向一致 78.8%，严格一致 45.7%。

## [3.1.0] — 2026-12-13

### Added
- `data/ingest_okx_trades_15m.py`：CryptoHFTData 小时级逐笔 → 15m OHLCV 治理管线。
- 左开毫秒时间索引、zstd-7、row group 100k、五大数学不变量、缺陷清单、manifest。

## [3.0.0] — 2026-12-13

### Changed
- 依据 2026-10-02 → 2026-10-15 实盘日志反推并落地运行参数：
  - `min_score`：BTC/ETH/BNB 60、SOL 58；
  - `risk_pct`：1.0%（日志 `Risk Budget=$963.94 / equity $96,394.22`）；
  - `tp2_r`：2.0（127 笔开仓反推）；
  - `u_max/c_max`：0.35/0.40（日志出现 `C=0.400` 放行）；
  - `limit_offset_mult`：0.20×ATR（挂单价反推中位 0.203）。
- 归档参数（70 分 / 0.28 / 3.2R / 0.1%）保留为对照。

## [2.0.0] — 2026-10-31

### Added
- 归档版 `smc_live_trader_v2_archived.py`：4 资产事件驱动矩阵、Dirichlet 门控、
  组合并发协调器、60 根 REST 冷启动、孤儿仓接管。
- `LIVE_VS_BACKTEST_AUDIT_REPORT.md`、`MICRO_EXECUTION_ALPHA_EXPERIENCE.md`。

## [1.0.0] — 2026-10-02

### Added
- 初始 4 资产 SMC 趋势回踩策略，OKX Demo 实盘运行。
