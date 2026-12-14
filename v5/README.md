# SMC v5 — Target-Price Exits (TP1 30% / TP2 70% / TP1 Fallback)

Versioned deployment artifact for the OKX demo SMC matrix with target-price exits.
Shared dashboard and snapshot infrastructure live in the repository root (`dashboard/`, `deploy/`) and are updated for v5 stats reset.

## Exit rules

| Exit | Condition | Quantity | Fill model |
|---|---|---:|---|
| TP1 | price reaches `entry ± 1.5 × max(1.5 × ATR14, 0.5% × entry)` | 30% (floor, min 1 contract) | reduce-only LIMIT at TP1 (target price) |
| TP2 | price reaches `entry ± 2.0R` | remaining 70% | reduce-only LIMIT at TP2 (target price) |
| TP1 fallback | TP1 partial filled, price moved beyond TP1 toward TP2, then first returns to TP1 before TP2 | remaining 70% | quote-tick monitor triggers MARKET reduce-only at TP1 touch |
| Stop loss | price reaches `entry ∓ max(1.5 × ATR14, 0.5% × entry)` | remaining position | quote-tick monitor (plus 15m bar backstop) MARKET reduce-only |

- No breakeven stop move after TP1 in v5. The original SL remains below/above TP1.
- `R = max(1.5 × ATR14, 0.005 × entry_price)`.
- Entry, scoring, gate and sizing are unchanged from v4.1.0 (`u_max=0.30`, `c_max=0.30`, `risk_pct=1%`, `min_score=60/58`, limit offset 0.20×ATR, pending timeout 3 bars, 3-loss 48-bar cooldown, max 4 concurrent, max 500 contracts, 3x margin divisor).
- Quote ticks are subscribed for every symbol; fallback hysteresis arms only after price trades strictly beyond TP1, so the 70% remainder is not closed at the instant the 30% TP1 limit fills.
- Exit counters: `STOP_LOSS`, `TAKE_PROFIT_TP1`, `TAKE_PROFIT_TP2`, `TAKE_PROFIT_TP1_FALLBACK`, `GLOBAL_HALT`.

## Files

- `strategy/smc_live_trader_logparams.py` — v5 live strategy.
- `strategy/frozen_params.py` — frozen contract for v5 (`v5.0.0-target-price-tp1-30-tp2-70-fallback-tp1`).
- `configs/frozen_params.json` — machine-readable frozen parameters.
- `deploy/cutover_reset.py` — one-time cutover helper: cancels OKX demo pending orders, market-closes open SWAP positions, verifies flat.
- `deploy/snapshot_server.py` — update adding version-cutoff filtering for OKX fills/positions/funding and equity history.
- `dashboard/index.html` — SMC v5 dashboard labels/parameter panel.

## Cutover checklist

1. Stop `nautilus-okx-demo` container.
2. Run `python3 cutover_reset.py --env-file /opt/nautilus/.env` and verify `FLAT_OK`.
3. Write `/opt/nautilus/logs/version.json` with `version` and `stats_since_utc`.
4. Clear `/opt/nautilus/logs/{runtime_state.json,exit_counts.json,rolling_results.json,halt.json}` and `/opt/nautilus/equity_history.jsonl`.
5. Deploy `smc_live_trader_logparams.py` to `/opt/nautilus/strategies/`, update `/opt/nautilus/snapshot_server.py`, `/opt/dashboard/index.html`.
6. Restart `okx-snapshot.service` and `nautilus-okx-demo` (`docker compose up -d`).
7. Smoke: container logs show 4 strategies active with `version=v5.0.0...`, `QUOTE FEED ACTIVE`; `runtime_state.json` zeros counters with new exit fields; `/status` has zero positions/orders and post-cutover fills only; dashboard and Vercel show SMC v5.

## Deployment record (2026-12-14 UTC)

- Cutover at `2026-12-14T14:21:13Z`; `stats_since_utc` recorded in `/opt/nautilus/logs/version.json`.
- Pending orders canceled and open positions market-closed before reset: `FLAT_OK canceled_initial=0 closed_initial=0 pending=0 positions=0`.
- Logs cleared: runtime_state, exit_counts, rolling_results, halt, equity_history.
- Deployed strategy SHA-256: `12998ec28469a97dfd2262d048fcffcfdb3a399500668e5bc302d1ffad22df3c`.
- Smoke: container `nautilus-okx-demo` up; all 4 strategies active with v5 version; quote feed active for all 4 symbols; exit counters all zero; 0 positions / 0 pending orders; equity history has one fresh baseline point.
- Dashboard: `https://smc-v4-dashboard.vercel.app` reports SMC v5 and post-cutover runtime/status with zero counters and no old fills.

## Backtest reference (13-day sample, not an OOS guarantee)

From the same fixed backtest engine (cancel_order bug fixed), target-price TP1 30% / TP2 70% / fallback TP1: final balance 109,767.76 USDT, net +15,419.31 USDT, 168 legs, 65.48% leg win rate, max DD -6,011.47 USDT vs log-parameter baseline +415.24 USDT. Single-window result; paper/demo forward validation is required before treating it as edge.
