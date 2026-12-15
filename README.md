# SMC_v4 — 4-Asset SMC Trend-Pullback & Evidential Volatility Matrix

NautilusTrader 事件驱动策略：OKX USDT 永续 **BTC / ETH / SOL / BNB**，15 分钟 K 线，
趋势回踩 + 成交量/收盘位置确认 + 狄利克雷主观逻辑不确定性门控 + 组合级仓位协调。

本仓库是该策略的 **v4 完整交付**：实盘程序、回测/复现套件、数据治理管线、逐笔对账与
优化过程文档。

> ⚠️ 仅用于研究与模拟盘。加密永续合约杠杆交易风险极高，历史回测与 Demo 结果不代表未来收益。

---

## 1. 版本与状态

| 项 | 内容 |
|---|---|
| 当前部署版本 | **v5**：目标价出场（TP1 1.5R 平 30%、TP2 2.0R 平剩余 70%、未到 TP2 首次回落 TP1 平剩余；不移动保本止损）；见 [`v5/README.md`](v5/README.md) |
| v4 保留版本 | **v4.0.0**：IF-1b（TP1 平 50% + 保本）+ 单标的 3 连亏 48 根冷却 + 1.5×ATR + 回踩 0.50 |
| 实盘入口（v4 基线） | `strategy/smc_live_trader_logparams.py` |
| 归档基线 | `strategy/smc_live_trader_v2_archived.py`（70 分阈值 / 0.28 门控 / 3.2R） |
| 回测引擎 | NautilusTrader（实盘目标 1.221，回测验证环境 1.219） |
| 数据源 | CryptoHFTData（OKX 永续逐笔）→ 15m 治理湖；OKX 官方 K 线对账 |
| 复现窗口 | 2026-10-02 01:25 UTC → 2026-10-15 11:12 UTC |

---

## 2. 策略逻辑

每个 15m 收盘触发一次完整决策链：

1. **在途挂单超时**：限价开仓单 3 根 K 线未成交则撤单；
2. **持仓管理**：止损 / TP1（v4 生效）/ TP2，市价 `reduce_only` 平仓；
3. **连亏熔断**：单标的连续 3 笔亏损 → 冷却 48 根 K 线（12 小时）；
4. **组合并发上限**：最多 4 个标的同时持仓；
5. **评分**：EMA20/50/96 趋势 + 放量 + CLV + ATR 区间 + EMA 回踩，满分 100；
6. **门控**：Dirichlet 证据分布，当前 v5 部署 `u ≤ 0.30`、`C < 0.30`、最大信度 ≥ 0.50（v4.1 旧值 `0.35 / 0.40`；是否回退见 2026-12-14 审计记录：暂不修改，先收集实盘样本）；
7. **仓位**：按自由保证金 1% 风险预算，`min(风险张数, 0.9×保证金/单张保证金, 500)`；
8. **成交确认**：仅以 `on_order_filled` 更新真实净持仓与状态机。

### 信号评分（100 分制）

| 因子 | 分值 | 条件 |
|---|---:|---|
| 纯趋势对齐 | 30 | `C > EMA20 > EMA50` 且 `C > EMA96`（空头镜像） |
| 放量扩张 | 25 | `vol > 1.30 × SMA20(vol)` 且实体 > 30% 振幅 |
| 收盘位置 CLV | 15 | `CLV > +0.35` / `< −0.35` |
| 波动率区间 | 15 | `0.45 ≤ ATR14/ATR50 ≤ 2.00`（多空同时加分） |
| EMA 回踩 | 15 | 影线距 EMA20 < `0.50 × ATR14` |

### 保留版本参数（v4）

| 参数 | 值 | 说明 |
|---|---|---|
| 标的 | BTC/ETH/SOL/BNB `-USDT-SWAP` | OKX 永续 |
| 周期 | 15m | 外部 K 线 |
| `min_score` | BTC/ETH/BNB 60；SOL 58 | 日志实测 |
| `u_max` / `c_max` | 0.30 / 0.30 | 预训练门控，IS 网格选择；旧值 0.35 / 0.40 |
| `risk_pct` | 1.0% | 自由保证金 |
| `tp1_r` / `tp2_r` | 1.5R / 2.0R | TP1 平 50% + 保本 |
| 止损 | `max(1.5×ATR14, 0.5%×价格)` | |
| 挂单 | 限价 GTC，`0.20×ATR` 回踩，3 根 K 线撤单 | |
| 熔断 | 3 连亏 → 48 根 K 线冷却 | 单标的独立 |
| 并发上限 | 4 | |

### 目录契约

- `ct_val`：BTC 0.01 / ETH 0.10 / SOL 1.00 / BNB 0.01；
- OKX ClOrdId 关闭连字符（纯字母数字）；
- 启动时从 OKX REST 预热 60 根 15m，并继承/接管已有持仓；
- 心跳每 5 分钟做孤儿仓接管与状态复位。

---

## 3. 数据管线（CryptoHFTData → 治理湖）

CryptoHFTData 没有 15m bar 端点，只有小时级逐笔 `trades`。管线：

1. 按小时下载 `okx_futures/{date}/{HH}/{symbol}_trades.parquet` 到
   `01_raw_lake/cryptohftdata/okx_futures/`；
2. 以 `trade_time` 左开 15m 分桶，聚合 OHLCV、quote volume、taker buy volume；
3. 写入 `03_governed_lake/v2_parquet_lake/crypto/futures_swap/{SYMBOL}/15m/{SYMBOL}_15m_consolidated.parquet`
   （zstd-7、row group 100k、左开毫秒索引）；
4. 审计五大不变量 + 缺失柱清单 + manifest；
5. 与 OKX `history-candles` 逐根对账。

本窗口结果：4 标的 × 1488 根，缺失 0，不变量全 PASS；OHLC 与 OKX 官方 K 线
99.0%–100% 精确一致。2026-12-14 已用 OKX 官方 `history-candles` 的 `vol` 补齐并由
`ingest_okx_trades_15m.py --verify-okx` 复核：4 标的 volume 均 **1488/1488 精确一致**；
重放 `volume_ratio` 对 1288 条实盘决策按两位小数 **1288/1288 命中**（补齐前 902/1288）。
逐笔 tape 的 `quote_volume` / `taker_buy_volume` / `trade_count` 仍为部分覆盖。

---

## 4. 复现与回测结果

回测严格按日志时序：初始 60 根预热（含启动瞬间未完成柱）、两次进程重启
（2026-10-06 10:00、2026-10-07 04:31）重放、限价单在下一根 K 线撮合、
市价平仓、Maker 0.02% / Taker 0.05%。

### 4.1 信号层

| 指标 | 结果 |
|---|---|
| 日志 SIGNAL 事件 | 151 |
| 严格一致（方向+评分+门控） | 69（45.7%） |
| 方向一致 | 119（78.8%） |
| 门控一致 | 118 |
| 冷启动 `WARMUP COMPLETE` | 8 组中 7 组完全一致（含未完成柱口径） |

### 4.2 逐笔层（±1 根 K 线、按标的）

| 情景 | 参数 | 回合 | 净 PnL | 胜率 | 最大回撤 | 入场匹配 | 方向 | 出场原因 |
|---|---|---|---:|---:|---:|---:|---:|---:|
| 基准 | 1.5 / 0.50 | 161 | +779.90 | 41.44% | -7,063 | 42.52% | 100% | 92.59% |
| IF-1a TP1 全额 | 1.5 / 0.50 | 189 | -3,888.38 | 45.24% | -10,680 | 41.73% | 100% | 83.02% |
| **IF-1b（保留）** | **1.5 / 0.50** | **171** | **+8,064.34** | **58.11%** | **-6,262** | **37.80%** | **100%** | **93.75%** |
| 取消冷却 | 1.5 / 0.50 | 196 | -4,839.70 | 36.74% | -13,264 | 41.73% | 100% | 90.57% |
| 对照校准 | 1.64 / 0.55 | 157 | +1,258.42 | 39.55% | -7,849 | 40.16% | 100% | 90.20% |
| 对照：IF-1b+校准 | 1.64 / 0.55 | 166 | +1,561.32 | 55.81% | -7,894 | 37.80% | 100% | 93.75% |

实盘审计口径：123 笔闭环、胜率 41.6%、扣费后净 **+$4,321.57**。

**结论：不能完整逐笔一一对齐。** 数据与因子层已高度可复现，剩余差异来自
volume 抓取缺口、运行时 ATR 标度（约为归档 1.1×）、以及 15m OHLC 合成 tick
与实盘逐笔撮合的差异。

### 4.3 波动率因子研究（2024–2026，Binance 15m）

对 DVOL-BTC/ETH、BVIV/EVIV、CMC20 合成日频因子，与 7,376 个回合的 20 笔滚动胜率做 IC、分位与过滤检验：

- 净胜率 **39.9%**；毛 +42,532，手续费 -149,721，2bps 滑点 -84,660，净 **-191,849**；
- 36 个自然月中 **0 个**同时满足 IS（1–15 日）≥55% 且 OOS（16–月末）≥55%；
- 因子 IC（未来 20 笔）：`CMC20_vol_20` **-0.115**、`DVOL_ETH_close` **-0.081**；
- 复合过滤把净亏损从 -107,189 收窄到 -7,291，胜率仅 39.9%→41.0%，**仍未达 55% 门禁**；
- 近 20 笔滚动胜率 45% → 触发停机规则；再训练门禁不通过。

单轮新因子挖掘（qlib Alpha158 风格）：仅 `VMA5` 通过 IS 初筛（AUC 0.528），但 OOS AUC **0.499**；
按 IS 80 分位过滤后 IS 47.6%、OOS 44.5%，**55/55 门禁不通过**。

完整报告：[`research/FACTOR_RESEARCH_REPORT.md`](research/FACTOR_RESEARCH_REPORT.md)；
挖掘脚本：[`research/factor_mining.py`](research/factor_mining.py)；
研究环境：[`research/ENVIRONMENT.md`](research/ENVIRONMENT.md)（qlib 0.9.7 + RD-Agent 1.0.0 已装）。
监控与再训练门禁：[`research/monitor_guard.py`](research/monitor_guard.py)（近 30 笔已平仓回合 SL/亏损占比 ≥50% 即胜率 ≤50% 停机；IS/OOS ≥55% 才允许复机）。

---

## 5. 开发与优化过程

| 阶段 | 内容 | 结论 |
|---|---|---|
| v1 | 4 资产 SMC 趋势回踩矩阵，狄利克雷门控 | 建立事件驱动状态机 |
| v2 | 归档版：score 70 / u,c 0.28 / TP2 3.2R / 0.1% 风险 | 归档代码，非日志运行版 |
| v3.0 | 从实盘日志反推运行参数：60/58、1%、2.0R、0.40 门控、0.20×ATR 挂单 | 参数层对齐 |
| v3.1 | CryptoHFTData → 15m 治理湖；OKX 逐根对账 | OHLC 高保真 |
| v3.2 | 冷启动/信号复现；发现 volume 漏捕与 ATR 标度差 | 方向 78.8%，严格 45.7% |
| v3.3 | 1.64×ATR / 回踩 0.55 校准实验 | 评分/u 中位差归零，但逐笔匹配未提升 |
| v3.4 | IF 矩阵：TP1 全额 / 半仓 / 取消冷却 | TP1 半仓最优；冷却显著降低回撤 |
| **v4.0** | **保留 IF-1b + 冷却 + 1.5/0.50** | **当前交付** |

> 每次实验的假设、结果与决策依据见 [`docs/OPTIMIZATION_LOG.md`](docs/OPTIMIZATION_LOG.md)；
> 数据契约见 [`docs/DATA_GOVERNANCE.md`](docs/DATA_GOVERNANCE.md)。

---

## 6. 目录结构

```
SMC_v4/
├── strategy/
│   ├── smc_live_trader_logparams.py   # v4 实盘程序（OKX Demo/Live）
│   └── smc_live_trader_v2_archived.py # 归档基线（对照）
├── backtest/
│   ├── smc_core.py                    # 因果特征/评分/门控复刻
│   ├── smc_backtest.py                # Nautilus 回测与情景
│   ├── warmup_check.py                # 冷启动对齐
│   ├── signal_parity.py               # 信号逐 bar 对账
│   ├── parse_live_log.py              # 实盘日志规范化
│   ├── align_report.py                # 逐笔对齐
│   ├── export_and_compare.py          # 明细 CSV + 实盘并排
│   └── make_report.py                 # 汇总报告
├── data/
│   └── ingest_okx_trades_15m.py       # 逐笔→15m 治理管线
├── reports/
│   ├── SMC_LOG_REPRO_REPORT.md
│   ├── compare_summary.csv
│   ├── signal_parity_pb0.50.json
│   └── warmup_parity.json
├── configs/
├── docs/
├── .env.example
├── .gitignore
├── CHANGELOG.md
└── README.md
```

---

## 7. 快速开始

```bash
# 1) 环境
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# 2) 配置
cp .env.example .env
#   DATABASE_ROOT=W:/database
#   CRYPTOHFTDATA_API_KEY=...
#   SMC_LOG=logs/DEMO_TRADING_SINCE_20261002_UTC0125.log

# 3) 数据（约 1.5 天 × 4 标的）
python data/ingest_okx_trades_15m.py --download --workers 8
python data/ingest_okx_trades_15m.py --build
python data/ingest_okx_trades_15m.py --verify-okx

# 4) 复现
cd backtest
python warmup_check.py
python signal_parity.py
python smc_backtest.py --scenario tp1_partial --suffix tp1_partial
python parse_live_log.py
python align_report.py --suffix tp1_partial
python export_and_compare.py
python make_report.py
```

> `DATABASE_ROOT` 默认 `W:/database`。所有脚本均可通过环境变量覆盖路径。

---

## 8. 已知限制

- CryptoHFTData 逐笔存在小时级漏捕，volume 因子（25 分）会受影响；
- 实盘日志的运行时 ATR 标度与归档代码不同（反推约 1.1×），精确 SL 无法从日志完全还原；
- 回测用 15m OHLC 合成 tick，无法复现 bar 内先触 SL 还是 TP 的顺序；
- OKX Demo 的撮合与真实 OKX 生产环境仍可能有差异。

## 9. 实盘运维、停机与再训练

### 9.1 冻结参数

`strategy/frozen_params.py` 保存本版本的不可变参数，并在 import 时执行 `validate()`。
修改参数不是改这个文件，而是新增 `FROZEN_VERSION`，重跑第 9.3 节的全部门禁，再重新部署。
当前版本 `v4.1.0-dirichlet-pretrained-0.30`。

### 9.2 撤单、平仓、停机

| 触发 | 动作 |
|---|---|
| 限价开仓 3 根 15m 未成交 | 撤单，不追价 |
| 价格触及止损 | 市价 `reduce_only` 平仓 |
| 触及 TP1 | 平 50%，剩余止损移到入场价 |
| 触及 TP2 | 平剩余 |
| 单标的连续 3 笔亏损 | 该标的冷却 48 根 15m，期间不开新仓 |
| 近 30 笔已平仓回合 SL/亏损占比 ≥ 50%（胜率 ≤ 50%，含边界） | 自动撤单、全部平仓、写 `/logs/halt.json`、停止开仓；重启检测到该文件仍拒绝启动，直到再训练通过并删除 |
| 账面 PnL 衰减监控（30 回合滚动净 PnL ≤ 0 USDT 或累计已实现 PnL 峰值回撤 ≥ 300 USDT） | 记录 `PNL DECAY WARNING` 并把参数/标志写入 `runtime_state.json`；准备人工平仓、停机与离线重训练（不自动停机） |
| OKX 断线、持仓不一致、孤儿仓 | 先 REST 对账与接管；无法一致则停机 |
| 数据缺口、时间戳异常、异常滑点 | 停机并检查数据与执行链路 |

30 笔滚动胜率按**已平仓回合**计算（每回合只在 `_finalize_round` 记一次，不再按 TP1/TP2/SL 出场腿重复计数）；`STOP_LOSS` 或回合净 PnL ≤ 0 计为亏损。停机后只有第 9.3 节门禁全部通过才允许复机。手动在 OKX 外部市价全平会被 5 分钟心跳识别并清零 `in_position`，但不会计入滚动胜率/PnL 状态，且可能遗留 TP1/TP2 挂单；需要继续交易时建议重启容器或手动撤销残留挂单。若已触发 `/logs/halt.json`，手动平仓不会解除 `halted`，必须删除 halt 文件并重启容器才会重新启动。

### 9.3 再训练的标准工作范式

1. **冻结数据**。15m OHLCV，2024-01-01 到当前；治理湖不变量、缺失柱、OKX 逐根对账全部通过；训练、验证、测试按时间切分，禁止随机打乱与未来函数。
2. **特征与标签**。ATR14/50、ATR 比值、EMA20/50/96、成交量均线、回踩距离、CLV；特征按 bar 做横截面 z-score。标签用未来 1 到 2 根日线的收益，或策略回合的净收益。CMC20、DVOL、BVIV、EVIV 只能作为候选，本 session 的 CMC20 归因未通过显著性。
3. **狄利克雷门控**。由多空证据算 `b_bull`、`b_bear`，`u = K / S`，`C = 2·min(b_bull, b_bear) / (b_bull + b_bear)`。在 IS 上网格或校准 `u_max`、`c_max`，OOS 只验证，不回调。门控参数与特征一起冻结。
4. **因子挖掘**。RD-Agent 或 Alpha158 流程，因子必须做 IS/OOS、分位单调性、与现有因子的相关性检查。禁止只报前 20% 过滤后的胜率。
5. **模型训练**。qlib LGBM 或同级别模型，记录 IC、RankIC、ICIR、分位收益；滚动窗口或自然月 walk-forward，参数不跨窗偷看。
6. **上线门禁**。以下全部满足才可复机：
   - 全样本 IS 扣费净胜率 ≥ 55%；
   - 全样本 OOS 扣费净胜率 ≥ 55%；
   - 扣费后净盈亏 > 0，并额外承受 2 bps 单边滑点后仍 > 0；
   - IS ≥ 200 笔，OOS ≥ 50 笔；
   - 自然月或滚动窗口胜率不出现连续 2 个窗口 < 50%；
   - 蒙特卡洛 5% 分位净值 > 0；
   - 参数邻域扰动后指标不塌陷；
   - Demo 盘连续 20 笔实盘成交与回测方向、门控、盈亏符号一致。
7. **发布**。提升 `FROZEN_VERSION`，更新 `frozen_params.py`、README 和 CHANGELOG，打 tag，上传新策略文件与 `.env`。旧版本保留可回滚。

### 9.4 本 session 的预训练结果

| 窗口 | 最优权重 | IS 交易 | IS 净胜率 | IS 每笔净期望 | IS 置信下界 | OOS 交易 | OOS 净胜率 | OOS 每笔净期望 | bootstrap p |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 2026-10-01..11-07 / 11-07..12-14 | 10/26/31/11/22 | 536 | 53.54% | -17.89 | -69.32 | 575 | 54.96% | +2.45 | 0.9621 |
| 2026-01-01..10-10 / 10-10..12-13 | 48/18/22/7/5 | 2,683 | 51.81% | -9.91 | -20.74 | 948 | 53.38% | -8.76 | 0.491 |

两个窗口都是负期望。bootstrap p 值远大于 0.1，最优权重与噪声无法区分。10 月窗口的 walk-forward 1,111 笔、每笔 +7.13，36 个月只有 4 个月为正，在 3 个月窗口内只有 1 个月为正。

窗口缩短没有改善结论。样本从 2,683 降到 536，每笔标准误从 5.52 涨到 26，置信下界更差。

完整数据在 `research/retrain_oct/`。

### 9.5 已知边界

全样本毛胜率 56.29% / 57.51% 的参数版本，扣费后只有 51.37% / 53.90%，净亏 49,303 / 22,188。
胜率不能单独作为上线依据，必须同时看扣费净值与样本量。

压 TP 换胜率的完整教训和数据见 [`docs/LESSONS_TP_FITTING.md`](LESSONS_TP_FITTING.md)。


## 10. 看板部署

### 10.1 从 GitHub 导入

生产项目 `smc-v4-dashboard` 已连接 `jssyxd/SMC_v4`，Root Directory = `dashboard`，生产域名
`https://smc-v4-dashboard.vercel.app`。往 `main` 推送即自动部署，无需任何手动认领。

若需重建：Vercel 控制台新建项目，导入 `jssyxd/SMC_v4`，Root Directory 填 `dashboard`。

框架预设选 Other，Build Command 留空，Output Directory 留空。`dashboard/vercel.json` 已声明无构建，`api/` 下的函数会被识别为 Vercel Serverless Function。

### 10.2 环境变量

Settings → Environment Variables，加四个变量，Production 和 Preview 都勾。

| 变量 | 值 | 说明 |
|---|---|---|
| `SNAPSHOT_URL` | `http://45.124.64.89:8787` | demo 账户（OKX-DEMO-001）快照服务 |
| `SNAPSHOT_TOKEN` | 见下 | demo 快照服务的 Bearer token |
| `SNAPSHOT_URL_LIVE` | `http://45.124.64.89:8788` | live 账户（OKX-DAYUAN-001）快照服务 |
| `SNAPSHOT_TOKEN_LIVE` | 见下 | live 快照服务的 Bearer token |

`SNAPSHOT_TOKEN` 在 VPS 的 `/opt/nautilus/snapshot.env`，`SNAPSHOT_TOKEN_LIVE` 在 `/opt/nautilus-live-dayuan/snapshot.env`。值形如 `SNAPSHOT_TOKEN=<64 位十六进制>`，只填等号后面的值。

这两个 token 只授权读取快照接口。OKX 私钥留在 VPS，不会进 Vercel。

### 10.3 双账户与页面

左侧栏有两个账户标签 `demo` / `live`，切换时 URL 变为 `#/<account>/<page>`，页面用 `?account=demo|live` 调用接口。

- 总览：实时行情、KPI、账户权益卡片、多策略累计盈亏曲线、策略指标表、策略绩效曲线、回撤曲线、每日盈亏、按标的盈亏、平仓退出原因分布、持仓、挂单、最近成交（含已实现盈亏与净手续费资金费盈亏）、当前启用参数
- 策略：策略指标表，点击「查看详情」进入单策略面板（累计盈亏、回撤、月度盈亏热力图、按方向盈亏、交易记录）
- 交易记录：按策略、方向、日期筛选并分页
- 风险 / 归因：占位页，即将上线

### 10.4 部署后验证

```bash
curl "https://<你的域名>/api/status?account=demo"
curl "https://<你的域名>/api/status?account=live"
curl "https://<你的域名>/api/analytics?account=demo"
curl "https://<你的域名>/api/tickers?account=demo"
```

返回 JSON 即为正常。接口有 `/api/status`、`/api/history`、`/api/daily`、`/api/runtime`、`/api/analytics`、`/api/tickers`，未带 `account` 时默认 `demo`。

### 10.5 参数面板的数据来源

面板上的每个参数和退出原因占比都来自交易程序写出的 `/opt/nautilus/logs/runtime_state.json`，由 `SMCLiveStrategy._publish_runtime()` 写入，Vercel 函数只做转发。看板不自己计算任何策略参数。

`/api/runtime` 读不到文件时返回空结构，页面显示“交易程序尚未上报运行参数”，不会填占位数字。

## 11. 许可

内部研究项目，未授权不得用于对外募资或代客交易。
