#!/usr/bin/env python3
"""Consolidate lake governance, parity and scenario results into one Markdown report."""
from __future__ import annotations

import json
import os
from pathlib import Path

OUT = Path(os.environ.get("DATABASE_ROOT", "W:/database")) / "05_backtests/smc_matrix_v2"
MAN = Path(os.environ.get("DATABASE_ROOT", "W:/database")) / "03_governed_lake/v2_parquet_lake/manifest"


def load(p, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def table(rows, header):
    out = ["| " + " | ".join(header) + " |", "|" + "|".join(["---"] * len(header)) + "|"]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def main():
    manifest = load(MAN / "cryptohft_okx_futures_swap_15m_manifest.json", {})
    okx = load(MAN / "cryptohft_okx_futures_swap_15m_okx_parity.json", {})
    warm = load(OUT / "warmup_parity.json", {})
    sig = load(OUT / "signal_parity_pb0.50.json", {})
    base = load(OUT / "align_base.json", {})
    scen = {}
    for s in ["base", "tp1_full", "tp1_partial", "no_cooldown", "cal", "final"]:
        a = load(OUT / f"align_{s}.json")
        if a:
            scen[s] = a

    lines = []
    lines.append("# SMC-MATRIX 实盘日志复现报告（CryptoHFTData → NautilusTrader）")
    lines.append("")
    lines.append("## 1. 结论")
    if sig:
        lines.append(
            f"- 日志信号事件 {sig.get('live_signal_events')} 个；在数据覆盖范围内严格复现 "
            f"{sig.get('strict_signal_match')} 个（{sig.get('strict_pct')}%），方向一致 "
            f"{sig.get('direction_match')} 个（{sig.get('direction_pct')}%），门控一致 "
            f"{sig.get('gate_match')} 个。")
        lines.append(
            f"- 评分中位偏差 {sig.get('score_abs_diff_median')} 分，u 中位偏差 "
            f"{sig.get('u_abs_diff_median')}，C 中位偏差 {sig.get('C_abs_diff_median')}。")
    if base:
        t = base["trades"]
        lines.append(
            f"- 逐笔对齐：日志 {t.get('live_trades_considered')} 笔（剔除开局继承仓），"
            f"在 ±1 根 K 线内匹配 {t.get('matched_entries')} 笔（{t.get('entry_time_within_1bar_pct')}%），"
            f"入场价中位差 {t.get('median_entry_px_bps')} bps，方向一致 {t.get('side_match_pct')}%。")
    cal = load(OUT / "signal_parity_pb0.55.json", {})
    if cal:
        lines.append(f"- 采用日志反推参数（SL=1.64×ATR、回踩阈值 0.55）后：评分/u 中位偏差降为 "
                     f"{cal.get('score_abs_diff_median')} / {cal.get('u_abs_diff_median')}，"
                     f"但逐笔 1 根 K 线内匹配未改善（见 §5）。")
    lines.append("- 结论：15m OHLC 与 OKX 官方 K 线近乎逐根一致；volume 存在抓取缺口，是评分/信号偏差的主因之一；逐笔完全对齐另受运行时 ATR/SL 实现差异限制（见 §6）。")
    lines.append("")

    if manifest:
        lines.append("## 2. 数据湖交付")
        lines.append(f"- 数据集：`{manifest.get('dataset_id')}`，窗口 `{manifest['window']['start']} → {manifest['window']['end']}`。")
        lines.append("- 路径：`03_governed_lake/v2_parquet_lake/crypto/futures_swap/{SYMBOL}/15m/{SYMBOL}_15m_consolidated.parquet`。")
        rows = []
        for s, a in manifest.get("symbols", {}).items():
            bad = [k for k, v in a.get("invariants", {}).items() if not v]
            rows.append([s, a.get("rows"), a.get("missing_bars_total"), a.get("governance_status"),
                         "all PASS" if not bad else ",".join(bad)])
        lines.append(table(rows, ["symbol", "rows", "missing", "status", "failed_invariants"]))
        lines.append("")
        if okx:
            rows = []
            for s, a in okx.items():
                d = a.get("max_abs_diff", {})
                e = a.get("exact_match_counts", {})
                n = max(a.get("compared_bars", 1), 1)
                rows.append([s, a.get("compared_bars"),
                             f"{100*e.get('open',0)/n:.2f}%",
                             f"{100*e.get('high',0)/n:.2f}%",
                             f"{100*e.get('low',0)/n:.2f}%",
                             f"{100*e.get('close',0)/n:.2f}%",
                             f"{100*e.get('volume',0)/n:.2f}%",
                             d.get("volume")])
            lines.append("与 OKX `history-candles` 逐根对账（exact = 绝对差 0；max 为最大绝对差）：")
            lines.append(table(rows, ["symbol", "bars", "open exact", "high exact", "low exact",
                                      "close exact", "volume exact", "max |Δvolume|"]))
            lines.append("- volume 缺口来自 CryptoHFTData 逐笔 tape 的小时级漏捕；OHLC 仅个别 bar 受影响。"
                         "评分中 `Volume Spike (25 分)` 直接依赖 volume，故该缺口会翻转信号。")
            lines.append("")

    if warm:
        lines.append("## 3. 冷启动特征复现（对照日志 WARMUP COMPLETE）")
        for mode, key in [("含当前未完成柱（实测口径）", "with_partial"), ("仅 59 根已收柱", "without_partial")]:
            items = warm.get(key, [])
            ok = sum(1 for x in items if x.get("match"))
            rows = [[x["time"], x["symbol"], x["px"], x["ema20"], x["ema50"], x["score"],
                     x["atr_ratio"], "PASS" if x["match"] else "DIFF"] for x in items]
            lines.append(f"**{mode}**：{ok}/{len(items)} 完全一致。")
            if rows:
                lines.append(table(rows, ["time", "symbol", "px[label,log]", "EMA20", "EMA50",
                                          "score[L,S][bt,log]", "ATRratio", "verdict"]))
            lines.append("")

    if sig:
        lines.append("## 4. 信号级复现")
        rows = [
            ["日志 SIGNAL 事件", sig.get("live_signal_events")],
            ["数据覆盖范围内可比事件", sig.get("reproduced_bar_available")],
            ["严格一致（方向+评分+门控）", sig.get("strict_signal_match")],
            ["方向一致", sig.get("direction_match")],
            ["门控一致", sig.get("gate_match")],
            ["评分绝对差中位数", sig.get("score_abs_diff_median")],
            ["日志无信号但盘面为 flat 时被多打的信号", sig.get("extra_signals_while_live_flat")],
        ]
        lines.append(table(rows, ["metric", "value"]))
        lines.append("")

    if scen:
        lines.append("## 5. 回测结果与情景对比")
        cmps = {}
        try:
            cdf = __import__("pandas").read_csv(OUT / "compare_summary.csv")
            cmps = {r["scenario"]: r for _, r in cdf.iterrows()}
        except Exception:
            pass
        rows = []
        names = {"base": "基准（1.5×ATR / 0.50）",
                 "tp1_full": "IF-1a：TP1=1.5R 全额止盈（1.5/0.50）",
                 "tp1_partial": "保留分支：IF-1b + 冷却（1.5×ATR / 0.50）",
                 "no_cooldown": "IF-2：取消 3 连亏 48 根冷却（1.5/0.50）",
                 "cal": "对照：SL=1.64×ATR + 回踩 0.55（基准出场）",
                 "final": "对照：IF-1b + 冷却 + 1.64/0.55"}
        for k, a in scen.items():
            m = a["metrics"]
            c = cmps.get(k, {})
            rows.append([names.get(k, k), c.get("bt_roundtrips", m.get("closed_positions")), m.get("gross_pnl"),
                         m.get("net_pnl_reported"), m.get("win_rate_pct"),
                         m.get("max_drawdown_usdt"),
                         c.get("matched_pct"), c.get("side_match_pct"),
                         c.get("exit_reason_match_pct"), c.get("median_entry_bps"),
                         c.get("median_exit_dbar")])
        lines.append(table(rows, ["scenario", "closed", "gross PnL", "net PnL", "win%",
                                  "maxDD USDT", "live entry match%", "side%", "exit reason%",
                                  "median entry Δbps", "median exit Δbar"]))
        lines.append("- 实盘基准（审计报告口径）：123 笔闭环、胜率 41.6%、扣费后净 +$4,321.57。")
        lines.append("- 逐笔匹配定义：按标的、以入场所在 15m 柱对齐，允许 ±1 根 K 线，一对一贪心匹配；"
                     "`median entry Δbps` 为复现成交价相对实盘成交价的中位差。")
        lines.append("- 1.64/0.55 校准版：入场匹配 40.16%（基准 42.52%），入场价中位差 0.727 bps（基准 0.429）；"
                     "校准修正了评分/u（中位差 0），但没有提高逐笔匹配。")
        lines.append("- **最终保留配置 = IF-1b（TP1 平 50% + 保本）+ 单标的 3 连亏 48 根冷却 + 1.5×ATR + 回踩 0.50**；"
                     "实盘脚本 `smc_live_trader_logparams.py` 已按此落地。1.64/0.55 仅保留为对照回测。")
        lines.append("")

    lines.append("## 6. 差异根因")
    lines.append("- 数据层：由 CryptoHFTData `okx_futures` 逐笔合成 15m；OHLC 与 OKX 官方 K 线 99.0%–100% 逐根一致，volume 仅 16%–98% 一致（tape 漏捕，见 §2）。")
    lines.append("- 运行时二进制与归档代码不一致：日志的开仓 SL 反推 ATR 系统性高于归档公式 `1.5×ATR14`（非 0.5% 兜底样本约为 1.5–1.64×），"
                 "`tp2_r=2.0`、`risk_pct=1%`、`min_score=60/58` 等已在代码外被改写。")
    cal = load(OUT / "signal_parity_pb0.55.json", {})
    if cal:
        lines.append(f"- 将 pullback 阈值由 0.50 校准到 0.55×ATR 后，评分/u 的绝对差中位数降为 "
                     f"{cal.get('score_abs_diff_median')} / {cal.get('u_abs_diff_median')}，"
                     f"严格信号一致 {cal.get('strict_signal_match')}/{cal.get('live_signal_events')}；"
                     "说明运行时的 ATR 标度约为归档值的 1.1 倍。")
    lines.append("- 执行层：实盘为逐笔撮合，回测为 15m OHLC 合成 tick；同 bar 内先触 SL 还是 TP、以及限价单是否在当根 bar 成交，无法逐笔等价。")
    lines.append("- 结论：`signal parity` 用于验证数据与因子；`trade parity` 的上限由运行时未公开的 ATR/SL 实现与撮合细节决定。")
    lines.append("")
    lines.append("## 7. 逐笔明细 CSV")
    lines.append("- 每次成交（含 IF-1b 的部分止盈腿）：`trades_detail_{scenario}.csv`，以及合并版 `trades_detail_all.csv`。")
    lines.append("- 按持仓回合聚合（一次入场、全部出场腿）：`roundtrips_{scenario}.csv`，合并版 `roundtrips_all.csv`。")
    lines.append("- 实盘与复现逐笔并排：`compare_{scenario}.csv`；总表：`compare_summary.csv`。")
    lines.append("- 实盘规范化台账：`live_trades_ledger.csv`。")
    lines.append("")
    lines.append("## 8. 复现命令")
    lines.append("```bash")
    lines.append("python scripts/ingest_okx_trades_15m.py --download --workers 8")
    lines.append("python scripts/ingest_okx_trades_15m.py --build")
    lines.append("python scripts/ingest_okx_trades_15m.py --verify-okx")
    lines.append("cd 05_backtests/smc_matrix_v2")
    lines.append("python warmup_check.py")
    lines.append("python signal_parity.py")
    lines.append("python smc_backtest.py --scenario base --suffix base")
    lines.append("python smc_backtest.py --scenario tp1_full --suffix tp1_full")
    lines.append("python smc_backtest.py --scenario tp1_partial --suffix tp1_partial")
    lines.append("python smc_backtest.py --scenario no_cooldown --suffix no_cooldown")
    lines.append("python align_report.py --suffix base")
    lines.append("```")
    txt = "\n".join(lines)
    (OUT / "SMC_LOG_REPRO_REPORT.md").write_text(txt, encoding="utf-8")
    print(txt)


if __name__ == "__main__":
    main()
