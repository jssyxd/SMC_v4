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

## Risk controls (updated 2026-12-14)

| Rule | Value | Notes |
|---|---:|---|
| Rolling window | 30 closed rounds | One result per closed round (`_finalize_round`), not per exit leg. |
| Halt condition | SL/loss rounds >= 50% | Equivalently win rate <= 50%; boundary included. `STOP_LOSS` or `round_pnl <= 0` counts as loss. On trigger: cancel orders, flatten all symbols, write `/logs/halt.json`, stop entries; restart refuses to start while halt file exists. |
| PnL decay window | 30 closed rounds | Parameters exposed in `runtime_state.json` under `rolling.pnl_decay_params`. |
| PnL decay warning: rolling net PnL | <= 0 USDT | Last 30 closed rounds net realized PnL. |
| PnL decay warning: peak drawdown | >= 300 USDT | Peak-to-trough cumulative strategy realized PnL since stats reset. |

PnL decay is a warning/monitoring trigger: logs `PNL DECAY WARNING` and sets `rolling.pnl_decay_warning=true`; it prepares manual flatten/halt/offline retraining but does not auto-halt the process. The automatic halt remains the 30-round SL/loss >=50% rule.
External manual flatten is detected by heartbeat (`actual_net == 0`) and clears `in_position`; it is **not** recorded as a closed round in the rolling stats, and existing TP1/TP2 orders may remain, so restart the container or cancel remaining orders after a manual flatten. If `/logs/halt.json` exists, flattening alone never clears the halt; remove the halt file only after retraining validation and restart the container.

Deployed risk-control code SHA-256 is recorded in `docs/session_logs/2026-12-14_omp_session_01a2703a.md` and `/opt/nautilus/logs/version.json`.

## Files

- `strategy/smc_live_trader_logparams.py` — v5 live strategy.
- `strategy/frozen_params.py` — frozen contract for v5 (`v5.0.0-target-price-tp1-30-tp2-70-fallback-tp1`).
- `configs/frozen_params.json` — machine-readable frozen parameters.
- `v5/deploy/cutover_reset.py` — one-time cutover helper: cancels OKX demo pending orders, market-closes open SWAP positions, verifies flat.
- `v5/deploy/rejected_signal_shadow.py` — standalone VPS script that parses `SIGNAL ... Gate Passed: False` from container logs, reconstructs OKX 15m bars, simulates the v5 shadow outcome, and updates `rejected_signals_shadow.jsonl` / `_summary.json`.
- `v5/deploy/okx-rejected-shadow.service` — systemd unit running the shadow logger every 60s.
- `v5/deploy/watchdog_5h.py` + `v5/deploy/okx-watchdog-5h.service` — 5-hour VPS watchdog collecting container/service health, errors, signals, trades, runtime state, shadow outcomes every 60s.
- `v5/deploy/snapshot_server.py` — update adding version-cutoff filtering for OKX fills/positions/funding and equity history.
- `v5/dashboard/index.html` — SMC v5 dashboard labels/parameter panel.

## Rejected-signal shadow log and watchdog

- Script on VPS: `/opt/nautilus/rejected_signal_shadow.py` (systemd `okx-rejected-shadow.service`, active, 60s loop).
- Log file: `/opt/nautilus/logs/rejected_signals_shadow.jsonl`; summary `/opt/nautilus/logs/rejected_signals_shadow_summary.json`.
- Shadow model: signal bar from log timestamp (bar-close aligned), OKX official 15m candles, entry limit at signal close ±0.20×ATR14 valid next 3 bars, R=max(1.5×ATR14, 0.5%), TP1 1.5R 30%, TP2 2.0R 70%, SL 1.0R; bar-level conservative SL priority when SL and TP touch in the same bar. Unresolved signals stay `OPEN`/`WAITING_*` and are re-evaluated each minute. Outcomes: `NO_FILL`, `SL`, `TP2`, `TP2_AFTER_TP1`, `TP1_FALLBACK`, `TP1_THEN_SL`, `TIMEOUT_*`.
- Watchdog on VPS: `/opt/nautilus/watchdog_5h.py` (systemd `okx-watchdog-5h.service`), started 2026-12-14 15:18:06 UTC for 18000s, ends 20:18:06 UTC; writes `/opt/nautilus/logs/watchdog_5h.jsonl` and `/opt/nautilus/logs/watchdog_5h_summary.json`. Expected strategy SHA-256 `a37f8563c3ed65cd140f6c59cc029fa59413f05b253f22ddffa71ee306ce77b6`.

### 5-hour watchdog result (2026-12-14 15:18:06Z -> 20:18:06Z)

- 301 polls, elapsed 18000s, container restarts 0, shadow service active, code hash matched, 0 incidents.
- Signals: 24 total, 2 gate passed, 22 rejected; shadow log 22 rows, 7 closed outcomes (`SL` 3, `TP2` 1, `NO_FILL` 3; sum -1.15R, mean -0.1643R), 13 OPEN, 2 WAITING_FIRST_BAR.
- Actual entries: SOL SHORT 90 @ 57.19 filled 17:01:36Z (commission 1.02942 USDT), BTC SHORT 6 @ 46754.90 filled 17:15:11Z (commission 0.56105880 USDT); both still open at 20:18Z, TP1/TP2 resting, 0 closed rounds, 0 realized PnL.
- Log noise: 3 known startup reduce-only reconciliation ERROR lines (fill 4907189174/5/6), 9 WARN (8 WebSocket resets + 1 connection closed by peer), all auto-reconnected.
- Bugs found/fixed: shadow logger initially dropped ANSI/nanosecond strategy log timestamps (fixed in `84e5ac0`); 5h watchdog initially missed `ENTRY CONFIRMED ON_ORDER_FILLED` in `_TRADE_RE` (fixed in this repo so future watchdog runs record entries; 5h summary's `trade_events` was empty while actual runtime logs show SOL/BTC entries).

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
- Deployed strategy SHA-256 (initial v5): `12998ec28469a97dfd2262d048fcffcfdb3a399500668e5bc302d1ffad22df3c`.
- Risk-control update 2026-12-14 15:08 UTC: rolling 30 closed rounds / SL-loss >=50% halt + PnL decay monitor params; deployed SHA-256 `a37f8563c3ed65cd140f6c59cc029fa59413f05b253f22ddffa71ee306ce77b6`; container recreated flat with 0 trades; `runtime_state.json` now exposes `rolling.pnl_decay_params` and `halted=false`.
- Smoke: container `nautilus-okx-demo` up; all 4 strategies active with v5 version; quote feed active for all 4 symbols; exit counters all zero; 0 positions / 0 pending orders; equity history has one fresh baseline point.
- Dashboard: `https://smc-v4-dashboard.vercel.app` reports SMC v5 and post-cutover runtime/status with zero counters and no old fills.

## Dual-account parallel deployment (demo + live dayuan)

Deployed 2026-12-15 03:11 UTC. Both instances run the same v5 strategy code and risk controls (30-round rolling SL/loss >=50% halt, PnL decay warning), with separate containers, logs, state files and account ids.

- Demo instance (existing): `/opt/nautilus`, container `nautilus-okx-demo`, account `OKX-DEMO-001`, environment `DEMO`, logs `/opt/nautilus/logs`.
- Live dayuan instance: `/opt/nautilus-live-dayuan`, container `nautilus-okx-live-dayuan`, account `OKX-DAYUAN-001`, environment `LIVE`, logs `/opt/nautilus-live-dayuan/logs`, strategy SHA-256 `3dbffffeab02e19585460e61cdd848144afbc7b985496618c1de771e55d3c463`.
- Strategy parameters are identical to v5 (`u_max=0.30`, `c_max=0.30`, `min_score=60/58`, `risk_pct=1%`, TP1 1.5R 30%, TP2 2.0R 70%, fallback TP1, pending entry 3 bars, 3-loss 48-bar cooldown, max 4 concurrent). Account funds differ; sizing uses each account's own free USDT equity and OKX contract lot sizes.

### OKX contract specs and USDT-to-contract sizing (verified 2026-12-15)

Verified from OKX `/api/v5/public/instruments?instType=SWAP`; machine-readable declaration: `v5/configs/okx_instrument_specs.json` (also deployed to `/opt/nautilus/okx_instrument_specs.json` and `/opt/nautilus-live-dayuan/okx_instrument_specs.json`).

| Symbol | ctVal | ctValCcy | minSz | lotSz | tickSz | Min order |
|---|---:|---|---:|---:|---:|---|
| BTC-USDT-SWAP | 0.01 | BTC | 0.01 contract | 0.01 | 0.1 | 0.0001 BTC (~4.54 USDT) |
| ETH-USDT-SWAP | 0.1 | ETH | 0.01 contract | 0.01 | 0.01 | 0.001 ETH (~1.38 USDT) |
| SOL-USDT-SWAP | 1 | SOL | 0.01 contract | 0.01 | 0.01 | 0.01 SOL (~0.55 USDT) |
| BNB-USDT-SWAP | 0.01 | BNB | **1 contract** | **1** | 0.01 | 0.01 BNB (~4.35 USDT) |

Correction to prior assumption: OKX minimum order size is **not** 1 contract for all symbols. BTC/ETH/SOL minimum is 0.01 contract; BNB minimum is 1 contract. Old code `max(1, floor(cts))` forced integer contracts and overstated min size for BTC/ETH/SOL.

Current sizing (`SIZING_MODE=usdt_equity_to_contracts_lot_aware_v1`):

- `risk_budget_usdt = free_USDT * risk_pct * weight * candidate_count`
- `raw_risk_contracts = risk_budget_usdt / (sl_dist * ctVal)`
- `alloc_margin_usdt = free_USDT * 0.90 * weight`
- `max_margin_contracts = floor_to_lot(alloc_margin_usdt * 3 / (price * ctVal), lotSz)`
- `contracts = floor_to_lot(min(raw_risk_contracts, max_margin_contracts, 500), lotSz)`
- if `contracts < minSz`: skip entry and log warning; never force 1 contract.
- Orders use fractional `Quantity.from_str()`; TP1 30% / TP2 remainder are lot-aligned via `split_exit_qty`; flatten also lot-aligned.
- At startup specs are refreshed from OKX public API; runtime_state exposes `sizing_mode`, `instrument_specs`, `instrument_specs_source`, and per-symbol `min_sz/lot_sz/tick_sz`.
- Live dayuan ~389 USDT test sizing: BTC 1.04 contracts, ETH 3.32, SOL 8.57, BNB 128.00 (1% risk budget ~3.89 USDT). Both demo and live instances restarted with this code; demo open BTC position 10 contracts rehydrated with TP1 3 / TP2 7; live remains flat.
- Live deployment files: `v5/deploy/docker-compose.dayuan-live.yml`, `v5/deploy/okx-rejected-shadow-dayuan.service`, `v5/deploy/okx-snapshot-dayuan.service`; secrets are stored only in VPS `/opt/nautilus-live-dayuan/{.env,snapshot.env}` (chmod 600, not in git).
- Live auxiliary services: `okx-rejected-shadow-dayuan.service` active (shadow rejected signals in `/opt/nautilus-live-dayuan/logs/rejected_signals_shadow.jsonl`), `okx-snapshot-dayuan.service` active on `127.0.0.1:8788` (read-only API, live key, `OKX_SIMULATED=0`).
- Strategy code reads `OKX_ENVIRONMENT` (`DEMO` default / `LIVE`) and `OKX_ACCOUNT_ID` (`OKX-DEMO-001` default) from env; snapshot server reads `NAUTILUS_BASE_DIR`, `SNAPSHOT_PORT`, `SNAPSHOT_TOKEN`, `OKX_SIMULATED`; shadow logger accepts `--container` and `--log-dir`.

## Backtest reference (13-day sample, not an OOS guarantee)

From the same fixed backtest engine (cancel_order bug fixed), target-price TP1 30% / TP2 70% / fallback TP1: final balance 109,767.76 USDT, net +15,419.31 USDT, 168 legs, 65.48% leg win rate, max DD -6,011.47 USDT vs log-parameter baseline +415.24 USDT. Single-window result; paper/demo forward validation is required before treating it as edge.
