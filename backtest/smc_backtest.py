#!/usr/bin/env python3
"""
NautilusTrader reproduction of the SMC-MATRIX live log (2026-10-02 -> 2026-10-15).

Runs the causal feature/scoring/gate stack over CryptoHFTData-derived OKX 15m bars,
with the log-observed runtime parameters, and writes per-trade / per-signal CSVs.

Scenarios:
  base          : SL 1.5R / TP2 2.0R, TP1 inactive, 3-loss cooldown ON
  tp1_full      : TP1 active as full exit at 1.5R
  tp1_partial   : 50% at TP1 + stop to breakeven, rest at TP2
  no_cooldown   : 3-loss cooldown disabled
"""
from __future__ import annotations

import argparse
import json
import math
from decimal import Decimal
import os
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import polars as pl

from nautilus_trader.backtest.config import BacktestEngineConfig
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.models import MakerTakerFeeModel
from nautilus_trader.common.config import LoggingConfig
from nautilus_trader.model.data import Bar, BarType, BarSpecification
from nautilus_trader.model.enums import (
    AccountType, AggregationSource, BarAggregation, OmsType, OrderSide, PriceType, TimeInForce,
)
from nautilus_trader.model.identifiers import InstrumentId, Symbol, Venue, StrategyId
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency, Money, Price, Quantity
from nautilus_trader.trading.strategy import Strategy
from nautilus_trader.config import StrategyConfig

from smc_core import EvidentialFilter, SMCFeatures, SYMBOLS, warmup_bars

OUT = Path(os.environ.get("DATABASE_ROOT", "W:/database")) / "05_backtests/smc_matrix_v2"
GOV = Path(os.environ.get("DATABASE_ROOT", "W:/database")) / "03_governed_lake/v2_parquet_lake/crypto/futures_swap"

START_NS = int(pd.Timestamp("2026-10-02 01:25:01", tz="UTC").timestamp() * 1e9)
TRADE_START_NS = int(pd.Timestamp("2026-10-02 04:45:00", tz="UTC").timestamp() * 1e9)
V2_NS = int(pd.Timestamp("2026-10-07 04:31:20", tz="UTC").timestamp() * 1e9)
RESTARTS = [
    int(pd.Timestamp("2026-10-06 10:00:09", tz="UTC").timestamp() * 1e9),
    int(pd.Timestamp("2026-10-07 04:31:20", tz="UTC").timestamp() * 1e9),
]
END_NS = int(pd.Timestamp("2026-10-15 11:30:00", tz="UTC").timestamp() * 1e9)

MATRIX = {
    "BTC-USDT-SWAP": dict(ct_val=0.01, prec=1, tag="001", min_score=60.0),
    "ETH-USDT-SWAP": dict(ct_val=0.10, prec=2, tag="002", min_score=60.0),
    "SOL-USDT-SWAP": dict(ct_val=1.00, prec=2, tag="003", min_score=58.0),
    "BNB-USDT-SWAP": dict(ct_val=0.01, prec=1, tag="004", min_score=60.0),
}

WARMUP: dict[tuple[str, int], list[dict]] = {}
STRATS: list = []


def build_warmups(symbol: str):
    t0 = pd.Timestamp(START_NS, unit="ns", tz="UTC")
    WARMUP[(symbol, 0)] = warmup_bars(symbol, t0, include_partial=True)
    for i, ts in enumerate(RESTARTS, start=1):
        t = pd.Timestamp(ts, unit="ns", tz="UTC")
        WARMUP[(symbol, i)] = warmup_bars(symbol, t, include_partial=True)


class Coordinator:
    candidates: dict = {}
    batch_ts: int = 0
    active: set = set()
    MAX_POS: int = 4

    @classmethod
    def can_open(cls, symbol: str) -> bool:
        return symbol in cls.active or len(cls.active) < cls.MAX_POS

    @classmethod
    def add(cls, candidate: dict):
        ts = candidate["ts"]
        if cls.candidates and ts != cls.batch_ts:
            cls.flush()
        cls.batch_ts = ts
        cls.candidates[candidate["symbol"]] = candidate

    @classmethod
    def flush(cls):
        if not cls.candidates:
            return
        cands = list(cls.candidates.values())
        cls.candidates.clear()
        x = len(cands)
        strat = cands[0]["strategy"]
        account = strat.portfolio.account(venue=Venue("OKX"))
        free = account.balance_free(Currency.from_str("USDT")) if account else None
        equity = float(free.as_double()) if free is not None else 0.0
        if equity <= 0:
            return
        total = sum(c["score"] for c in cands)
        weights = {c["symbol"]: (c["score"] / total if total > 0 else 1 / x) for c in cands}
        for c in cands:
            s = c["strategy"]
            w = weights[c["symbol"]]
            alloc = equity * 0.90 * w
            margin_ct = (c["c"] * s.p.ct_val) / 3.0
            max_margin = math.floor(alloc / (margin_ct + 1e-9))
            budget = equity * s.p.risk_pct * (w * x)
            risk_ct = math.floor(budget / (c["sl_dist"] * s.p.ct_val + 1e-9))
            contracts = max(1, min(risk_ct, max_margin, 500))
            if not cls.can_open(c["symbol"]):
                continue
            s._submit_entry(c["direction"], contracts, c["c"], c["sl_dist"], budget)


class ReproParams(SimpleNamespace):
    pass


class SMCRepro(Strategy):
    def __init__(self, config, params: ReproParams):
        super().__init__(config)
        self.p = params
        self.feats = SMCFeatures(pullback_mult=params.pullback_mult)
        self.filter = EvidentialFilter(u_max=params.u_max, c_max=params.c_max)
        self.in_position = False
        self.pos_side = 0
        self.entry_price = 0.0
        self.position_qty = 0.0
        self.stop_loss = 0.0
        self.tp1_price = 0.0
        self.tp2_price = 0.0
        self.tp1_filled = False
        self.pending_entry_order_id = None
        self.pending_entry_risk_dist = 0.0
        self.pending_entry_bars = 0
        self.pending_exit_order_id = None
        self.bars_processed = 0
        self.consec_losses = 0
        self.breaker_bars = 0
        self.total_trades = 0
        self.winning_trades = 0
        self.realized_pnl = 0.0
        self.seg = 0
        self.next_restart = 0
        self.signal_rows = []
        self.trades = []
        self._open_trade = None

    # ---------------- lifecycle ----------------
    def on_start(self):
        iid = InstrumentId.from_str(self.p.instrument_id)
        spec = BarSpecification(15, BarAggregation.MINUTE, PriceType.LAST)
        self.bar_type = BarType(iid, spec, AggregationSource.EXTERNAL)
        self.subscribe_bars(self.bar_type)
        self._replay_warmup(0)

    def _replay_warmup(self, idx: int):
        self.feats = SMCFeatures(pullback_mult=self.p.pullback_mult)
        for r in WARMUP.get((self.p.symbol, idx), []):
            self.feats.update(r["open"], r["high"], r["low"], r["close"], r["volume"])

    def _sync_position(self):
        iid = InstrumentId.from_str(self.p.instrument_id)
        net = float(self.portfolio.net_position(iid))
        if net == 0:
            self.in_position = False
            self.pos_side = 0
            self.position_qty = 0.0
            Coordinator.active.discard(self.p.symbol)
            self._open_trade = None
            return
        self.in_position = True
        self.pos_side = 1 if net > 0 else -1
        self.position_qty = abs(net)
        pos_list = self.cache.positions_open(instrument_id=InstrumentId.from_str(self.p.instrument_id))
        self.entry_price = float(pos_list[0].avg_px_open) if pos_list else self.p.entry_hint
        f = self.feats.compute()
        d = max(f["atr"] * self.p.sl_mult, self.entry_price * 0.005)
        sgn = self.pos_side
        self.stop_loss = self.entry_price - sgn * d
        self.tp1_price = self.entry_price + sgn * self.p.tp1_r * d
        self.tp2_price = self.entry_price + sgn * self.p.tp2_r * d
        Coordinator.active.add(self.p.symbol)

    def _do_restart(self, bar):
        idx = self.next_restart + 1
        for oid in (self.pending_entry_order_id, self.pending_exit_order_id):
            if oid is not None:
                try:
                    self.cancel_order(oid)
                except Exception:
                    pass
        self.pending_entry_order_id = None
        self.pending_exit_order_id = None
        self.pending_entry_bars = 0
        self._replay_warmup(idx)
        self.seg = idx
        self.next_restart = idx
        self.consec_losses = 0
        self.breaker_bars = 0
        self.total_trades = 0
        self.winning_trades = 0
        self.realized_pnl = 0.0
        self.tp1_filled = False
        self._sync_position()
        self.log.info(f"[{self.p.symbol}] REPRO RESTART seg={idx}")

    # ---------------- bar pipeline ----------------
    def on_bar(self, bar: Bar):
        ts = int(bar.ts_event)
        # v2 batch flush before a new bar cycle is processed
        if Coordinator.candidates and ts != Coordinator.batch_ts:
            Coordinator.flush()

        while self.next_restart < len(RESTARTS) and ts > RESTARTS[self.next_restart]:
            self._do_restart(bar)

        o, h, l, c = float(bar.open), float(bar.high), float(bar.low), float(bar.close)
        v = float(bar.volume)
        self.feats.update(o, h, l, c, v)
        self._reconcile()
        self.bars_processed += 1

        if self.pending_entry_order_id is not None:
            self.pending_entry_bars += 1
            if self.pending_entry_bars >= self.p.max_pending_bars:
                try:
                    self.cancel_order(self.pending_entry_order_id)
                except Exception:
                    pass
                self.pending_entry_order_id = None
                self.pending_entry_bars = 0
            return

        if self.in_position:
            self._manage_position(h, l, c, ts)
            return

        if ts < TRADE_START_NS:
            return

        if self.p.cooldown_on and self.consec_losses >= self.p.max_loss_streak:
            self.breaker_bars += 1
            if self.breaker_bars < self.p.cooldown_bars:
                return
            self.consec_losses = 0
            self.breaker_bars = 0
            self.log.info(f"[{self.p.symbol}] REPRO breaker released")

        if not Coordinator.can_open(self.p.symbol):
            return

        feat = self.feats.compute()
        sl, ss = feat["score_long"], feat["score_short"]
        direction = 0
        score = 0.0
        if sl >= self.p.min_score and sl > ss:
            direction, score = 1, sl
        elif ss >= self.p.min_score and ss > sl:
            direction, score = -1, ss
        if direction == 0:
            return

        gate = self.filter.evaluate(sl / 10.0, ss / 10.0)
        self.signal_rows.append({
            "ts": pd.Timestamp(ts, unit="ns", tz="UTC"),
            "symbol": self.p.symbol,
            "direction": "LONG" if direction == 1 else "SHORT",
            "score": score,
            "u": round(gate["u"], 3),
            "C": round(gate["C"], 3),
            "passed": gate["passed"],
        })
        if not gate["passed"]:
            return

        sl_dist = max(feat["atr"] * self.p.sl_mult, c * 0.005)
        cand = {"ts": ts, "strategy": self, "symbol": self.p.symbol, "direction": direction,
                "score": score, "c": c, "sl_dist": sl_dist, "atr": feat["atr"]}
        if self.p.coordinator:
            Coordinator.add(cand)
        else:
            account = self.portfolio.account(venue=Venue("OKX"))
            free = account.balance_free(Currency.from_str("USDT")) if account else None
            equity = float(free.as_double()) if free is not None else 0.0
            alloc = equity * 0.90
            margin_ct = (c * self.p.ct_val) / 3.0
            max_margin = math.floor(alloc / (margin_ct + 1e-9))
            budget = equity * self.p.risk_pct
            risk_ct = math.floor(budget / (sl_dist * self.p.ct_val + 1e-9))
            contracts = max(1, min(risk_ct, max_margin, 500))
            self._submit_entry(direction, contracts, c, sl_dist, budget)

    def _submit_entry(self, direction, contracts, c, sl_dist, budget):
        iid = InstrumentId.from_str(self.p.instrument_id)
        side = OrderSide.BUY if direction == 1 else OrderSide.SELL
        if self.p.limit_mode == "bps":
            off = c * self.p.limit_bps / 1e4
        else:
            off = self.p.limit_offset_mult * (sl_dist / 1.5)
        px = round(c - off if direction == 1 else c + off, self.p.trade_prec)
        order = self.order_factory.limit(
            instrument_id=iid, order_side=side,
            quantity=Quantity.from_int(int(contracts)),
            price=Price.from_str(f"{px:.{self.p.trade_prec}f}"),
            time_in_force=TimeInForce.GTC,
        )
        self.pending_entry_order_id = order.client_order_id
        self.pending_entry_risk_dist = sl_dist
        self.pending_entry_bars = 0
        self.submit_order(order)

    def _reconcile(self):
        iid = InstrumentId.from_str(self.p.instrument_id)
        net = float(self.portfolio.net_position(iid))
        if net == 0:
            if self.in_position:
                self.in_position = False
                self.pos_side = 0
                self.position_qty = 0.0
                self._open_trade = None
                Coordinator.active.discard(self.p.symbol)
            return
        self.in_position = True
        self.pos_side = 1 if net > 0 else -1
        self.position_qty = abs(net)
        pos_list = self.cache.positions_open(instrument_id=iid)
        if pos_list:
            self.entry_price = float(pos_list[0].avg_px_open)
        Coordinator.active.add(self.p.symbol)

    def _manage_position(self, h, l, c, ts):
        if self.pending_exit_order_id is not None:
            return
        iid = InstrumentId.from_str(self.p.instrument_id)
        real_qty = abs(float(self.portfolio.net_position(iid)))
        if real_qty <= 0:
            self.in_position = False
            self.pos_side = 0
            self.position_qty = 0.0
            Coordinator.active.discard(self.p.symbol)
            self._open_trade = None
            return

        should_exit = False
        reason = ""
        exit_qty = int(real_qty)
        if self.pos_side == 1:
            if l <= self.stop_loss:
                should_exit, reason = True, "STOP_LOSS"
            elif self.p.tp1_mode == "full" and not self.tp1_filled and h >= self.tp1_price:
                should_exit, reason = True, "TAKE_PROFIT_TP1"
            elif self.p.tp1_mode == "partial" and not self.tp1_filled and h >= self.tp1_price:
                exit_qty = max(1, int(real_qty) // 2)
                should_exit, reason = True, "TAKE_PROFIT_TP1_PARTIAL"
            elif h >= self.tp2_price:
                should_exit, reason = True, "TAKE_PROFIT"
        else:
            if h >= self.stop_loss:
                should_exit, reason = True, "STOP_LOSS"
            elif self.p.tp1_mode == "full" and not self.tp1_filled and l <= self.tp1_price:
                should_exit, reason = True, "TAKE_PROFIT_TP1"
            elif self.p.tp1_mode == "partial" and not self.tp1_filled and l <= self.tp1_price:
                exit_qty = max(1, int(real_qty) // 2)
                should_exit, reason = True, "TAKE_PROFIT_TP1_PARTIAL"
            elif l <= self.tp2_price:
                should_exit, reason = True, "TAKE_PROFIT"

        if not should_exit:
            return
        pos_list = self.cache.positions_open(instrument_id=iid)
        self._exit_entry_px = float(pos_list[0].avg_px_open) if pos_list else self.entry_price
        self._exit_qty = exit_qty
        side = OrderSide.SELL if self.pos_side == 1 else OrderSide.BUY
        order = self.order_factory.market(
            instrument_id=iid, order_side=side,
            quantity=Quantity.from_int(exit_qty), reduce_only=True,
        )
        self.pending_exit_order_id = order.client_order_id
        self._pending_reason = reason
        self._pending_qty = exit_qty
        self.submit_order(order)

    # ---------------- fills ----------------
    def on_order_filled(self, event):
        iid = InstrumentId.from_str(self.p.instrument_id)
        px = float(event.last_px)
        qty = float(event.last_qty)
        if self.pending_entry_order_id is not None and event.client_order_id == self.pending_entry_order_id:
            net = abs(float(self.portfolio.net_position(iid)))
            if net > 0:
                self.in_position = True
                self.pos_side = 1 if float(self.portfolio.net_position(iid)) > 0 else -1
                pos_list = self.cache.positions_open(instrument_id=iid)
                self.entry_price = float(pos_list[0].avg_px_open) if pos_list else px
                self.position_qty = net
                self.pending_entry_order_id = None
                self.pending_entry_bars = 0
                self.tp1_filled = False
                d = self.pending_entry_risk_dist
                self.stop_loss = px - self.pos_side * d
                self.tp1_price = px + self.pos_side * self.p.tp1_r * d
                self.tp2_price = px + self.pos_side * self.p.tp2_r * d
                Coordinator.active.add(self.p.symbol)
                self._open_trade = {
                    "symbol": self.p.symbol, "side": "LONG" if self.pos_side == 1 else "SHORT",
                    "qty": net, "entry_ts": pd.Timestamp(int(event.ts_event), unit="ns", tz="UTC"),
                    "entry_px": px, "sl": self.stop_loss, "tp1": self.tp1_price, "tp2": self.tp2_price,
                    "entry_commission": float(event.commission.as_double()) if getattr(event, "commission", None) is not None else 0.0,
                }
            else:
                self.pending_entry_order_id = None
                self.pending_entry_bars = 0
            return

        if self.pending_exit_order_id is not None and event.client_order_id == self.pending_exit_order_id:
            self.pending_exit_order_id = None
            entry_px = getattr(self, "_exit_entry_px", self.entry_price)
            pnl = (px - entry_px) * qty * self.p.ct_val * self.pos_side
            self.realized_pnl += pnl
            rec = dict(self._open_trade or {"symbol": self.p.symbol,
                                            "side": "LONG" if self.pos_side == 1 else "SHORT",
                                            "qty": qty, "entry_ts": None, "entry_px": self.entry_price,
                                            "sl": self.stop_loss, "tp1": self.tp1_price, "tp2": self.tp2_price,
                                            "entry_commission": 0.0})
            rec.update({
                "exit_ts": pd.Timestamp(int(event.ts_event), unit="ns", tz="UTC"),
                "exit_px": px, "exit_qty": qty, "reason": self._pending_reason,
                "pnl": pnl,
                "exit_commission": float(event.commission.as_double()) if getattr(event, "commission", None) is not None else 0.0,
            })
            self.trades.append(rec)
            if self._pending_reason.startswith("TAKE_PROFIT_TP1_PARTIAL"):
                remaining = abs(float(self.portfolio.net_position(iid)))
                self.tp1_filled = True
                self.stop_loss = self.entry_price
                self.position_qty = remaining
                if self._open_trade is not None:
                    self._open_trade = dict(self._open_trade)
                    self._open_trade["qty"] = remaining
                if remaining <= 0:
                    self.in_position = False
                    self.pos_side = 0
                    Coordinator.active.discard(self.p.symbol)
                    self._open_trade = None
                return
            self.total_trades += 1
            if pnl > 0:
                self.winning_trades += 1
                self.consec_losses = 0
                self.breaker_bars = 0
            else:
                self.consec_losses += 1
            self.in_position = False
            self.pos_side = 0
            self.position_qty = 0.0
            Coordinator.active.discard(self.p.symbol)
            self._open_trade = None


def instrument_for(symbol: str, bar_prec: int) -> CryptoPerpetual:
    m = MATRIX[symbol]
    iid = InstrumentId.from_str(f"{symbol}.OKX")
    base = {"BTC": "BTC", "ETH": "ETH", "SOL": "SOL", "BNB": "BNB"}[symbol.split("-")[0]]
    return CryptoPerpetual(
        instrument_id=iid,
        raw_symbol=Symbol(symbol),
        base_currency=Currency.from_str(base),
        quote_currency=Currency.from_str("USDT"),
        settlement_currency=Currency.from_str("USDT"),
        is_inverse=False,
        price_precision=bar_prec,
        size_precision=0,
        price_increment=Price.from_str(f"{10 ** -bar_prec:.{bar_prec}f}"),
        size_increment=Quantity.from_int(1),
        multiplier=Quantity.from_str(str(m["ct_val"])),
        margin_init=Decimal("0.3333333333"),
        margin_maint=Decimal("0.1666666666"),
        maker_fee=Decimal("0.0002"),
        taker_fee=Decimal("0.0005"),
        ts_event=0,
        ts_init=0,
    )


def run(scenario: str, limit_mode: str, limit_bps: float, offset_mult: float, sl_mult: float, pullback_mult: float, out_suffix: str):
    Coord_off = scenario
    params_by_symbol = {}
    for s in SYMBOLS:
        m = MATRIX[s]
        p = ReproParams()
        p.symbol = s
        p.instrument_id = f"{s}.OKX"
        p.ct_val = m["ct_val"]
        p.prec = m["prec"]
        p.trade_prec = m["prec"]
        p.min_score = m["min_score"]
        p.u_max = 0.35
        p.c_max = 0.40
        p.tp1_r = 1.5
        p.tp2_r = 2.0
        p.max_loss_streak = 3
        p.cooldown_bars = 48
        p.max_pending_bars = 3
        p.risk_pct = 0.01
        p.limit_mode = limit_mode
        p.limit_bps = limit_bps
        p.limit_offset_mult = offset_mult
        p.sl_mult = sl_mult
        p.pullback_mult = pullback_mult
        p.coordinator = True          # log-run v2 coordinator (sizing); batch flush by bar ts
        p.tp1_mode = "full" if scenario == "tp1_full" else ("partial" if scenario == "tp1_partial" else "off")
        p.cooldown_on = scenario != "no_cooldown"
        p.entry_hint = 0.0
        params_by_symbol[s] = p

    engine = BacktestEngine(BacktestEngineConfig(
        logging=LoggingConfig(log_level="ERROR", bypass_logging=True),
    ))
    fee = MakerTakerFeeModel()
    engine.add_venue(
        venue=Venue("OKX"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        starting_balances=[Money.from_str("94348.44352920 USDT")],
        base_currency=Currency.from_str("USDT"),
        default_leverage=Decimal("3.0"),
        fee_model=fee,
        bar_execution=True,
    )

    Coordinator.active.clear()
    Coordinator.candidates.clear()
    STRATS.clear()
    all_bars = []
    for s in SYMBOLS:
        bars_df = (
            pl.read_parquet(GOV / s / "15m" / f"{s}_15m_consolidated.parquet")
            .filter(pl.col("timestamp") >= int(pd.Timestamp("2026-10-02 01:15", tz="UTC").timestamp() * 1000))
            .to_pandas()
        )
        decimals = (
            bars_df[["open", "high", "low", "close"]]
            .astype(str)
            .apply(lambda col: col.str.split(".").str[1].str.len().max())
            .max()
        )
        bar_prec = max(int(decimals), MATRIX[s]["prec"])
        params_by_symbol[s].trade_prec = MATRIX[s]["prec"]
        engine.add_instrument(instrument_for(s, bar_prec))

        cfg = StrategyConfig(
            strategy_id=(f"SMC-{s.split('-')[0]}" if s.startswith("BTC") else f"SMC-{s.split('-')[0]}-001"),
            order_id_tag=MATRIX[s]["tag"],
        )
        strat = SMCRepro(cfg, params_by_symbol[s])
        engine.add_strategy(strat)
        STRATS.append(strat)

        spec = BarSpecification(15, BarAggregation.MINUTE, PriceType.LAST)
        btype = BarType(InstrumentId.from_str(f"{s}.OKX"), spec, AggregationSource.EXTERNAL)
        for r in bars_df.itertuples():
            ts_ns = int((r.timestamp + 15 * 60 * 1000) * 1_000_000)
            all_bars.append(Bar(
                bar_type=btype,
                open=Price(r.open, bar_prec),
                high=Price(r.high, bar_prec),
                low=Price(r.low, bar_prec),
                close=Price(r.close, bar_prec),
                volume=Quantity.from_int(int(round(r.volume))),
                ts_event=ts_ns,
                ts_init=ts_ns,
            ))
    all_bars.sort(key=lambda b: b.ts_event)
    engine.add_data(all_bars)
    engine.run()

    order_rows = []
    for o in engine.cache.orders():
        if float(o.filled_qty.as_double()) <= 0:
            continue
        order_rows.append({
            "ts_init": pd.Timestamp(o.ts_init, unit="ns", tz="UTC"),
            "ts_last": pd.Timestamp(o.ts_last, unit="ns", tz="UTC"),
            "symbol": str(o.instrument_id).split(".")[0],
            "side": o.side.name,
            "type": type(o).__name__,
            "qty": float(o.quantity.as_double()),
            "filled_qty": float(o.filled_qty.as_double()),
            "price": float(o.price.as_double()) if o.has_price else None,
            "avg_px": float(o.avg_px) if o.avg_px else None,
            "status": o.status.name,
            "reduce_only": bool(o.is_reduce_only() if callable(o.is_reduce_only) else o.is_reduce_only),
            "client_order_id": str(o.client_order_id),
        })
    fills = pd.DataFrame(order_rows).sort_values("ts_last") if order_rows else pd.DataFrame()
    fills.to_csv(OUT / f"fills_{out_suffix}.csv", index=False)

    pos_rows = []
    for pos in list(engine.cache.positions_closed()) + list(engine.cache.positions_open()):
        pos_rows.append({
            "symbol": str(pos.instrument_id).split(".")[0],
            "side": "LONG" if pos.is_long else "SHORT",
            "qty": float(pos.quantity.as_double()),
            "entry_ts": pd.Timestamp(pos.ts_opened, unit="ns", tz="UTC"),
            "entry_px": float(pos.avg_px_open),
            "exit_ts": pd.Timestamp(pos.ts_closed, unit="ns", tz="UTC") if pos.ts_closed else None,
            "exit_px": float(pos.avg_px_close) if pos.avg_px_close else None,
            "realized_pnl": float(pos.realized_pnl.as_double()) if pos.realized_pnl else 0.0,
            "is_closed": bool(pos.is_closed),
        })
    positions = pd.DataFrame(pos_rows).sort_values("entry_ts") if pos_rows else pd.DataFrame()
    positions.to_csv(OUT / f"positions_{out_suffix}.csv", index=False)

    sig_rows = []
    trade_rows = []
    for st in STRATS:
        sig_rows.extend(getattr(st, "signal_rows", []))
        trade_rows.extend(getattr(st, "trades", []))
    pd.DataFrame(sig_rows).to_csv(OUT / f"signals_{out_suffix}.csv", index=False)
    trades_df = pd.DataFrame(trade_rows).sort_values("entry_ts") if trade_rows else pd.DataFrame()
    trades_df.to_csv(OUT / f"trades_{out_suffix}.csv", index=False)

    acct = engine.portfolio.account(venue=Venue("OKX"))
    ccy = Currency.from_str("USDT")
    final = float(acct.balance_total(ccy).as_double())
    summary = {
        "scenario": scenario, "limit_mode": limit_mode, "limit_bps": limit_bps,
        "offset_mult": offset_mult, "sl_mult": sl_mult, "pullback_mult": pullback_mult,
        "final_balance": final, "net_pnl": final - 94348.44352920,
        "fills": int(len(fills)), "positions": int(len(positions)),
        "signals": len(sig_rows),
    }
    return summary, positions, fills


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", default="base",
                    choices=["base", "tp1_full", "tp1_partial", "no_cooldown"])
    ap.add_argument("--limit-mode", default="atr", choices=["atr", "bps"])
    ap.add_argument("--limit-bps", type=float, default=5.0)
    ap.add_argument("--offset-mult", type=float, default=0.2)
    ap.add_argument("--sl-mult", type=float, default=1.5)
    ap.add_argument("--pullback", type=float, default=0.5)
    ap.add_argument("--suffix", default=None)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    for s in SYMBOLS:
        build_warmups(s)
    suffix = a.suffix or a.scenario
    summary, positions, fills = run(a.scenario, a.limit_mode, a.limit_bps, a.offset_mult, a.sl_mult, a.pullback, suffix)
    print(json.dumps(summary, indent=2))
    (OUT / f"summary_{suffix}.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
