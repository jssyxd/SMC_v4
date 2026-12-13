# 数据治理契约（SMC_v4）

本仓库的数据管线遵循 `dataBaseLake` 的 v2 治理标准。所有指标/K 线入库前必须通过
以下契约；不满足则拒绝入库并写入审计报告。

## 1. 目录与命名

```
{DATABASE_ROOT}/
├── 01_raw_lake/cryptohftdata/okx_futures/{YYYY-MM-DD}/{HH}/{SYMBOL}_trades.parquet
├── 03_governed_lake/v2_parquet_lake/crypto/futures_swap/{SYMBOL}/15m/
│   ├── {SYMBOL}_15m_consolidated.parquet
│   └── {SYMBOL}_15m_audit.json
└── 03_governed_lake/v2_parquet_lake/manifest/
    ├── cryptohft_okx_futures_swap_15m_manifest.json
    └── cryptohft_okx_futures_swap_15m_okx_parity.json
```

## 2. 时间索引

- 索引列：`timestamp`，`int64`，UTC Unix **毫秒**；
- 口径：**左开时间**（bar open）；
- 事件驱动消费时按 `timestamp + ΔT` 平移至右收（Nautilus `ts_event`）；
- 禁止前视：`bar.open + ΔT <= server_time` 才允许入库。

## 3. 必填列（K 线）

| 列 | 类型 | 说明 |
|---|---|---|
| `timestamp` | int64 | UTC ms，左开 |
| `datetime` | string | `YYYY-MM-DD HH:MM:SS` UTC |
| `open/high/low/close` | float64 | 正数 |
| `volume` | float64 | OKX 合约张数 |
| `quote_volume` | float64 | USDT 成交额 |
| `taker_buy_volume` | float64 | 主动买张数 |
| `trade_count` | int64 | 聚合逐笔数（溯源用） |

## 4. 五大不变量

1. 时间戳严格单调递增；
2. 无重复；
3. `high >= max(open, close)` 且 `low <= min(open, close)`；
4. 价格 > 0；
5. `volume >= 0`。

另加：完整 15m 网格检查（缺口写入 `missing_bars_total` / `first_missing`），
**严禁插值补洞**。

## 5. 对账

- 治理完成后与交易所官方 K 线逐根对账（本项目使用 OKX `history-candles`）；
- 记录 `exact_match_counts` 与 `max_abs_diff`；
- OHLC 必须 ≥99% 精确匹配；volume 允许因 tape 漏捕存在缺口，但必须如实披露。

## 6. 存储规格

- Parquet + zstd level 7；
- row group ≤ 100,000；
- 文件内不写索引列（`index=False`）。

## 7. 元数据

每次构建生成：

- 每标的审计 JSON：行数、期望柱数、缺口、不变量、源文件数、时间范围；
- 数据集 manifest：窗口、标的、治理状态、存储规格；
- 对账 JSON：逐标的 exact 计数与最大差。
