# research/

| 文件 | 内容 |
|---|---|
| `long_backtest.py` | Nautilus 2024–2026 Binance 15m 长周期回测（IF-1b + 冷却） |
| `build_factors.py` | DVOL/BVIV/EVIV/CMC20 日频因子 |
| `factor_winrate.py` | 因子 IC / 分位 / 滚动胜率 |
| `factor_filter.py` | 复合因子过滤与 2024→2025+ 样本外 |
| `factor_mining.py` | 一轮 Alpha158 风格因子挖掘 + 55/55 门禁 |
| `enhanced_metrics.py` | 费用/滑点/复利、月度 IS/OOS、自然年、MC |
| `monitor_guard.py` | 20 笔 <50% 停机；IS/OOS ≥55% 复机门禁 |
| `FACTOR_RESEARCH_REPORT.md` | 汇总报告（含负结果） |
| `alpha158_expressions.json` | qlib 0.9.7 Alpha158 的 158 个表达式 |
| `cmc20_regime_winrate/` | 会话记录 + 9,730 笔全样本复核：CMC20 趋势 × 胜率（非显著，demo 相关未复现） |
| `workflow/` | RD-Agent 风格 DAG 与启用说明 |
| `ENVIRONMENT.md` | qlib/RD-Agent 安装与未跑通原因 |
