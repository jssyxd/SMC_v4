# 波动率因子 × 滚动胜率研究工作流

## 目标

1. 用 DVOL / BVIV / EVIV / CMC20 合成日频与事件频因子；
2. 与 SMC_v4 的 20 笔滚动胜率做相关性、IC、分位与领先滞后分析；
3. 以成本/滑点/复利口径重算收益；
4. 月度样本内（1–15 日）/ 样本外（16–月末）检验；
5. 自然年窗口、蒙特卡洛、过拟合审查；
6. 上线后滚动监控与再训练门禁。

## 执行层（本仓库可直接跑）

```bash
cd W:/database/05_backtests/factor_lab
python build_factors.py          # 日频因子
python long_backtest.py          # 2024-01 → 2026-12 Binance 15m，Nautilus，IF-1b + 冷却
python factor_winrate.py         # 因子 vs 滚动胜率 / IC / 五分位
python enhanced_metrics.py       # 费用+滑点+复利、月度 IS/OOS、自然年、MC
python monitor_guard.py --selftest
```

## 多智能体 / RD-Agent 适配层

| 组件 | 角色 | 现状 |
|---|---|---|
| Microsoft RD-Agent | 假设生成 → 因子实现 → 回测反馈闭环 | 未安装；`workflows/vol_factor_research.yaml` 已定义接口 |
| qlib Alpha158 | 因子库基线 | 未安装；接口字段已预留 |
| AlphaGPT | 因子表达式挖掘 | 外部仓库；输出 JSON 因子表达式 |
| Credal Transformer | 反过拟合/反幻觉审查 | 未安装；以 purged WF + DSR + PBO + MC 作为本地代理 |
| NautilusTrader | 事件驱动回测/实盘 | 已使用（1.219 复现，1.221 实盘） |

## 上线监控规则（硬约束）

- 近 **20 笔**滚动胜率 **< 50%** → 立即平仓、停机下线；
- 重新训练后，**样本内（每月 1–15 日）≥ 55%** 且 **样本外（16–月末）≥ 55%** 才允许以新模型/新参数重新上线；
- 所有阈值写入 `monitor_guard.py`，并由 `monitor_status.json` 落盘。

## 过拟合审查（本地代理）

1. 因子只在 `available_at = 日线收盘 + 1 天` 后可用，避免前视；
2. 月度 IS/OOS 分段，OOS 不参与因子选择；
3. 蒙特卡洛 bootstrap 评估终值与回撤分布；
4. 上线前要求 IS/OOS 同时达标，且 MC 腰斩概率低于 5%。
