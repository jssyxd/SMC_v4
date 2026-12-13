#!/usr/bin/env python3
"""Long-horizon NautilusTrader run of the retained SMC v4 rules on Binance 15m data.

Used to obtain a multi-year trade series for factor/rolling-win-rate research and for
monthly IS/OOS + natural-year + Monte Carlo analysis. No live-log restarts or guards.
"""
from __future__ import annotations

import json
import math
import os
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import polars as pl

sys.path.append(str(Path(__file__).resolve().parents[1] / "smc_matrix_v2"))
from smc_core import EvidentialFilter, SMCFeatures  # noqa: E402

from nautilus_trader.backtest.config import BacktestEngineConfig
from nautilus_trader.backtest.engine import BacktestEngine
from nautilus_trader.backtest.models import MakerTakerFeeModel
from nautilus_trader.common.config import LoggingConfig
from nautilus_trader.config import StrategyConfig
from nautilus_trader.model.data import Bar, BarSpecification, BarType
from nautilus_trader.model.enums import (
    AccountType, AggregationSource, BarAggregation, OmsType, OrderSide, PriceType, TimeInForce,
)
from nautilus_trader.model.identifiers import InstrumentId, StrategyId, Symbol, Venue
from nautilus_trader.model.instruments import CryptoPerpetual
from nautilus_trader.model.objects import Currency, Money, Price, Quantity
from nautilus_trader.trading.strategy import Strategy

ROOT = Path(os.environ.get("DATABASE_ROOT", "W:/database"))
OUT = Path(__file__).resolve().parent
DATA = ROOT / "03_governed_lake/v2_parquet_lake/crypto/futures_um"

START = pd.Timestamp("2024-01-01", tz="UTC")
END = pd.Timestamp("2026-12-12", tz="UTC")
BAR = pd.Timedelta(minutes=15)

UNIVERSE = {
    "BTCUSDT": dict(ct_val=0.01, prec=1, tag="001", min_score=60.0),
    "ETHUSDT": dict(ct_val=0.10, prec=2, tag="002", min_score=60.0),
    "SOLUSDT": dict(ct_val=1.00, prec=2, tag="003", min_score=58.0),
    "BNBUSDT": dict(ct_val=0.01, prec=1, tag="004", min_score=60.0),
}
BASE = {"BTCUSDT": "BTC", "ETHUSDT": "ETH", "SOLUSDT": "SOL", "BNBUSDT": "BNB"}
ACTIVE: set = set()


class LongSMC(Strategy):
    def __init__(self, config, p):
        super().__init__(config)
        self.p = p
        self.feats = SMCFeatures()
        self.filter = EvidentialFilter(0.35, 0.40)
        self.in_position = False
        self.pos_side = 0
        self.entry_price = 0.0
        self.position_qty = 0.0
        self.stop_loss = 0.0
        self.tp1_price = 0.0
        self.tp2_price = 0.0
        self.tp1_filled = False
        self.pending_entry = None
        self.pending_entry_bars = 0
        self.pending_entry_dist = 0.0
        self.pending_exit = None
        self.pending_partial = False
        self.pending_reason = ""
        self.consec_losses = 0
        self.breaker_bars = 0
        self.trades = []

    def on_start(self):
        iid = InstrumentId.from_str(self.p.instrument_id)
        spec = BarSpecification(15, BarAggregation.MINUTE, PriceType.LAST)
        self.bt = BarType(iid, spec, AggregationSource.EXTERNAL)
        self.subscribe_bars(self.bt)
        for r in self.p.warmup:
            self.feats.update(r["open"], r["high"], r["low"], r["close"], r["volume"])

    def on_bar(self, bar: Bar):
        o, h, l, c = float(bar.open), float(bar.high), float(bar.low), float(bar.close)
        v = float(bar.volume)
        self.feats.update(o, h, l, c, v)
        iid = InstrumentId.from_str(self.p.instrument_id)
        net = float(self.portfolio.net_position(iid))
        if net == 0 and self.in_position:
            self.in_position = False
            self.pos_side = 0
            self.position_qty = 0.0
            ACTIVE.discard(self.p.symbol)
        elif net != 0:
            self.in_position = True
            self.pos_side = 1 if net > 0 else -1
            self.position_qty = abs(net)
            pos = self.cache.positions_open(instrument_id=iid)
            if pos:
                self.entry_price = float(pos[0].avg_px_open)
            ACTIVE.add(self.p.symbol)

        if self.pending_entry is not None:
            self.pending_entry_bars += 1
            if self.pending_entry_bars >= 3:
                try:
                    self.cancel_order(self.pending_entry)
                except Exception:
                    pass
                self.pending_entry = None
                self.pending_entry_bars = 0
            return

        if self.in_position:
            self._manage(h, l)
            return

        if self.consec_losses >= 3:
            self.breaker_bars += 1
            if self.breaker_bars < 48:
                return
            self.consec_losses = 0
            self.breaker_bars = 0

        if self.p.symbol not in ACTIVE and len(ACTIVE) >= 4:
            return

        ft = self.feats.compute()
        sl, ss = ft["score_long"], ft["score_short"]
        d = 0
        score = 0.0
        if sl >= self.p.min_score and sl > ss:
            d, score = 1, sl
        elif ss >= self.p.min_score and ss > sl:
            d, score = -1, ss
        if d == 0:
            return
        gate = self.filter.evaluate(sl / 10.0, ss / 10.0)
        if not gate["passed"]:
            return

        sl_dist = max(ft["atr"] * 1.5, c * 0.005)
        account = self.portfolio.account(venue=Venue("BINANCE"))
        free = account.balance_free(Currency.from_str("USDT")) if account else None
        equity = float(free.as_double()) if free is not None else 0.0
        if equity <= 0:
            return
        alloc = equity * 0.90
        margin_ct = (c * self.p.ct_val) / 3.0
        max_margin = math.floor(alloc / (margin_ct + 1e-9))
        budget = equity * 0.01
        risk_ct = math.floor(budget / (sl_dist * self.p.ct_val + 1e-9))
        contracts = max(1, min(risk_ct, max_margin, 500))
        px = round(c - 0.20 * ft["atr"] if d == 1 else c + 0.20 * ft["atr"], self.p.trade_prec)
        order = self.order_factory.limit(
            instrument_id=iid,
            order_side=OrderSide.BUY if d == 1 else OrderSide.SELL,
            quantity=Quantity.from_int(contracts),
            price=Price.from_str(f"{px:.{self.p.trade_prec}f}"),
            time_in_force=TimeInForce.GTC,
        )
        self.pending_entry = order.client_order_id
        self.pending_entry_dist = sl_dist
        self.pending_entry_bars = 0
        self.submit_order(order)

    def _manage(self, h, l):
        if self.pending_exit is not None:
            return
        iid = InstrumentId.from_str(self.p.instrument_id)
        qty = int(abs(float(self.portfolio.net_position(iid))))
        if qty <= 0:
            return
        reason = ""
        exit_qty = qty
        partial = False
        if self.pos_side == 1:
            if l <= self.stop_loss:
                reason = "STOP_LOSS"
            elif not self.tp1_filled and h >= self.tp1_price and qty > 1:
                exit_qty = max(1, qty // 2)
                partial = exit_qty < qty
                reason = "TP1_PARTIAL" if partial else "TP1"
            elif h >= self.tp2_price:
                reason = "TP2"
        else:
            if h >= self.stop_loss:
                reason = "STOP_LOSS"
            elif not self.tp1_filled and l <= self.tp1_price and qty > 1:
                exit_qty = max(1, qty // 2)
                partial = exit_qty < qty
                reason = "TP1_PARTIAL" if partial else "TP1"
            elif l <= self.tp2_price:
                reason = "TP2"
        if not reason:
            return
        order = self.order_factory.market(
            instrument_id=iid,
            order_side=OrderSide.SELL if self.pos_side == 1 else OrderSide.BUY,
            quantity=Quantity.from_int(exit_qty),
            reduce_only=True,
        )
        self.pending_exit = order.client_order_id
        self.pending_partial = partial
        self.pending_reason = reason
        self.submit_order(order)

    def on_order_filled(self, event):
        iid = InstrumentId.from_str(self.p.instrument_id)
        px = float(event.last_px)
        qty = float(event.last_qty)
        if self.pending_entry is not None and event.client_order_id == self.pending_entry:
            net = float(self.portfolio.net_position(iid))
            if net != 0:
                pos = self.cache.positions_open(instrument_id=iid)
                self.entry_price = float(pos[0].avg_px_open) if pos else px
                self.in_position = True
                self.pos_side = 1 if net > 0 else -1
                self.position_qty = abs(net)
                self.tp1_filled = False
                d = self.pending_entry_dist
                self.stop_loss = px - self.pos_side * d
                self.tp1_price = px + self.pos_side * 1.5 * d
                self.tp2_price = px + self.pos_side * 2.0 * d
                ACTIVE.add(self.p.symbol)
                self._open = {"symbol": self.p.symbol, "side": "LONG" if self.pos_side == 1 else "SHORT",
                              "qty": abs(net), "entry_ts": pd.Timestamp(int(event.ts_event), unit="ns", tz="UTC"),
                              "entry_px": px, "sl": self.stop_loss, "tp1": self.tp1_price,
                              "tp2": self.tp2_price,
                              "entry_fee": float(event.commission.as_double()) if getattr(event, "commission", None) else 0.0}
            self.pending_entry = None
            self.pending_entry_bars = 0
            return

        if self.pending_exit is not None and event.client_order_id == self.pending_exit:
            self.pending_exit = None
            pnl = (px - self.entry_price) * qty * self.p.ct_val * self.pos_side
            rec = dict(getattr(self, "_open", None) or {})
            rec.update({"exit_ts": pd.Timestamp(int(event.ts_event), unit="ns", tz="UTC"),
                        "exit_px": px, "exit_qty": qty, "reason": self.pending_reason, "pnl": pnl,
                        "exit_fee": float(event.commission.as_double()) if getattr(event, "commission", None) else 0.0})
            self.trades.append(rec)
            if self.pending_partial:
                self.tp1_filled = True
                self.stop_loss = self.entry_price
                rem = abs(float(self.portfolio.net_position(iid)))
                self.position_qty = rem
                if rem <= 0:
                    self.in_position = False
                    ACTIVE.discard(self.p.symbol)
                    self._open = None
                return
            self.in_position = False
            self.pos_side = 0
            self.position_qty = 0.0
            ACTIVE.discard(self.p.symbol)
            self._open = None
            if pnl > 0:
                self.consec_losses = 0
                self.breaker_bars = 0
            else:
                self.consec_losses += 1


def instrument(sym: str, prec: int):
    m = UNIVERSE[sym]
    return CryptoPerpetual(
        instrument_id=InstrumentId.from_str(f"{sym}.BINANCE"),
        raw_symbol=Symbol(sym),
        base_currency=Currency.from_str(BASE[sym]),
        quote_currency=Currency.from_str("USDT"),
        settlement_currency=Currency.from_str("USDT"),
        is_inverse=False, price_precision=prec, size_precision=0,
        price_increment=Price.from_str(f"{10**-prec:.{prec}f}"),
        size_increment=Quantity.from_int(1),
        multiplier=Quantity.from_str(str(m["ct_val"])),
        margin_init=Decimal("0.3333333333"), margin_maint=Decimal("0.1666666666"),
        maker_fee=Decimal("0.0002"), taker_fee=Decimal("0.0005"),
        ts_event=0, ts_init=0,
    )


def main():
    engine = BacktestEngine(BacktestEngineConfig(logging=LoggingConfig(log_level="ERROR")))
    engine.add_venue(venue=Venue("BINANCE"), oms_type=OmsType.NETTING, account_type=AccountType.MARGIN,
                     starting_balances=[Money.from_str("100000 USDT")],
                     base_currency=Currency.from_str("USDT"), default_leverage=Decimal("3.0"),
                     fee_model=MakerTakerFeeModel(), bar_execution=True)
    bars = []
    for sym, m in UNIVERSE.items():
        p = DATA / sym / "15m" / f"{sym}_15m_consolidated.parquet"
        df = pl.read_parquet(p).to_pandas()
        df["dt"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        df = df[(df["dt"] >= START - 60 * BAR) & (df["dt"] < END)].sort_values("dt")
        decimals = df[["open", "high", "low", "close"]].astype(str).apply(
            lambda col: col.str.split(".").str[1].str.len().max()).max()
        prec = max(int(decimals), m["prec"])
        warm = df[df["dt"] < START].tail(60)[["open", "high", "low", "close", "volume"]].to_dict("records")
        engine.add_instrument(instrument(sym, prec))
        cfg = StrategyConfig(strategy_id=f"SMC-{BASE[sym]}",
                             order_id_tag=m["tag"])
        params = SimpleNamespace(
            symbol=sym, instrument_id=f"{sym}.BINANCE", ct_val=m["ct_val"],
            trade_prec=m["prec"], min_score=m["min_score"], warmup=warm,
        )
        st = LongSMC(cfg, params)
        engine.add_strategy(st)
        STRATS.append(st)
        bt = BarType(InstrumentId.from_str(f"{sym}.BINANCE"),
                     BarSpecification(15, BarAggregation.MINUTE, PriceType.LAST),
                     AggregationSource.EXTERNAL)
        for r in df[df["dt"] >= START].itertuples():
            ts = int((r.dt + BAR).timestamp() * 1e9)
            bars.append(Bar(bt, Price(r.open, prec), Price(r.high, prec), Price(r.low, prec),
                            Price(r.close, prec), Quantity.from_int(int(round(r.volume))), ts, ts))
    bars.sort(key=lambda b: b.ts_event)
    engine.add_data(bars)
    print(f"bars={len(bars)} running ...", flush=True)
    engine.run()
    rows = []
    for st in STRATS:
        rows.extend(getattr(st, "trades", []))
    df = pd.DataFrame(rows).sort_values("entry_ts")
    df.to_csv(OUT / "trades_long_binance.csv", index=False)
    acct = engine.portfolio.account(venue=Venue("BINANCE"))
    final = float(acct.balance_total(Currency.from_str("USDT")).as_double())
    summary = {"trades": len(df), "final_balance": final, "net_pnl": final - 100000,
               "start": str(START), "end": str(END), "symbols": list(UNIVERSE)}
    (OUT / "long_backtest_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


STRATS = []


if __name__ == "__main__":
    main()
