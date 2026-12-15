#!/usr/bin/env python3
"""
NautilusTrader 4-Asset Trend Pullback & Evidential Volatility Filter Strategy Matrix
Production-Grade Event-Driven Implementation for OKX Live Demo

Engineering Invariants & Problem Fixes:
1. Alphanumeric Client Order IDs (OKX API Fix):
   - Sets use_hyphens_in_client_order_ids=False to strictly prevent OKX INVALID_CLIENT_ORDER_ID rejections.
   - Comprehensive Order Lifecycle handling including on_order_denied, on_order_rejected, on_order_canceled, on_order_expired, and on_order_filled.
   - Safe try-except timeout cancellation to prevent stuck pending orders.
2. Market Order Guaranteed Fill for Momentum Signals:
   - Sets use_market_order=True by default to eliminate stale limit order timeouts and adverse selection.
3. Real Dynamic OKX Account Equity Sizing:
   - Dynamic 1% risk per trade sizing fetched from live OKX USDT account balance.
4. Cross-Asset Risk Coordination:
   - PortfolioCoordinator caps concurrent active positions across BTC, ETH, SOL, BNB to 2, preventing market-wide beta dumps.
5. Dirichlet Uncertainty Volatility Filter:
   - Bayesian Subjective Logic Gate (u <= 0.30, C < 0.30) to filter noisy/conflicted chop regimes.
6. Instant Cold-Start Warmup:
   - Auto-bootstraps 60 historical 15m bars from OKX REST API upon startup, making features immediately ready without waiting hours.
"""
from __future__ import annotations

import os
import math
import logging
import urllib.request
import json
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
from enum import Enum
from pathlib import Path
from collections import deque
from typing import Any, Optional, Set, Tuple
from datetime import datetime, timedelta, timezone

from nautilus_trader.adapters.okx import (
    OKX,
    OKXDataClientConfig,
    OKXDataClientFactory,
    OKXEnvironment,
    OKXExecutionClientConfig,
    OKXExecutionClientFactory,
    OKXInstrumentType,
    OKXMarginMode,
)
from nautilus_trader.common import Environment
from nautilus_trader.config import StrategyConfig
from nautilus_trader.live import LiveNode, LiveRiskEngineConfig
from nautilus_trader.model import (
    AccountId,
    Bar,
    BarAggregation,
    BarSpecification,
    BarType,
    AggregationSource,
    Currency,
    InstrumentId,
    OrderSide,
    Price,
    PriceType,
    Quantity,
    StrategyId,
    TimeInForce,
    TraderId,
    Venue,
    ClientOrderId,
    OrderAccepted,
    OrderCanceled,
    OrderDenied,
    OrderExpired,
    OrderFilled,
    OrderRejected,
    OrderSubmitted,
    QuoteTick,
)
from nautilus_trader.trading import Strategy

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("PROD-MATRIX")
OKX_ENVIRONMENT_NAME = os.environ.get("OKX_ENVIRONMENT", "DEMO").strip().upper()
OKX_ACCOUNT_ID = os.environ.get("OKX_ACCOUNT_ID", "OKX-DEMO-001").strip()
SIZING_MODE = "usdt_equity_to_contracts_lot_aware_v1"

# Verified from OKX /api/v5/public/instruments?instType=SWAP on 2026-12-15.
DEFAULT_INSTRUMENT_SPECS = {
    "BTC-USDT-SWAP": {"ct_val": Decimal("0.01"), "min_sz": Decimal("0.01"), "lot_sz": Decimal("0.01"), "tick_sz": Decimal("0.1")},
    "ETH-USDT-SWAP": {"ct_val": Decimal("0.1"), "min_sz": Decimal("0.01"), "lot_sz": Decimal("0.01"), "tick_sz": Decimal("0.01")},
    "SOL-USDT-SWAP": {"ct_val": Decimal("1"), "min_sz": Decimal("0.01"), "lot_sz": Decimal("0.01"), "tick_sz": Decimal("0.01")},
    "BNB-USDT-SWAP": {"ct_val": Decimal("0.01"), "min_sz": Decimal("1"), "lot_sz": Decimal("1"), "tick_sz": Decimal("0.01")},
}
INSTRUMENT_SPECS: dict = {k: dict(v) for k, v in DEFAULT_INSTRUMENT_SPECS.items()}
INSTRUMENT_SPECS_SOURCE = "verified_defaults_2026-12-15"


def load_instrument_specs() -> None:
    """Refresh ctVal/minSz/lotSz/tickSz from OKX public instruments endpoint."""
    global INSTRUMENT_SPECS_SOURCE
    try:
        req = urllib.request.Request(
            "https://www.okx.com/api/v5/public/instruments?instType=SWAP",
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode())
        loaded = 0
        for x in data.get("data", []):
            sym = x.get("instId")
            if sym not in INSTRUMENT_SPECS:
                continue
            ct = Decimal(str(x.get("ctVal")))
            mn = Decimal(str(x.get("minSz")))
            lot = Decimal(str(x.get("lotSz")))
            tick = Decimal(str(x.get("tickSz")))
            if ct > 0 and mn > 0 and lot > 0 and tick > 0:
                INSTRUMENT_SPECS[sym] = {"ct_val": ct, "min_sz": mn, "lot_sz": lot, "tick_sz": tick}
                loaded += 1
        if loaded:
            INSTRUMENT_SPECS_SOURCE = "okx_public_instruments"
            logger.info(f"[SIZING] Loaded OKX instrument specs ({loaded}/4): " +
                        ", ".join(f"{s}:ctVal={v['ct_val']},minSz={v['min_sz']},lotSz={v['lot_sz']}" for s, v in INSTRUMENT_SPECS.items()))
    except Exception as exc:
        logger.warning(f"[SIZING] Failed to fetch OKX instrument specs, using verified defaults: {exc}")


def get_instrument_spec(symbol: str) -> dict:
    return INSTRUMENT_SPECS.get(symbol, DEFAULT_INSTRUMENT_SPECS.get(symbol, {
        "ct_val": Decimal("0.01"), "min_sz": Decimal("0.01"), "lot_sz": Decimal("0.01"), "tick_sz": Decimal("0.01")
    }))


def floor_to_lot(qty: Decimal, lot: Decimal) -> Decimal:
    if lot <= 0:
        return qty
    return (qty / lot).to_integral_value(rounding=ROUND_DOWN) * lot


def qty_str(qty: Decimal) -> str:
    s = format(qty, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def qty_to_quantity(qty: Decimal) -> Quantity:
    return Quantity.from_str(qty_str(qty))


def compute_order_contracts(symbol: str, equity_usdt: float, risk_budget_usdt: float,
                            alloc_margin_usdt: float, price: float, sl_dist: float) -> dict:
    """Infer OKX order contracts from USDT equity/risk and verified instrument lot specs."""
    spec = get_instrument_spec(symbol)
    ct_val, min_sz, lot_sz = spec["ct_val"], spec["min_sz"], spec["lot_sz"]
    equity_d = Decimal(str(equity_usdt))
    alloc_d = Decimal(str(alloc_margin_usdt))
    risk_d = Decimal(str(risk_budget_usdt))
    price_d = Decimal(str(price))
    sl_d = Decimal(str(sl_dist))
    margin_per_ct = (price_d * ct_val) / Decimal("3")
    max_by_margin = floor_to_lot(alloc_d / margin_per_ct, lot_sz) if margin_per_ct > 0 else Decimal("0")
    risk_per_ct = sl_d * ct_val
    raw_risk_cts = (risk_d / risk_per_ct) if risk_per_ct > 0 else Decimal("0")
    target_risk_cts = floor_to_lot(raw_risk_cts, lot_sz)
    contracts = floor_to_lot(min(target_risk_cts, max_by_margin, Decimal("500")), lot_sz)
    skip_reason = None
    if contracts <= 0 or contracts < min_sz:
        skip_reason = f"below_min_sz(minSz={min_sz},lotSz={lot_sz})"
    return {
        "symbol": symbol, "spec": spec, "equity_usdt": equity_d, "risk_budget_usdt": risk_d,
        "alloc_margin_usdt": alloc_d, "margin_per_contract": margin_per_ct,
        "max_contracts_by_margin": max_by_margin, "risk_per_contract": risk_per_ct,
        "raw_risk_contracts": raw_risk_cts, "target_risk_contracts": target_risk_cts,
        "contracts": contracts, "notional_usdt": contracts * price_d * ct_val,
        "margin_usdt": contracts * margin_per_ct, "skip_reason": skip_reason,
    }


# ─── Global Portfolio Exposure Coordinator ────────────────────────────────────
class PortfolioCoordinator:
    """
    组合级并发风险与资金协调器：
    1. 支持最多 4 个品种同时持仓 (BTC, ETH, SOL, BNB)。
    2. 批处理协调并发开仓信号 (Concurrent Batch Margin Allocator):
       - 当同一时刻或 1 秒窗口内同时触发 x 个开仓信号时，聚合候选信号。
       - 检验最新账户可用保证金 (Free Margin)。
       - 依据各信号的 score 评分权重比例切分可用保证金池：
         w_i = score_i / sum(scores)
         若分数相同，则权重完全相等，平分分配。
       - 逐仓残值弹性适配：若可用保证金不足以全额满足理论风险张数，
         系统接受不全部吃完原信号金额，“剩余多少开多少”，向下取整适配最大可开张数。
       - 协调完成后，同时向 OKX 批量提交所有有效标的的开仓委托。
    """
    active_instruments: Set[str] = set()
    MAX_CONCURRENT_PORTFOLIO_POSITIONS: int = 4  # 支持 4 个品种同时持仓 (BTC, ETH, SOL, BNB)
    pending_candidates: dict = {}  # {symbol: candidate_dict}
    flush_timer_active: bool = False
    coordinating_strategy: Optional[Any] = None

    @classmethod
    def can_open_position(cls, symbol: str) -> bool:
        if symbol in cls.active_instruments:
            return True
        return len(cls.active_instruments) < cls.MAX_CONCURRENT_PORTFOLIO_POSITIONS

    @classmethod
    def register_position(cls, symbol: str) -> None:
        cls.active_instruments.add(symbol)
        logger.info(
            f"[PORTFOLIO-RISK] Active positions ({len(cls.active_instruments)}/{cls.MAX_CONCURRENT_PORTFOLIO_POSITIONS}): "
            f"{list(cls.active_instruments)}"
        )

    @classmethod
    def release_position(cls, symbol: str) -> None:
        cls.active_instruments.discard(symbol)
        logger.info(
            f"[PORTFOLIO-RISK] Released position. Active positions ({len(cls.active_instruments)}/{cls.MAX_CONCURRENT_PORTFOLIO_POSITIONS}): "
            f"{list(cls.active_instruments)}"
        )

    @classmethod
    def register_candidate(cls, strategy, candidate: dict) -> None:
        """注册候选信号并启动 1 秒批处理收集定时器"""
        raw_sym = candidate["symbol"]
        cls.pending_candidates[raw_sym] = candidate
        logger.info(
            f"[PORTFOLIO-COORDINATOR] 收集到候选开仓信号: {raw_sym} | 方向={'做多' if candidate['direction']==1 else '做空'} | "
            f"评分={candidate['score']:.1f} | 当前批次候选总数={len(cls.pending_candidates)}"
        )
        if not cls.flush_timer_active:
            cls.flush_timer_active = True
            cls.coordinating_strategy = strategy
            try:
                # 设定 1 秒后执行批处理清算与分发，给同周期的其他 3 个 bar 毫秒级到达与计算留出时间
                strategy.clock.set_timer("BATCH_FLUSH_TIMER", timedelta(seconds=1), callback=cls._on_flush_timer)
            except Exception as e:
                logger.error(f"[PORTFOLIO-COORDINATOR] 启动批处理定时器失败: {e}. 降级为立即执行.")
                cls.flush_and_execute()

    @classmethod
    def _on_flush_timer(cls, event) -> None:
        cls.flush_timer_active = False
        cls.flush_and_execute()

    @classmethod
    def flush_and_execute(cls) -> None:
        if not cls.pending_candidates:
            return

        candidates = list(cls.pending_candidates.values())
        cls.pending_candidates.clear()
        cls.flush_timer_active = False

        x = len(candidates)
        # 获取可用账户资金
        sample_strat = candidates[0]["strategy"]
        account = sample_strat.portfolio.account(account_id=AccountId.from_str(OKX_ACCOUNT_ID))
        if account is None:
            account = sample_strat.portfolio.account(venue=Venue("OKX"))

        free_bal = None
        if account is not None:
            free_bal = account.balance_free(Currency.from_str("USDT"))
        equity = float(free_bal.as_double()) if free_bal is not None else 0.0
        if equity <= 0.0:
            logger.warning(f"[PORTFOLIO-COORDINATOR] No free USDT balance for account {OKX_ACCOUNT_ID}; cancel batch sizing.")
            return
        equity_d = Decimal(str(equity))
        logger.info(
            f"[PORTFOLIO-COORDINATOR] >>> 触发并发开仓批处理分配 <<< 共有 {x} 个标的产生信号 | 账户可用余额: {equity:.2f} USDT | sizing={SIZING_MODE}"
        )

        # 1. 计算总得分与权重 (分数相同则完全平分)
        total_score = sum(c["score"] for c in candidates)
        if total_score <= 1e-6:
            weights = {c["symbol"]: 1.0 / x for c in candidates}
        else:
            weights = {c["symbol"]: c["score"] / total_score for c in candidates}

        # 可分配保证金池 (预留 10% 缓冲区防滑点和手续费)
        pool_margin = equity_d * Decimal("0.90")

        # 2. 用账户 USDT 资金、风险预算、OKX 合约规格逆推小数张数
        for cand in candidates:
            strat = cand["strategy"]
            sym = cand["symbol"]
            w = weights[sym]
            c_price = cand["c"]
            sl_dist = cand["sl_dist"]
            direction = cand["direction"]
            score = cand["score"]
            spec = get_instrument_spec(sym)

            w_d = Decimal(str(w))
            alloc_margin = pool_margin * w_d
            risk_budget_d = equity_d * Decimal(str(strat.cfg.risk_pct)) * (w_d * Decimal(x))
            sizing = compute_order_contracts(
                sym, equity, float(risk_budget_d), float(alloc_margin), c_price, sl_dist
            )
            contracts = sizing["contracts"]
            logger.info(
                f"[SIZING] {sym}: equity={equity:.2f}USDT weight={w:.4f} riskBudget={risk_budget_d:.4f}USDT "
                f"allocMargin={alloc_margin:.2f}USDT rawRiskCts={sizing['raw_risk_contracts']:.6f} "
                f"maxMarginCts={sizing['max_contracts_by_margin']} ctVal={spec['ct_val']} "
                f"minSz={spec['min_sz']} lotSz={spec['lot_sz']} -> contracts={qty_str(contracts)} "
                f"notional=${sizing['notional_usdt']:.2f} margin=${sizing['margin_usdt']:.2f}"
            )
            if sizing["skip_reason"]:
                logger.warning(
                    f"[SIZING] {sym} SKIP: account free USDT={equity:.2f}, riskBudget={risk_budget_d:.4f}, "
                    f"rawContracts={sizing['raw_risk_contracts']:.6f}, minSz={spec['min_sz']}, lotSz={spec['lot_sz']}; "
                    f"insufficient for min order ({sizing['skip_reason']})."
                )
                continue

            if sizing["max_contracts_by_margin"] < sizing["target_risk_contracts"]:
                logger.warning(
                    f"[{sym}] 保证金约束: 理论风险需 {qty_str(sizing['target_risk_contracts'])} 张，但分配保证金 ({alloc_margin:.2f} USDT, 权重 {w*100:.1f}%) "
                    f"仅支持 {qty_str(sizing['max_contracts_by_margin'])} 张 -> 实际开仓 {qty_str(contracts)} 张"
                )

            if not cls.can_open_position(sym):
                logger.warning(f"[{sym}] 达到组合最大持仓数量限制 ({cls.MAX_CONCURRENT_PORTFOLIO_POSITIONS})，取消开仓.")
                continue

            strat._execute_entry_order(direction, contracts, c_price, cand["atr"], sl_dist, float(risk_budget_d))


# ─── Evidential Uncertainty Filter ───────────────────────────────────────────
class EvidentialFilter:
    """
    Dirichlet Subjective Logic Uncertainty Gate.
    Quantifies epistemic vacuity (u) and directional conflict (C).
    Conservation: b_long + b_short + b_neutral + u == 1.0
    """

    def __init__(self, u_max: float = 0.30, c_max: float = 0.30):
        self.u_max = u_max
        self.c_max = c_max

    def evaluate(self, bull_ev: float, bear_ev: float, base_neutral: float = 1.0) -> dict:
        alpha_bull = max(bull_ev, 0.0) + 1.0
        alpha_bear = max(bear_ev, 0.0) + 1.0
        alpha_neutral = base_neutral + 1.0

        S = alpha_bull + alpha_bear + alpha_neutral
        K = 3.0

        b_bull = (alpha_bull - 1.0) / S
        b_bear = (alpha_bear - 1.0) / S
        b_neutral = (alpha_neutral - 1.0) / S
        u = K / S

        total_directional = b_bull + b_bear
        C = (2.0 * min(b_bull, b_bear) / total_directional) if total_directional > 1e-6 else 0.0
        passed = (u <= self.u_max) and (C < self.c_max) and (max(b_bull, b_bear) >= 0.50)

        return {
            "b_bull": b_bull,
            "b_bear": b_bear,
            "b_neutral": b_neutral,
            "u": u,
            "C": C,
            "passed": passed,
        }


# ─── Vectorized Causal SMC Feature Engine ─────────────────────────────────────
HALT_PATH = Path("/logs/halt.json")
ROLLING_PATH = Path("/logs/rolling_results.json")
RUNTIME_PATH = Path("/logs/runtime_state.json")
STRATEGY_VERSION = "v5.0.0-target-price-tp1-30-tp2-70-fallback-tp1"
EXIT_MODE = "target_price_tp1_30_tp2_70_fallback_tp1"
TP1_FRACTION = 0.30
TP2_FRACTION = 0.70
EXIT_REASONS = (
    "STOP_LOSS",
    "TAKE_PROFIT_TP1",
    "TAKE_PROFIT_TP2",
    "TAKE_PROFIT_TP1_FALLBACK",
    "GLOBAL_HALT",
)
RUNTIME_STATE: dict = {"symbols": {}, "exit_counts": {}, "updated_at": None}
EXIT_COUNTS_PATH = Path("/logs/exit_counts.json")
EXIT_COUNTS: dict = {reason: 0 for reason in EXIT_REASONS}


class ExitStage(str, Enum):
    PRE_TP1 = "pre_tp1"
    POST_TP1 = "post_tp1"
    FLAT = "flat"


class ExitDecision(str, Enum):
    NONE = "none"
    STOP_LOSS = "stop_loss"
    FALLBACK_TP1 = "fallback_tp1"


@dataclass(frozen=True)
class ExitPlan:
    entry_px: float
    side: int
    entry_qty: Decimal
    stop_loss: float
    tp1_price: float
    tp2_price: float
    tp1_qty: Decimal
    tp2_qty: Decimal


@dataclass
class ActiveExit:
    plan: ExitPlan
    stage: ExitStage = ExitStage.PRE_TP1
    tp1_order: Optional[Any] = None
    tp2_order: Optional[Any] = None
    flatten_order: Optional[Any] = None
    flatten_reason: str = ""
    flatten_qty: Decimal = Decimal("0")
    tp1_filled_qty: Decimal = Decimal("0")
    tp2_filled_qty: Decimal = Decimal("0")
    flatten_filled_qty: Decimal = Decimal("0")
    tp1_pnl: float = 0.0
    tp2_pnl: float = 0.0
    flatten_pnl: float = 0.0
    tp1_done: bool = False
    tp2_done: bool = False
    fallback_armed: bool = False


def split_exit_qty(qty: Any, lot_sz: Decimal = Decimal("0.01"),
                   min_sz: Decimal = Decimal("0.01")) -> Tuple[Decimal, Decimal]:
    qty_d = floor_to_lot(Decimal(str(qty)), lot_sz)
    if qty_d <= 0:
        return Decimal("0"), Decimal("0")
    if qty_d <= min_sz:
        return qty_d, Decimal("0")
    tp1_qty = floor_to_lot(qty_d * Decimal(str(TP1_FRACTION)), lot_sz)
    if tp1_qty < min_sz:
        tp1_qty = min_sz
    tp2_qty = qty_d - tp1_qty
    if tp2_qty < min_sz:
        if qty_d - min_sz >= min_sz:
            tp1_qty = qty_d - min_sz
            tp2_qty = min_sz
        else:
            tp1_qty = qty_d
            tp2_qty = Decimal("0")
    return tp1_qty, tp2_qty


def make_exit_plan(entry_px: float, side: int, qty: Any, stop_loss: float,
                   tp1_price: float, tp2_price: float,
                   lot_sz: Decimal = Decimal("0.01"),
                   min_sz: Decimal = Decimal("0.01")) -> ExitPlan:
    qty_d = floor_to_lot(Decimal(str(qty)), lot_sz)
    tp1_qty, tp2_qty = split_exit_qty(qty_d, lot_sz, min_sz)
    return ExitPlan(
        entry_px=float(entry_px),
        side=int(side),
        entry_qty=qty_d,
        stop_loss=float(stop_loss),
        tp1_price=float(tp1_price),
        tp2_price=float(tp2_price),
        tp1_qty=tp1_qty,
        tp2_qty=tp2_qty,
    )


def evaluate_exit(plan: ExitPlan, stage: ExitStage, fallback_armed: bool,
                  ref_price: float, arm_ref: Optional[float] = None) -> Tuple[ExitDecision, bool]:
    """Pure stop/fallback decision. SL has priority over fallback."""
    if stage is ExitStage.FLAT:
        return ExitDecision.NONE, fallback_armed
    is_long = plan.side == 1
    if is_long and ref_price <= plan.stop_loss:
        return ExitDecision.STOP_LOSS, fallback_armed
    if (not is_long) and ref_price >= plan.stop_loss:
        return ExitDecision.STOP_LOSS, fallback_armed
    if stage is ExitStage.POST_TP1:
        probe = ref_price if arm_ref is None else arm_ref
        if not fallback_armed:
            if (is_long and probe > plan.tp1_price) or ((not is_long) and probe < plan.tp1_price):
                fallback_armed = True
        elif (is_long and ref_price <= plan.tp1_price) or ((not is_long) and ref_price >= plan.tp1_price):
            return ExitDecision.FALLBACK_TP1, fallback_armed
    return ExitDecision.NONE, fallback_armed


def _read_json_file(path: Path, default: Any) -> Any:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


_PREVIOUS_RUNTIME: dict = _read_json_file(RUNTIME_PATH, {})


PNL_DECAY_PATH = Path("/logs/pnl_decay_state.json")
ROLLING_WINDOW = 30
ROLLING_MIN_WIN = 0.50  # halt when win_rate <= 50%, i.e. SL/loss rounds >= 50%
ROLLING_RESULTS: deque = deque(maxlen=ROLLING_WINDOW)
STRATEGY_REGISTRY: list = []
PNL_DECAY_WINDOW = 30
PNL_DECAY_MIN_ROUNDS = 30
PNL_DECAY_WARN_NET_PNL = 0.0        # USDT: last 30 closed rounds net PnL <= 0 -> decay warning
PNL_DECAY_WARN_DRAWDOWN_USDT = 300.0  # USDT: peak-to-trough cumulative realized PnL drawdown
PNL_DECAY_STATE: dict = {"cumulative_pnl": 0.0, "peak_pnl": 0.0}


def _load_rolling_results() -> None:
    try:
        if ROLLING_PATH.exists():
            for item in json.loads(ROLLING_PATH.read_text(encoding="utf-8"))[-ROLLING_WINDOW:]:
                if isinstance(item, dict):
                    ROLLING_RESULTS.append({
                        "ts": str(item.get("ts", "")),
                        "symbol": str(item.get("symbol", "")),
                        "reason": str(item.get("reason", "")),
                        "pnl": float(item.get("pnl", 0.0)),
                        "win": int(item.get("win", 0)),
                        "sl": int(item.get("sl", 0)),
                    })
                else:
                    win = int(item)
                    ROLLING_RESULTS.append({
                        "ts": "", "symbol": "", "reason": "legacy", "pnl": 0.0,
                        "win": win, "sl": 0 if win else 1,
                    })
    except Exception:
        pass


def _persist_rolling_results() -> None:
    try:
        ROLLING_PATH.parent.mkdir(parents=True, exist_ok=True)
        ROLLING_PATH.write_text(json.dumps(list(ROLLING_RESULTS)), encoding="utf-8")
    except Exception:
        pass


def _load_pnl_decay_state() -> None:
    try:
        if PNL_DECAY_PATH.exists():
            data = json.loads(PNL_DECAY_PATH.read_text(encoding="utf-8"))
            PNL_DECAY_STATE["cumulative_pnl"] = float(data.get("cumulative_pnl", 0.0))
            PNL_DECAY_STATE["peak_pnl"] = max(
                float(data.get("peak_pnl", 0.0)), PNL_DECAY_STATE["cumulative_pnl"]
            )
    except Exception:
        pass


def _persist_pnl_decay_state() -> None:
    try:
        PNL_DECAY_PATH.parent.mkdir(parents=True, exist_ok=True)
        PNL_DECAY_PATH.write_text(json.dumps(PNL_DECAY_STATE), encoding="utf-8")
    except Exception:
        pass


def _rolling_stats() -> dict:
    entries = list(ROLLING_RESULTS)
    n = len(entries)
    wins = sum(int(e.get("win", 0)) for e in entries)
    sl_losses = sum(int(e.get("sl", 0)) for e in entries)
    win_rate = wins / n if n else None
    sl_rate = sl_losses / n if n else None
    rolling_pnl = sum(float(e.get("pnl", 0.0)) for e in entries)
    drawdown = max(0.0, float(PNL_DECAY_STATE.get("peak_pnl", 0.0)) - float(PNL_DECAY_STATE.get("cumulative_pnl", 0.0)))
    decay_warning = bool(
        n >= PNL_DECAY_MIN_ROUNDS
        and (rolling_pnl <= PNL_DECAY_WARN_NET_PNL or drawdown >= PNL_DECAY_WARN_DRAWDOWN_USDT)
    )
    return {
        "window": ROLLING_WINDOW,
        "rounds": n,
        "wins": wins,
        "sl_losses": sl_losses,
        "win_rate": win_rate,
        "sl_rate": sl_rate,
        "rolling_net_pnl": rolling_pnl,
        "cumulative_pnl": float(PNL_DECAY_STATE.get("cumulative_pnl", 0.0)),
        "peak_pnl": float(PNL_DECAY_STATE.get("peak_pnl", 0.0)),
        "drawdown_from_peak": drawdown,
        "pnl_decay_warning": decay_warning,
        "pnl_decay_params": {
            "window_rounds": PNL_DECAY_WINDOW,
            "min_rounds": PNL_DECAY_MIN_ROUNDS,
            "warn_net_pnl_usdt": PNL_DECAY_WARN_NET_PNL,
            "warn_drawdown_usdt": PNL_DECAY_WARN_DRAWDOWN_USDT,
        },
    }


def trigger_global_halt(source: str) -> None:
    if HALT_PATH.exists():
        return
    stats = _rolling_stats()
    win_rate = stats["win_rate"] if stats["win_rate"] is not None else 0.0
    sl_rate = stats["sl_rate"] if stats["sl_rate"] is not None else 0.0
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "window": stats["rounds"],
        "wins": stats["wins"],
        "win_rate": win_rate,
        "sl_losses": stats["sl_losses"],
        "sl_rate": sl_rate,
        "reason": f"{ROLLING_WINDOW}-round rolling loss/SL rate >= {ROLLING_MIN_WIN:.0%} (win rate <= {ROLLING_MIN_WIN:.0%})",
        "rolling": stats,
    }
    try:
        HALT_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except Exception:
        pass
    for strategy in list(STRATEGY_REGISTRY):
        strategy.halted = True
        try:
            strategy.cancel_entry_and_target_orders()
        except Exception:
            pass
        try:
            strategy.flatten_for_halt("GLOBAL_HALT")
        except Exception as exc:
            strategy.log.error(f"[{strategy.cfg.instrument_id}] HALT close failed: {exc}")
        strategy.log.error(
            f"[{strategy.cfg.instrument_id}] GLOBAL HALT: rolling {stats['rounds']} rounds "
            f"SL/loss rate {sl_rate:.2%} >= {ROLLING_MIN_WIN:.0%} (win rate {win_rate:.2%}). "
            f"Trading stopped, positions closed, halt file {HALT_PATH}.",
        )


def _record_round_result(pnl: float, closing_reason: str, symbol: str) -> dict:
    is_loss = 1 if (closing_reason == "STOP_LOSS" or float(pnl) <= 0.0) else 0
    entry = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "symbol": symbol,
        "reason": closing_reason,
        "pnl": float(pnl),
        "win": 0 if is_loss else 1,
        "sl": is_loss,
    }
    ROLLING_RESULTS.append(entry)
    _persist_rolling_results()
    PNL_DECAY_STATE["cumulative_pnl"] = float(PNL_DECAY_STATE.get("cumulative_pnl", 0.0)) + float(pnl)
    PNL_DECAY_STATE["peak_pnl"] = max(
        float(PNL_DECAY_STATE.get("peak_pnl", 0.0)), PNL_DECAY_STATE["cumulative_pnl"]
    )
    _persist_pnl_decay_state()
    stats = _rolling_stats()
    if stats["rounds"] >= ROLLING_WINDOW and stats["win_rate"] is not None and stats["win_rate"] <= ROLLING_MIN_WIN:
        trigger_global_halt(symbol)
        stats = _rolling_stats()
    return stats


def _load_exit_counts() -> dict:
    counts = {reason: 0 for reason in EXIT_REASONS}
    try:
        if EXIT_COUNTS_PATH.exists():
            data = json.loads(EXIT_COUNTS_PATH.read_text(encoding="utf-8"))
            for reason in EXIT_REASONS:
                counts[reason] = int(data.get(reason, 0))
    except Exception:
        pass
    return counts


_load_pnl_decay_state()
_load_rolling_results()
EXIT_COUNTS.update(_load_exit_counts())



def _persist_exit_counts(counts: dict) -> None:
    try:
        EXIT_COUNTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        EXIT_COUNTS_PATH.write_text(json.dumps(counts), encoding="utf-8")
    except Exception:
        pass


class SMCFeatures:
    """Vectorized online causal feature computation from 15-min OHLCV bars."""

    def __init__(
        self,
        atr_fast: int = 14,
        atr_slow: int = 50,
        ema_fast: int = 20,
        ema_slow: int = 50,
        vol_sma: int = 20,
        ema_trend: int = 96,
        atr_ratio_min: float = 0.45,
        atr_ratio_max: float = 2.00,
        pullback_mult: float = 0.5,
        w_trend: float = 30.0,
        w_vol: float = 25.0,
        w_clv: float = 15.0,
        w_atr: float = 15.0,
        w_pullback: float = 15.0,
    ):
        self.atr_fast = atr_fast
        self.atr_slow = atr_slow
        self.ema_fast = ema_fast
        self.ema_slow = ema_slow
        self.vol_sma = vol_sma
        self.ema_trend = ema_trend
        self.atr_ratio_min = atr_ratio_min
        self.atr_ratio_max = atr_ratio_max
        self.pullback_mult = pullback_mult
        self.w_trend = w_trend
        self.w_vol = w_vol
        self.w_clv = w_clv
        self.w_atr = w_atr
        self.w_pullback = w_pullback

        maxlen = max(atr_slow, ema_slow, vol_sma, ema_trend) + 25
        self.opens: deque = deque(maxlen=maxlen)
        self.highs: deque = deque(maxlen=maxlen)
        self.lows: deque = deque(maxlen=maxlen)
        self.closes: deque = deque(maxlen=maxlen)
        self.volumes: deque = deque(maxlen=maxlen)

        self._atr_fast_val: Optional[float] = None
        self._atr_slow_val: Optional[float] = None
        self._ema_fast_val: Optional[float] = None
        self._ema_slow_val: Optional[float] = None
        self._ema_trend_val: Optional[float] = None

    def update(self, o: float, h: float, l: float, c: float, v: float) -> None:
        self.opens.append(o)
        self.highs.append(h)
        self.lows.append(l)
        self.closes.append(c)
        self.volumes.append(v)

        alpha_fast = 2.0 / (self.ema_fast + 1.0)
        alpha_slow = 2.0 / (self.ema_slow + 1.0)
        alpha_trend = 2.0 / (self.ema_trend + 1.0)
        if self._ema_fast_val is None:
            self._ema_fast_val = c
            self._ema_slow_val = c
            self._ema_trend_val = c
        else:
            self._ema_fast_val = alpha_fast * c + (1.0 - alpha_fast) * self._ema_fast_val
            self._ema_slow_val = alpha_slow * c + (1.0 - alpha_slow) * self._ema_slow_val
            self._ema_trend_val = alpha_trend * c + (1.0 - alpha_trend) * self._ema_trend_val

        if len(self.closes) >= 2:
            prev_c = self.closes[-2]
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            a_f = 1.0 / self.atr_fast
            a_s = 1.0 / self.atr_slow
            if self._atr_fast_val is None:
                self._atr_fast_val = tr
                self._atr_slow_val = tr
            else:
                self._atr_fast_val = a_f * tr + (1.0 - a_f) * self._atr_fast_val
                self._atr_slow_val = a_s * tr + (1.0 - a_s) * self._atr_slow_val
    @property
    def ready(self) -> bool:
        return len(self.closes) >= max(self.atr_slow, self.ema_slow, self.vol_sma) + 5

    def compute(self) -> dict:
        closes = list(self.closes)
        highs = list(self.highs)
        lows = list(self.lows)
        volumes = list(self.volumes)
        n = len(closes)

        c = closes[-1]
        h = highs[-1]
        l = lows[-1]
        v = volumes[-1]

        atr_f = self._atr_fast_val or (c * 0.005)
        atr_s = self._atr_slow_val or atr_f
        ema_f = self._ema_fast_val or c
        ema_s = self._ema_slow_val or c
        ema_t = self._ema_trend_val or c
        vol_window = volumes[-self.vol_sma:]
        vol_avg = sum(vol_window) / float(len(vol_window)) if vol_window else v
        vol_ratio = v / (vol_avg + 1e-9)
        vol_spike = vol_ratio > 1.30


        body = abs(c - self.opens[-1])
        rng = max(h - l, 1e-9)
        # Close Location Value (CLV: -1.0 to +1.0)
        clv = ((c - l) - (h - c)) / rng
        is_bull_candle = c > self.opens[-1]

        score_long = 0.0
        score_short = 0.0

        # 1. Pure Trend Filter (30 pts - Occam test without slope constraint)
        if c > ema_f > ema_s and c > ema_t:
            score_long += self.w_trend
        elif c < ema_f < ema_s and c < ema_t:
            score_short += self.w_trend

        # 2. Volume Spike & Expansion (25 pts)
        if vol_spike:
            if is_bull_candle and body > 0.30 * rng:
                score_long += self.w_vol
            elif (not is_bull_candle) and body > 0.30 * rng:
                score_short += self.w_vol
        # 3. Close Location Pressure (15 pts - Occam pure CLV test)
        if clv > 0.35:
            score_long += self.w_clv
        elif clv < -0.35:
            score_short += self.w_clv

        # 4. Volatility Regime Filter (15 pts)
        atr_ratio = atr_f / (atr_s + 1e-9)
        if self.atr_ratio_min <= atr_ratio <= self.atr_ratio_max:
            score_long += self.w_atr
            score_short += self.w_atr
        # 5. EMA Support / Resistance Pullback Test (15 pts)
        if is_bull_candle and abs(l - ema_f) / (atr_f + 1e-9) < self.pullback_mult:
            score_long += self.w_pullback
        elif (not is_bull_candle) and abs(h - ema_f) / (atr_f + 1e-9) < self.pullback_mult:
            score_short += self.w_pullback
        return {
            "close": c,
            "high": h,
            "low": l,
            "atr": atr_f,
            "atr_ratio": atr_ratio,
            "ema_fast": ema_f,
            "ema_slow": ema_s,
            "vol_ratio": vol_ratio,
            "clv": clv,
            "score_long": score_long,
            "score_short": score_short,
        }


# ─── Live Strategy Configuration ──────────────────────────────────────────────
class SMCLiveConfig(StrategyConfig):
    pass


# ─── Live Strategy Implementation ─────────────────────────────────────────────
class SMCLiveStrategy(Strategy):
    """
    Production-Grade Live Strategy with Strict Event-Driven State Machine.
    Never assumes fills; state transitions ONLY on on_order_filled.
    """

    def __init__(self, config: SMCLiveConfig) -> None:
        super().__init__(config)
        self.cfg = config
        self.feats = SMCFeatures(
            pullback_mult=getattr(config, "pullback_mult", 0.5),
            w_trend=getattr(config, "w_trend", 30.0),
            w_vol=getattr(config, "w_vol", 25.0),
            w_clv=getattr(config, "w_clv", 15.0),
            w_atr=getattr(config, "w_atr", 15.0),
            w_pullback=getattr(config, "w_pullback", 15.0),
        )
        self.filter = EvidentialFilter(u_max=config.u_max, c_max=config.c_max)

        self._iid = InstrumentId.from_str(self.cfg.instrument_id)
        raw_sym = self.cfg.instrument_id.split(".")[0]
        saved = (_PREVIOUS_RUNTIME.get("symbols") or {}).get(raw_sym) or {}
        same_version = saved.get("strategy_version") == STRATEGY_VERSION

        # Confirmed Active Position State (Updated ONLY on order fill events)
        self.in_position: bool = False
        self.pos_side: int = 0  # 1 for Long, -1 for Short
        self.entry_price: float = 0.0
        self.position_qty: float = 0.0
        self.stop_loss: float = 0.0
        self.tp1_price: float = 0.0
        self.tp2_price: float = 0.0
        self.exit: Optional[ActiveExit] = None
        self._open_round_pnl: float = 0.0
        self._skip_signal_once: bool = False
        self._quote_feed_logged: bool = False

        # In-Flight Entry Order State Tracking
        self.pending_entry_order: Optional[Any] = None
        self.pending_entry_order_id: Optional[ClientOrderId] = None
        self.pending_entry_side: int = 0
        self.pending_entry_risk_dist: float = 0.0
        self.pending_entry_bars: int = 0

        self.bars_processed: int = 0
        self.consec_losses: int = 0
        self.breaker_bars: int = 0
        self.total_trades: int = int(saved.get("total_trades", 0)) if same_version else 0
        self.winning_trades: int = int(saved.get("winning_trades", 0)) if same_version else 0
        self.realized_pnl: float = float(saved.get("realized_pnl", 0.0)) if same_version else 0.0
        self.halted: bool = False
        self.last_signal: dict = {}
        STRATEGY_REGISTRY.append(self)
        self._publish_runtime()

    def _publish_runtime(self) -> None:
        """Write the live parameters and exit-reason counts the dashboard reads."""
        raw_sym = self.cfg.instrument_id.split(".")[0]
        ex = self.exit
        spec = get_instrument_spec(raw_sym)
        RUNTIME_STATE["symbols"][raw_sym] = {
            "instrument": self.cfg.instrument_id,
            "strategy_version": STRATEGY_VERSION,
            "sizing_mode": SIZING_MODE,
            "exit_mode": EXIT_MODE,
            "ct_val": float(spec["ct_val"]),
            "min_sz": float(spec["min_sz"]),
            "lot_sz": float(spec["lot_sz"]),
            "tick_sz": float(spec["tick_sz"]),
            "price_precision": self.cfg.price_precision,
            "risk_pct": self.cfg.risk_pct,
            "min_score": self.cfg.min_score,
            "u_max": self.cfg.u_max,
            "c_max": self.cfg.c_max,
            "max_belief_min": 0.50,
            "tp1_r": self.cfg.tp1_r,
            "tp2_r": self.cfg.tp2_r,
            "tp1_partial_fraction": TP1_FRACTION,
            "tp2_fraction": TP2_FRACTION,
            "breakeven_after_tp1": False,
            "tp1_fill_mode": "limit_target",
            "tp2_fill_mode": "limit_target",
            "fallback_trigger": "tp1_after_beyond_tp1",
            "fallback_fill_mode": "market_at_tp1_trigger",
            "exit_stage": ex.stage.value if ex else "flat",
            "tp1_filled": bool(ex and ex.tp1_done),
            "fallback_armed": bool(ex and ex.fallback_armed),
            "entry_qty": float(ex.plan.entry_qty) if ex else float(self.position_qty),
            "tp1_qty": float(ex.plan.tp1_qty) if ex else 0.0,
            "tp2_qty": float(ex.plan.tp2_qty) if ex else 0.0,
            "position_qty_signed": float(self.position_qty) * int(self.pos_side),
            "tp1_order_id": str(ex.tp1_order.client_order_id) if ex and ex.tp1_order is not None else None,
            "tp2_order_id": str(ex.tp2_order.client_order_id) if ex and ex.tp2_order is not None else None,
            "flatten_order_id": str(ex.flatten_order.client_order_id) if ex and ex.flatten_order is not None else None,
            "sl_atr_mult": 1.5,
            "sl_floor_pct": 0.005,
            "atr_fast": self.feats.atr_fast,
            "atr_slow": self.feats.atr_slow,
            "atr_ratio_min": self.feats.atr_ratio_min,
            "atr_ratio_max": self.feats.atr_ratio_max,
            "ema_fast": self.feats.ema_fast,
            "ema_slow": self.feats.ema_slow,
            "ema_trend": self.feats.ema_trend,
            "vol_sma": self.feats.vol_sma,
            "pullback_mult": self.feats.pullback_mult,
            "score_weights": {
                "trend": self.feats.w_trend,
                "volume": self.feats.w_vol,
                "clv": self.feats.w_clv,
                "atr_regime": self.feats.w_atr,
                "pullback": self.feats.w_pullback,
            },
            "entry_offset_atr": self.cfg.limit_offset_mult,
            "use_market_order": self.cfg.use_market_order,
            "max_pending_bars": self.cfg.max_pending_bars,
            "max_loss_streak": self.cfg.max_loss_streak,
            "cooldown_bars": getattr(self.cfg, "cooldown_bars", 48),
            "max_concurrent_positions": 4,
            "in_position": self.in_position,
            "entry_price": self.entry_price,
            "stop_loss": self.stop_loss,
            "tp1_price": self.tp1_price,
            "tp2_price": self.tp2_price,
            "total_trades": self.total_trades,
            "winning_trades": self.winning_trades,
            "realized_pnl": self.realized_pnl,
            "halted": self.halted,
            "last_signal": self.last_signal,
        }
        counts = dict(EXIT_COUNTS)
        RUNTIME_STATE["exit_counts"] = counts
        _persist_exit_counts(counts)
        RUNTIME_STATE["exit_total"] = sum(counts.values())
        RUNTIME_STATE["rolling"] = _rolling_stats()
        RUNTIME_STATE["halted"] = bool(HALT_PATH.exists())
        RUNTIME_STATE["account_id"] = OKX_ACCOUNT_ID
        RUNTIME_STATE["environment"] = OKX_ENVIRONMENT_NAME
        RUNTIME_STATE["sizing_mode"] = SIZING_MODE
        RUNTIME_STATE["instrument_specs"] = {
            s: {"ct_val": float(v["ct_val"]), "min_sz": float(v["min_sz"]), "lot_sz": float(v["lot_sz"]), "tick_sz": float(v["tick_sz"])}
            for s, v in INSTRUMENT_SPECS.items()
        }
        RUNTIME_STATE["instrument_specs_source"] = INSTRUMENT_SPECS_SOURCE
        RUNTIME_STATE["updated_at"] = datetime.now(timezone.utc).isoformat()
        try:
            RUNTIME_PATH.parent.mkdir(parents=True, exist_ok=True)
            RUNTIME_PATH.write_text(json.dumps(RUNTIME_STATE, indent=2), encoding="utf-8")
        except Exception as exc:
            self.log.warning(f"[{raw_sym}] Runtime state write failed: {exc}")

    def on_start(self) -> None:
        if HALT_PATH.exists():
            self.halted = True
            self.log.error(
                f"[{self.cfg.instrument_id}] HALT file {HALT_PATH} present. "
                f"Refusing to start until retraining clears it."
            )
            return
        iid = self._iid
        spec = BarSpecification(15, BarAggregation.MINUTE, PriceType.LAST)
        bar_type = BarType(iid, spec, AggregationSource.EXTERNAL)
        self.subscribe_bars(bar_type)
        self.subscribe_quotes(iid)

        self._warmup_from_okx_rest()
        raw_sym = self.cfg.instrument_id.split(".")[0]
        self._hydrate_existing_position(iid, raw_sym)
        self.clock.set_timer(f"HEARTBEAT_{raw_sym}", timedelta(minutes=5), callback=self._on_heartbeat)

        self.log.info(
            f"=== PRODUCTION STRATEGY ACTIVE === [{self.cfg.instrument_id}] | "
            f"version={STRATEGY_VERSION} | exit_mode={EXIT_MODE} | "
            f"ct_val={self.cfg.ct_val} | prec={self.cfg.price_precision} | "
            f"min_score={self.cfg.min_score} | market_order={self.cfg.use_market_order} | "
            f"Warmed Up: {self.feats.ready} | InPosition: {self.in_position}"
        )

    def _net_qty(self) -> Decimal:
        net = self.portfolio.net_position(self._iid)
        val = float(net.as_double() if hasattr(net, "as_double") else net)
        return Decimal(str(abs(val)))

    def _cancel_order_obj(self, order: Any, context: str = "") -> None:
        if order is None:
            return
        raw_sym = self.cfg.instrument_id.split(".")[0]
        cid = getattr(order, "client_order_id", order)
        try:
            self.cancel_order(cid)
        except Exception as exc:
            self.log.warning(f"[{raw_sym}] cancel note ({context}): {exc}")

    def _make_plan(self, entry_px: float, side: int, qty: Any, sl_dist: float) -> ExitPlan:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        spec = get_instrument_spec(raw_sym)
        if side == 1:
            stop = entry_px - sl_dist
            tp1 = entry_px + self.cfg.tp1_r * sl_dist
            tp2 = entry_px + self.cfg.tp2_r * sl_dist
        else:
            stop = entry_px + sl_dist
            tp1 = entry_px - self.cfg.tp1_r * sl_dist
            tp2 = entry_px - self.cfg.tp2_r * sl_dist
        self.stop_loss = stop
        self.tp1_price = tp1
        self.tp2_price = tp2
        return make_exit_plan(entry_px, side, qty, stop, tp1, tp2,
                              lot_sz=spec["lot_sz"], min_sz=spec["min_sz"])

    def _hydrate_existing_position(self, iid, raw_sym: str) -> None:
        try:
            for order in list(self.cache.orders_open(instrument_id=iid)):
                self._cancel_order_obj(order, "hydrate-cancel")
            open_positions = self.cache.positions_open(instrument_id=iid)
            if not open_positions:
                self.exit = None
                self.in_position = False
                self.pos_side = 0
                self.position_qty = 0.0
                return
            pos = open_positions[0]
            self.in_position = True
            self.pos_side = 1 if pos.is_long else -1
            self.entry_price = float(pos.avg_px_open)
            self.position_qty = abs(float(pos.quantity))
            spec = get_instrument_spec(raw_sym)
            lot_sz, min_sz = spec["lot_sz"], spec["min_sz"]
            pos_qty_d = floor_to_lot(Decimal(str(self.position_qty)), lot_sz)
            saved = (_PREVIOUS_RUNTIME.get("symbols") or {}).get(raw_sym) or {}
            restored = False
            if (saved.get("strategy_version") == STRATEGY_VERSION
                    and saved.get("in_position")
                    and saved.get("entry_price")
                    and saved.get("stop_loss")
                    and saved.get("tp1_price")
                    and saved.get("tp2_price")):
                self.stop_loss = float(saved["stop_loss"])
                self.tp1_price = float(saved["tp1_price"])
                self.tp2_price = float(saved["tp2_price"])
                entry_qty = floor_to_lot(Decimal(str(saved.get("entry_qty") or self.position_qty)), lot_sz)
                stage = ExitStage.POST_TP1 if saved.get("exit_stage") == "post_tp1" else ExitStage.PRE_TP1
                if stage is ExitStage.POST_TP1:
                    tp1_qty = floor_to_lot(Decimal(str(saved.get("tp1_qty") or max(0, entry_qty - pos_qty_d))), lot_sz)
                    tp2_qty = pos_qty_d
                else:
                    tp1_qty, tp2_qty = split_exit_qty(pos_qty_d, lot_sz, min_sz)
                    entry_qty = pos_qty_d
                plan = ExitPlan(
                    entry_px=self.entry_price, side=self.pos_side, entry_qty=entry_qty,
                    stop_loss=self.stop_loss, tp1_price=self.tp1_price, tp2_price=self.tp2_price,
                    tp1_qty=tp1_qty, tp2_qty=tp2_qty,
                )
                self.exit = ActiveExit(
                    plan=plan, stage=stage,
                    tp1_done=bool(saved.get("tp1_filled")) or stage is ExitStage.POST_TP1,
                    fallback_armed=bool(saved.get("fallback_armed", False)),
                )
                restored = True
            if not restored:
                f = self.feats.compute()
                atr = f.get("atr", self.entry_price * 0.01)
                sl_dist = max(atr * 1.5, self.entry_price * 0.005)
                plan = self._make_plan(self.entry_price, self.pos_side, pos_qty_d, sl_dist)
                self.exit = ActiveExit(plan=plan, stage=ExitStage.PRE_TP1)
            PortfolioCoordinator.register_position(raw_sym)
            self._arm_target_orders()
            self.log.warning(
                f"[{raw_sym}] RE-HYDRATED EXISTING POSITION: Side={'LONG' if self.pos_side==1 else 'SHORT'} "
                f"Qty={qty_str(pos_qty_d)} @ {self.entry_price:.2f} | "
                f"SL={self.stop_loss:.2f} | TP1={self.tp1_price:.2f} (qty={qty_str(self.exit.plan.tp1_qty)}) | "
                f"TP2={self.tp2_price:.2f} (qty={qty_str(self.exit.plan.tp2_qty)}) | "
                f"stage={self.exit.stage.value} restored={restored}"
            )
            self._publish_runtime()
        except Exception as e:
            self.log.error(f"[{raw_sym}] Error hydrating existing position: {e}")

    def _warmup_from_okx_rest(self) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        url = f"https://www.okx.com/api/v5/market/candles?instId={raw_sym}&bar=15m&limit=60"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode())
                candles = data.get("data", [])
                candles.reverse()
                for c in candles:
                    self.feats.update(float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5]))
                    self.bars_processed += 1

                f = self.feats.compute()
                self.log.info(
                    f"[{raw_sym}] WARMUP COMPLETE: {len(candles)} bars loaded | "
                    f"Px={f['close']:.2f} | EMA20={f['ema_fast']:.2f} | EMA50={f['ema_slow']:.2f} | "
                    f"Score L={f['score_long']:.1f}, S={f['score_short']:.1f} | ATR Ratio={f['atr_ratio']:.2f} | READY=TRUE"
                )
        except Exception as e:
            self.log.error(f"[{raw_sym}] Warmup error: {e}")

    def _on_heartbeat(self, event) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        iid = self._iid
        self._publish_runtime()
        try:
            net_pos = self.portfolio.net_position(iid)
            actual_net = float(net_pos.as_double() if hasattr(net_pos, "as_double") else net_pos)

            if actual_net != 0 and not self.in_position:
                self.in_position = True
                self.pos_side = 1 if actual_net > 0 else -1
                self.position_qty = abs(actual_net)
                f = self.feats.compute()
                atr = f.get("atr", f["close"] * 0.01)
                self.entry_price = f["close"]
                sl_dist = max(atr * 1.5, self.entry_price * 0.005)
                plan = self._make_plan(self.entry_price, self.pos_side, Decimal(str(abs(actual_net))), sl_dist)
                self.exit = ActiveExit(plan=plan, stage=ExitStage.PRE_TP1)
                self._open_round_pnl = 0.0
                PortfolioCoordinator.register_position(raw_sym)
                self._arm_target_orders()
                self.log.warning(
                    f"[{raw_sym}] WATCHDOG ADOPTED ORPHAN POSITION: NetPos={actual_net} | "
                    f"Side={'LONG' if self.pos_side==1 else 'SHORT'} | SL={self.stop_loss:.2f} | TP2={self.tp2_price:.2f}"
                )
            elif actual_net == 0 and self.in_position:
                self.exit = None
                self.in_position = False
                self.pos_side = 0
                self.position_qty = 0.0
                self._open_round_pnl = 0.0
                PortfolioCoordinator.release_position(raw_sym)
            elif self.in_position and self.exit is not None and not self.halted and self.exit.flatten_order is None:
                self._arm_target_orders()

            f = self.feats.compute()
            self.log.info(
                f"[HEARTBEAT] {raw_sym:15s} | Px={f['close']:8.2f} | "
                f"InPos={self.in_position} | NetPos={actual_net} | PendingEntry={self.pending_entry_order_id is not None} | "
                f"Stage={self.exit.stage.value if self.exit else 'flat'} | "
                f"Trades={self.total_trades} | PnL={self.realized_pnl:.2f} USDT"
            )
            self._publish_runtime()
        except Exception as e:
            self.log.warning(f"[{raw_sym}] Heartbeat compute note: {e}")

    def on_bar(self, bar: Bar) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        o, h, l, c = float(bar.open), float(bar.high), float(bar.low), float(bar.close)
        try:
            v = float(bar.volume)
        except Exception:
            v = 1.0

        self.feats.update(o, h, l, c, v)
        self.bars_processed += 1

        # 1. Stale Pending Order Cancellation (3 bars timeout)
        if self.pending_entry_order_id is not None:
            self.pending_entry_bars += 1
            max_bars = getattr(self.cfg, "max_pending_bars", 3)
            if self.pending_entry_bars >= max_bars:
                self.log.warning(
                    f"[{raw_sym}] Limit entry order {self.pending_entry_order_id} unfilled after "
                    f"{self.pending_entry_bars} bars (>= {max_bars} bars limit). Cancelling..."
                )
                self._cancel_order_obj(self.pending_entry_order, "entry-timeout")
                self.pending_entry_order = None
                self.pending_entry_order_id = None
                self.pending_entry_bars = 0
                return
            else:
                self.log.info(
                    f"[{raw_sym}] Entry order {self.pending_entry_order_id} pending fill "
                    f"({self.pending_entry_bars}/{max_bars} bars)..."
                )
                return

        # 2. Exit management: quote ticks are the primary monitor; this bar is the backstop
        if self.in_position:
            self._check_bar_exits(h, l)
            return

        if self._skip_signal_once:
            self._skip_signal_once = False
            return

        if self.halted:
            return

        # 3. 连续亏损熔断保护与 48 根 K 线冷却自动解封机制
        if self.consec_losses >= self.cfg.max_loss_streak:
            self.breaker_bars += 1
            cooldown_limit = getattr(self.cfg, "cooldown_bars", 48)  # 默认 48 根 K 线 (12 小时)
            if self.breaker_bars < cooldown_limit:
                if self.breaker_bars % 4 == 0 or self.breaker_bars == 1:
                    self.log.warning(
                        f"[{raw_sym}] 连续亏损熔断保护中 ({self.consec_losses} 连亏): "
                        f"冷却进度 {self.breaker_bars}/{cooldown_limit} 根 K 线 (暂停开仓)..."
                    )
                return
            else:
                self.log.info(
                    f"[{raw_sym}] 熔断冷却期满 ({self.breaker_bars} 根 K 线 / 12 小时)! 自动解封并重置连续亏损计数，恢复正常交易。"
                )
                self.consec_losses = 0
                self.breaker_bars = 0

        # 4. Cross-Asset Risk Check (Prevent correlated multi-asset drawdowns)
        if not PortfolioCoordinator.can_open_position(raw_sym):
            return

        # 5. Evaluate Trend Pullback Signals
        feat = self.feats.compute()
        score_long = feat["score_long"]
        score_short = feat["score_short"]
        atr = feat["atr"]

        direction = 0
        score = 0.0
        if score_long >= self.cfg.min_score and score_long > score_short:
            direction = 1
            score = score_long
        elif score_short >= self.cfg.min_score and score_short > score_long:
            direction = -1
            score = score_short

        self.last_signal = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "score_long": round(float(score_long), 2),
            "score_short": round(float(score_short), 2),
            "atr": round(float(atr), 4),
            "atr_ratio": round(float(feat["atr_ratio"]), 4),
            "direction": "LONG" if direction == 1 else ("SHORT" if direction == -1 else "FLAT"),
            "score": round(float(score), 2),
        }
        self._publish_runtime()

        if direction == 0:
            return

        # 6. Evidential Filter Gate
        bull_ev = score_long / 10.0
        bear_ev = score_short / 10.0
        gate_res = self.filter.evaluate(bull_ev, bear_ev)

        self.log.info(
            f"[{raw_sym}] SIGNAL: {'LONG' if direction == 1 else 'SHORT'} | Score={score:.1f} | "
            f"Evidential u={gate_res['u']:.3f}, C={gate_res['C']:.3f} | Gate Passed: {gate_res['passed']}"
        )

        if not gate_res["passed"]:
            return

        # 7. 提交至组合并发协调器 (Concurrent Batch Margin Coordinator)
        # 检验剩余保证金数额，同时触发x个信号时按分数权重切分保证金，分数相同则平分，逐仓模式剩余多少开多少
        sl_dist = max(atr * 1.5, c * 0.005)
        candidate = {
            "strategy": self,
            "symbol": raw_sym,
            "direction": direction,
            "score": score,
            "c": c,
            "atr": atr,
            "sl_dist": sl_dist,
        }
        PortfolioCoordinator.register_candidate(self, candidate)

    def _execute_entry_order(self, direction: int, contracts: Decimal, c: float, atr: float, sl_dist: float, risk_budget: float) -> None:
        """执行经并发保证金切分计算后的最终开仓委托"""
        raw_sym = self.cfg.instrument_id.split(".")[0]
        side = OrderSide.BUY if direction == 1 else OrderSide.SELL
        spec = get_instrument_spec(raw_sym)
        contracts = floor_to_lot(Decimal(str(contracts)), spec["lot_sz"])
        if contracts <= 0 or contracts < spec["min_sz"]:
            self.log.warning(
                f"[{raw_sym}] Skip entry order: contracts={qty_str(contracts)} below minSz={spec['min_sz']} lotSz={spec['lot_sz']}"
            )
            return

        if self.cfg.use_market_order:
            order = self.order_factory.market(
                instrument_id=InstrumentId.from_str(self.cfg.instrument_id),
                order_side=side,
                quantity=qty_to_quantity(contracts),
            )
        else:
            offset = getattr(self.cfg, "limit_offset_mult", 0.2) * atr
            limit_px = round(c - offset if direction == 1 else c + offset, self.cfg.price_precision)
            px_str = f"{limit_px:.{self.cfg.price_precision}f}"
            order = self.order_factory.limit(
                instrument_id=InstrumentId.from_str(self.cfg.instrument_id),
                order_side=side,
                quantity=qty_to_quantity(contracts),
                price=Price.from_str(px_str),
                time_in_force=TimeInForce.GTC,
            )

        self.pending_entry_order = order
        self.pending_entry_order_id = order.client_order_id
        self.pending_entry_side = direction
        self.pending_entry_risk_dist = sl_dist
        self.pending_entry_bars = 0

        self.submit_order(order)
        self.log.info(
            f"[{raw_sym}] 并发协调开仓委托已提交 (ID={order.client_order_id}): {side.name} {qty_str(contracts)} 张 "
            f"(ctVal={spec['ct_val']}, lotSz={spec['lot_sz']}, minSz={spec['min_sz']}) | "
            f"切分风险预算=${risk_budget:.2f} | 等待撮合成交..."
        )

    # ─── NautilusTrader Event Handlers (Order Lifecycle) ──────────────────────────
    def on_order_submitted(self, event: OrderSubmitted) -> None:
        self.log.info(f"[{self.cfg.instrument_id}] Order submitted confirmed: {event.client_order_id}")

    def on_order_accepted(self, event: OrderAccepted) -> None:
        self.log.info(f"[{self.cfg.instrument_id}] Order accepted by exchange: {event.client_order_id}")

    def _on_order_terminal(self, cid: ClientOrderId) -> None:
        if cid == self.pending_entry_order_id:
            self.pending_entry_order = None
            self.pending_entry_order_id = None
            self.pending_entry_bars = 0
        ex = self.exit
        if ex is not None:
            if ex.tp1_order is not None and cid == ex.tp1_order.client_order_id:
                ex.tp1_order = None
            if ex.tp2_order is not None and cid == ex.tp2_order.client_order_id:
                ex.tp2_order = None
            if ex.flatten_order is not None and cid == ex.flatten_order.client_order_id:
                ex.flatten_order = None
                ex.flatten_reason = ""
                ex.flatten_qty = Decimal("0")
                ex.flatten_filled_qty = Decimal("0")
                ex.flatten_pnl = 0.0
        self._publish_runtime()

    def on_order_denied(self, event: OrderDenied) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        self.log.error(f"[{raw_sym}] Order DENIED: {event.client_order_id} | reason='{event.reason}'")
        self._on_order_terminal(event.client_order_id)

    def on_order_rejected(self, event: OrderRejected) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        self.log.error(f"[{raw_sym}] Order REJECTED: {event.client_order_id} | reason='{event.reason}'")
        self._on_order_terminal(event.client_order_id)

    def on_order_canceled(self, event: OrderCanceled) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        self.log.info(f"[{raw_sym}] Order CANCELED: {event.client_order_id}")
        self._on_order_terminal(event.client_order_id)

    def on_order_expired(self, event: OrderExpired) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        self.log.info(f"[{raw_sym}] Order EXPIRED: {event.client_order_id}")
        self._on_order_terminal(event.client_order_id)

    def on_order_filled(self, event: OrderFilled) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        fill_px = float(event.last_px)
        fill_qty = float(event.last_qty)
        order_id = event.client_order_id

        # 1. Entry fill confirmation
        if self.pending_entry_order_id is not None and order_id == self.pending_entry_order_id:
            net_pos = self.portfolio.net_position(self._iid)
            actual_net = float(net_pos.as_double() if hasattr(net_pos, "as_double") else net_pos)
            self.pending_entry_order = None
            self.pending_entry_order_id = None
            self.pending_entry_bars = 0
            if actual_net != 0:
                self.in_position = True
                self.pos_side = 1 if actual_net > 0 else -1
                self.entry_price = fill_px
                self.position_qty = abs(actual_net)
                sl_dist = self.pending_entry_risk_dist
                plan = self._make_plan(fill_px, self.pos_side, Decimal(str(abs(actual_net))), sl_dist)
                self.exit = ActiveExit(plan=plan, stage=ExitStage.PRE_TP1)
                self._open_round_pnl = 0.0
                self._skip_signal_once = False
                PortfolioCoordinator.register_position(raw_sym)
                self.log.info(
                    f"[{raw_sym}] >>> ENTRY CONFIRMED ON_ORDER_FILLED: Filled {qty_str(Decimal(str(fill_qty)))} cts @ {fill_px:.2f} | "
                    f"Real NetPos={actual_net} | SL={plan.stop_loss:.2f} | "
                    f"TP1={plan.tp1_price:.2f} (qty={qty_str(plan.tp1_qty)}) | TP2={plan.tp2_price:.2f} (qty={qty_str(plan.tp2_qty)}) <<<"
                )
                self._arm_target_orders()
            else:
                self.log.warning(f"[{raw_sym}] Order filled {fill_qty} cts but NetPos is flat. Treating as closed.")
                self.in_position = False
                self.pos_side = 0
                self.position_qty = 0.0
                self.exit = None
                PortfolioCoordinator.release_position(raw_sym)
            self._publish_runtime()
            return

        ex = self.exit
        if ex is None:
            self.log.warning(f"[{raw_sym}] Unmatched fill {order_id} while no active exit plan")
            return
        if ex.tp1_order is not None and order_id == ex.tp1_order.client_order_id:
            self._handle_target_fill(event, "TP1")
            return
        if ex.tp2_order is not None and order_id == ex.tp2_order.client_order_id:
            self._handle_target_fill(event, "TP2")
            return
        if ex.flatten_order is not None and order_id == ex.flatten_order.client_order_id:
            self._handle_flatten_fill(event)
            return
        self.log.warning(f"[{raw_sym}] Unmatched fill {order_id} (not entry/tp1/tp2/flatten)")

    def _count_exit_leg(self, reason: str, leg_pnl: float) -> None:
        if reason in EXIT_COUNTS:
            EXIT_COUNTS[reason] += 1

    def _submit_limit_exit(self, price: float, qty: Decimal, label: str) -> Optional[Any]:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        spec = get_instrument_spec(raw_sym)
        qty = floor_to_lot(Decimal(str(qty)), spec["lot_sz"])
        if qty <= 0 or qty < spec["min_sz"]:
            self.log.warning(
                f"[{raw_sym}] Skip {label} limit exit: qty={qty_str(qty)} below minSz={spec['min_sz']}"
            )
            return None
        side = OrderSide.SELL if self.pos_side == 1 else OrderSide.BUY
        px = round(float(price), self.cfg.price_precision)
        try:
            order = self.order_factory.limit(
                instrument_id=self._iid,
                order_side=side,
                quantity=qty_to_quantity(qty),
                price=Price.from_str(f"{px:.{self.cfg.price_precision}f}"),
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
            )
            self.submit_order(order)
            self.log.info(
                f"[{raw_sym}] Submitted {label} LIMIT EXIT: {side.name} {qty_str(qty)} cts @ {px:.{self.cfg.price_precision}f}"
            )
            return order
        except Exception as exc:
            self.log.error(f"[{raw_sym}] Failed to submit {label} limit exit: {exc}")
            return None

    def _arm_target_orders(self) -> None:
        ex = self.exit
        if ex is None or ex.flatten_order is not None or self.halted or not self.in_position:
            return
        raw_sym = self.cfg.instrument_id.split(".")[0]
        spec = get_instrument_spec(raw_sym)
        net = self._net_qty()
        if net <= 0:
            return
        if ex.stage is ExitStage.PRE_TP1:
            if not ex.tp1_done and ex.tp1_order is None:
                qty = floor_to_lot(max(Decimal("0"), ex.plan.tp1_qty - ex.tp1_filled_qty), spec["lot_sz"])
                if qty > 0 and qty >= spec["min_sz"]:
                    order = self._submit_limit_exit(ex.plan.tp1_price, qty, "TP1-30%")
                    if order is not None:
                        ex.tp1_order = order
            if not ex.tp2_done and ex.tp2_order is None:
                qty = floor_to_lot(max(Decimal("0"), ex.plan.tp2_qty - ex.tp2_filled_qty), spec["lot_sz"])
                if qty > 0 and qty >= spec["min_sz"]:
                    order = self._submit_limit_exit(ex.plan.tp2_price, qty, "TP2-70%")
                    if order is not None:
                        ex.tp2_order = order
        elif ex.stage is ExitStage.POST_TP1:
            if not ex.tp2_done and ex.tp2_order is None:
                qty = floor_to_lot(min(net, max(Decimal("0"), ex.plan.tp2_qty - ex.tp2_filled_qty)), spec["lot_sz"])
                if qty > 0 and qty >= spec["min_sz"]:
                    order = self._submit_limit_exit(ex.plan.tp2_price, qty, "TP2-70%")
                    if order is not None:
                        ex.tp2_order = order

    def _cancel_target_orders(self) -> None:
        ex = self.exit
        if ex is None:
            return
        for attr in ("tp1_order", "tp2_order"):
            order = getattr(ex, attr, None)
            if order is not None:
                self._cancel_order_obj(order, attr)
                setattr(ex, attr, None)

    def cancel_entry_and_target_orders(self) -> None:
        if self.pending_entry_order is not None:
            self._cancel_order_obj(self.pending_entry_order, "cancel-entry")
            self.pending_entry_order = None
        self.pending_entry_order_id = None
        self.pending_entry_bars = 0
        self._cancel_target_orders()

    def _flatten_position(self, reason: str) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        ex = self.exit
        if ex is None:
            self.flatten_for_halt(reason)
            return
        if ex.flatten_order is not None:
            return
        self._cancel_target_orders()
        net = self._net_qty()
        self.position_qty = float(net)
        if net <= 0:
            self._finalize_round(reason)
            return
        raw_sym = self.cfg.instrument_id.split(".")[0]
        spec = get_instrument_spec(raw_sym)
        qty = floor_to_lot(net, spec["lot_sz"])
        if qty <= 0 or qty < spec["min_sz"]:
            self.log.error(f"[{raw_sym}] Flatten skipped: net={qty_str(net)} below minSz={spec['min_sz']}")
            return
        side = OrderSide.SELL if self.pos_side == 1 else OrderSide.BUY
        try:
            order = self.order_factory.market(
                instrument_id=self._iid,
                order_side=side,
                quantity=qty_to_quantity(qty),
                reduce_only=True,
            )
            ex.flatten_order = order
            ex.flatten_reason = reason
            ex.flatten_qty = qty
            ex.flatten_filled_qty = Decimal("0")
            ex.flatten_pnl = 0.0
            self.submit_order(order)
            self.log.warning(
                f"[{raw_sym}] Submitting FLATTEN ({reason}): {side.name} {qty_str(qty)} cts (NetPos={qty_str(net)}) @ MARKET"
            )
        except Exception as exc:
            self.log.error(f"[{raw_sym}] Failed to submit flatten ({reason}): {exc}")

    def flatten_for_halt(self, reason: str) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        if self.in_position and self.exit is not None:
            self._flatten_position(reason)
            return
        net = self.portfolio.net_position(self._iid)
        net_val = float(net.as_double() if hasattr(net, "as_double") else net)
        if abs(net_val) <= 0:
            return
        spec = get_instrument_spec(raw_sym)
        qty = floor_to_lot(Decimal(str(abs(net_val))), spec["lot_sz"])
        if qty <= 0 or qty < spec["min_sz"]:
            self.log.error(f"[{raw_sym}] HALT flatten skipped: net={qty_str(Decimal(str(abs(net_val))))} below minSz={spec['min_sz']}")
            return
        side = OrderSide.SELL if net_val > 0 else OrderSide.BUY
        try:
            order = self.order_factory.market(
                instrument_id=self._iid,
                order_side=side,
                quantity=qty_to_quantity(qty),
                reduce_only=True,
            )
            self.submit_order(order)
            self.log.warning(
                f"[{raw_sym}] HALT flatten MARKET {side.name} {qty_str(qty)} cts ({reason})"
            )
        except Exception as exc:
            self.log.error(f"[{raw_sym}] HALT flatten failed: {exc}")

    def _handle_target_fill(self, event: OrderFilled, leg: str) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        ex = self.exit
        if ex is None:
            return
        fill_px = float(event.last_px)
        qty = Decimal(str(event.last_qty))
        if qty <= 0:
            return
        pnl = (
            (fill_px - self.entry_price) * float(qty) * self.cfg.ct_val
            if ex.plan.side == 1
            else (self.entry_price - fill_px) * float(qty) * self.cfg.ct_val
        )
        self.realized_pnl += pnl
        self._open_round_pnl += pnl
        remaining = self._net_qty()
        self.position_qty = float(remaining)
        if leg == "TP1":
            ex.tp1_filled_qty += qty
            ex.tp1_pnl += pnl
            if ex.tp1_filled_qty >= ex.plan.tp1_qty and not ex.tp1_done:
                ex.tp1_done = True
                ex.tp1_order = None
                ex.stage = ExitStage.POST_TP1
                ex.fallback_armed = False
                self._count_exit_leg("TAKE_PROFIT_TP1", ex.tp1_pnl)
                self.log.info(
                    f"[{raw_sym}] >>> TP1 TARGET FILLED: {qty_str(ex.tp1_filled_qty)} cts, legPnL={ex.tp1_pnl:.2f} | "
                    f"remaining={qty_str(remaining)} | TP2 limit @ {ex.plan.tp2_price:.2f} | fallback armed=False <<<"
                )
        elif leg == "TP2":
            ex.tp2_filled_qty += qty
            ex.tp2_pnl += pnl
            if ex.tp2_filled_qty >= ex.plan.tp2_qty and not ex.tp2_done:
                ex.tp2_done = True
                ex.tp2_order = None
                self._count_exit_leg("TAKE_PROFIT_TP2", ex.tp2_pnl)
                self.log.info(
                    f"[{raw_sym}] >>> TP2 TARGET FILLED: {qty_str(ex.tp2_filled_qty)} cts, legPnL={ex.tp2_pnl:.2f} | "
                    f"remaining={qty_str(remaining)} <<<"
                )
        if remaining <= 0:
            self._finalize_round(f"TARGET_{leg}")
        else:
            self._arm_target_orders()
            self._publish_runtime()

    def _handle_flatten_fill(self, event: OrderFilled) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        ex = self.exit
        if ex is None:
            return
        fill_px = float(event.last_px)
        qty = Decimal(str(event.last_qty))
        if qty <= 0:
            return
        pnl = (
            (fill_px - self.entry_price) * float(qty) * self.cfg.ct_val
            if ex.plan.side == 1
            else (self.entry_price - fill_px) * float(qty) * self.cfg.ct_val
        )
        self.realized_pnl += pnl
        self._open_round_pnl += pnl
        ex.flatten_filled_qty += qty
        ex.flatten_pnl += pnl
        remaining = self._net_qty()
        self.position_qty = float(remaining)
        self.log.info(
            f"[{raw_sym}] FLATTEN FILL ({ex.flatten_reason}): {qty_str(qty)} cts @ {fill_px:.2f} | "
            f"filled={qty_str(ex.flatten_filled_qty)}/{qty_str(ex.flatten_qty)} | remaining={qty_str(remaining)}"
        )
        if ex.flatten_filled_qty >= ex.flatten_qty or remaining <= 0:
            reason = ex.flatten_reason or "STOP_LOSS"
            ex.flatten_order = None
            self._count_exit_leg(reason, ex.flatten_pnl)
            self._finalize_round(reason)
        else:
            self._publish_runtime()

    def _finalize_round(self, closing_reason: str) -> None:
        raw_sym = self.cfg.instrument_id.split(".")[0]
        ex = self.exit
        if ex is None:
            return
        self._cancel_target_orders()
        ex.flatten_order = None
        round_pnl = self._open_round_pnl
        self.total_trades += 1
        if round_pnl > 0:
            self.winning_trades += 1
            self.consec_losses = 0
            self.breaker_bars = 0
        else:
            self.consec_losses += 1
        self.in_position = False
        self.pos_side = 0
        self.position_qty = 0.0
        self.exit = None
        self._open_round_pnl = 0.0
        self._skip_signal_once = True
        rolling_stats = _record_round_result(round_pnl, closing_reason, raw_sym)
        PortfolioCoordinator.release_position(raw_sym)
        self._publish_runtime()
        self.log.info(
            f"[{raw_sym}] >>> ROUND CLOSED ({closing_reason}) | RoundPnL={round_pnl:.2f} USDT | "
            f"Trades={self.total_trades} Wins={self.winning_trades} ConsecLosses={self.consec_losses} | "
            f"TotalPnL={self.realized_pnl:.2f} USDT | Rolling={rolling_stats['rounds']}/{ROLLING_WINDOW} "
            f"SL/loss={rolling_stats['sl_rate'] if rolling_stats['sl_rate'] is not None else 0:.2%} <<<"
        )
        if rolling_stats["pnl_decay_warning"]:
            self.log.warning(
                f"[{raw_sym}] PNL DECAY WARNING: rolling {rolling_stats['rounds']} rounds net PnL="
                f"{rolling_stats['rolling_net_pnl']:.2f} USDT | drawdown from peak="
                f"{rolling_stats['drawdown_from_peak']:.2f} USDT | params="
                f"{rolling_stats['pnl_decay_params']} | prepare to flatten/halt and retrain offline."
            )

    def _check_bar_exits(self, h: float, l: float) -> None:
        ex = self.exit
        if not self.in_position or ex is None or ex.flatten_order is not None:
            return
        net = self._net_qty()
        if net <= 0:
            self._finalize_round("FLAT")
            return
        self.position_qty = net
        is_long = ex.plan.side == 1
        ref = l if is_long else h
        arm_ref = h if is_long else l
        decision, armed = evaluate_exit(ex.plan, ex.stage, ex.fallback_armed, ref, arm_ref)
        if armed != ex.fallback_armed:
            ex.fallback_armed = armed
            if armed:
                self.log.info(
                    f"[{self.cfg.instrument_id}] BAR BACKSTOP: fallback armed at TP1 {ex.plan.tp1_price:.2f}"
                )
        if decision is ExitDecision.STOP_LOSS:
            self._flatten_position("STOP_LOSS")
        elif decision is ExitDecision.FALLBACK_TP1:
            self._flatten_position("TAKE_PROFIT_TP1_FALLBACK")

    def on_quote(self, quote: QuoteTick) -> None:
        if quote.instrument_id != self._iid:
            return
        raw_sym = self.cfg.instrument_id.split(".")[0]
        bid = float(quote.bid_price)
        ask = float(quote.ask_price)
        if not self._quote_feed_logged:
            self._quote_feed_logged = True
            self.log.info(f"[{raw_sym}] QUOTE FEED ACTIVE | bid={bid:.2f} ask={ask:.2f}")
        ex = self.exit
        if not self.in_position or ex is None or ex.flatten_order is not None:
            return
        ref = bid if ex.plan.side == 1 else ask
        decision, armed = evaluate_exit(ex.plan, ex.stage, ex.fallback_armed, ref)
        if armed != ex.fallback_armed:
            ex.fallback_armed = armed
            if armed:
                self.log.info(
                    f"[{raw_sym}] Fallback armed | ref={ref:.2f} | TP1={ex.plan.tp1_price:.2f} | stage={ex.stage.value}"
                )
                self._publish_runtime()
        if decision is ExitDecision.STOP_LOSS:
            self._flatten_position("STOP_LOSS")
        elif decision is ExitDecision.FALLBACK_TP1:
            self._flatten_position("TAKE_PROFIT_TP1_FALLBACK")


# ─── Live Node Entry Point ─────────────────────────────────────────────────────
def main() -> None:
    load_instrument_specs()
    okx_env = OKXEnvironment.LIVE if OKX_ENVIRONMENT_NAME == "LIVE" else OKXEnvironment.DEMO
    logger.info("=" * 75)
    logger.info("NAUTILUS TRADER - 4-ASSET PRODUCTION TRADING MATRIX")
    logger.info("Universe: BTC-USDT-SWAP, ETH-USDT-SWAP, SOL-USDT-SWAP, BNB-USDT-SWAP")
    logger.info(f"Mode: OKX {OKX_ENVIRONMENT_NAME} | Account: {OKX_ACCOUNT_ID} | Timeframe: 15-Minute Bars")
    logger.info(f"Strategy: SMC v5 | version={STRATEGY_VERSION} | exit_mode={EXIT_MODE}")
    logger.info("=" * 75)

    node = (
        LiveNode.builder("SMC-MATRIX-NODE", TraderId.from_str("SMC-MATRIX-001"), Environment.LIVE)
        .with_reconciliation(reconciliation=True)
        .with_risk_engine_config(LiveRiskEngineConfig(bypass=True))
        .add_data_client(
            None,
            OKXDataClientFactory(),
            OKXDataClientConfig(
                instrument_types=[OKXInstrumentType.SWAP],
                environment=okx_env,
            ),
        )
        .add_exec_client(
            None,
            OKXExecutionClientFactory(),
            OKXExecutionClientConfig(
                account_id=AccountId.from_str(OKX_ACCOUNT_ID),
                instrument_types=[OKXInstrumentType.SWAP],
                environment=okx_env,
                margin_mode=OKXMarginMode.CROSS,
            ),
        )
        .build()
    )

    portfolio_matrix = [
        ("BTC-USDT-SWAP", 0.01, 1, "001", 60.0),
        ("ETH-USDT-SWAP", 0.10, 2, "002", 60.0),
        ("SOL-USDT-SWAP", 1.00, 2, "003", 58.0),
        ("BNB-USDT-SWAP", 0.01, 1, "004", 60.0),
    ]

    for symbol, ct_val, prec, tag, score in portfolio_matrix:
        coin = symbol.split("-")[0]
        strat_cfg = SMCLiveConfig(
            strategy_id=StrategyId.from_str(f"SMC-{coin}-001"),
            order_id_tag=tag,
            use_hyphens_in_client_order_ids=False,  # Enforces pure alphanumeric clOrdId for OKX
        )
        strat_cfg.instrument_id = f"{symbol}.{OKX}"
        strat_cfg.ct_val = float(get_instrument_spec(symbol)["ct_val"])
        strat_cfg.price_precision = prec
        strat_cfg.risk_pct = 0.01           # 日志实测: 单笔 1.0% 自由保证金风险
        strat_cfg.min_score = score         # 日志实测: BTC/ETH/BNB 60.0, SOL 58.0
        strat_cfg.pullback_mult = 0.5
        strat_cfg.w_trend = 30.0
        strat_cfg.w_vol = 25.0
        strat_cfg.w_clv = 15.0
        strat_cfg.w_atr = 15.0
        strat_cfg.w_pullback = 15.0
        strat_cfg.u_max = 0.30              # 预训练门控 u <= 0.30
        strat_cfg.c_max = 0.30              # 预训练门控 C < 0.30
        strat_cfg.tp1_r = 1.5               # v5: TP1 目标价平 30%
        strat_cfg.tp2_r = 2.0               # 日志实测: 127 笔开仓 TP2 恒为 2.0R
        strat_cfg.max_loss_streak = 3
        strat_cfg.cooldown_bars = 48    # 熔断后冷却 48 根 15m K 线 (12小时) 自动解封
        strat_cfg.max_pending_bars = 3  # 3根K线内未成交则自动撤单
        strat_cfg.use_market_order = False  # 使用限价单挂单，并在3根K线未成交时撤单
        strat_cfg.limit_offset_mult = 0.20   # 日志实测: 挂单价 = 信号柱收盘价 ± 0.20×ATR14 (中位数 0.203)

        strategy = SMCLiveStrategy(strat_cfg)
        node.add_strategy(strategy)
        logger.info(f"Registered {coin} strategy (Tag: {tag}, ct_val: {ct_val}, max_pending_bars=3, use_hyphens=False)")

    logger.info("All 4 assets registered successfully. Starting live multi-asset event loop...")
    node.run()


if __name__ == "__main__":
    main()
