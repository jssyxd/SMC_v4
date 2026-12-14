#!/usr/bin/env python3
"""5-hour watchdog for the VPS SMC v5 demo trading stack.

Collects every 60s:
  * nautilus-okx-demo and okx-rejected-shadow service state
  * strategy file SHA-256 and version.json
  * runtime_state.json (stale, positions, trades, PnL, rolling halt/decay)
  * new ERROR/CRITICAL/Traceback/WARN lines from docker logs
  * order/fill/exit/halt events and SIGNAL lines
  * rejected-signal shadow log/summary growth and outcomes

Writes:
  /opt/nautilus/logs/watchdog_5h.jsonl (one JSON line per poll)
  /opt/nautilus/logs/watchdog_5h_summary.json (live summary/incidents)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

CONTAINER = "nautilus-okx-demo"
LOG_DIR = Path("/opt/nautilus/logs")
WATCHDOG_LOG = LOG_DIR / "watchdog_5h.jsonl"
WATCHDOG_SUMMARY = LOG_DIR / "watchdog_5h_summary.json"
RUNTIME_PATH = LOG_DIR / "runtime_state.json"
VERSION_PATH = LOG_DIR / "version.json"
HALT_PATH = LOG_DIR / "halt.json"
SHADOW_PATH = LOG_DIR / "rejected_signals_shadow.jsonl"
SHADOW_SUMMARY = LOG_DIR / "rejected_signals_shadow_summary.json"
STRATEGY_PATH = Path("/opt/nautilus/strategies/smc_live_trader_logparams.py")
EXPECTED_SHA = "a37f8563c3ed65cd140f6c59cc029fa59413f05b253f22ddffa71ee306ce77b6"

_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)")
_SIGNAL_RE = re.compile(
    r"\[(?P<symbol>[A-Z0-9-]+-USDT-SWAP)\]\s+SIGNAL:\s+(?P<direction>LONG|SHORT)\s*\|\s*"
    r"Score=(?P<score>[0-9.]+)\s*\|\s*Evidential\s+u=(?P<u>[0-9.]+),\s*C=(?P<C>[0-9.]+)\s*\|"
    r"\s*Gate Passed:\s*(?P<passed>True|False)"
)
_TRADE_RE = re.compile(
    r"(ENTRY CONFIRMED ON_ORDER_FILLED|ENTRY FILLED|OrderFilled\(|TP1 TARGET FILLED|TP2 TARGET FILLED|"
    r"ROUND CLOSED|Submitting FLATTEN|FLATTEN FILL|GLOBAL HALT|Order REJECTED|Order DENIED|"
    r"HALT flatten|STOP_LOSS|TAKE_PROFIT|Submitted TP1|Submitted TP2)"
)
_ERROR_RE = re.compile(r"\[(ERROR|CRITICAL)\]|Traceback|Exception")
_WARN_RE = re.compile(r"\[WARN\]")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def run(cmd: List[str], timeout: int = 20) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or "") + (r.stderr or "")
    except Exception as exc:
        return f"__CMD_ERROR__ {exc}"


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def safe_json(path: Path) -> Optional[dict]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return None


def sha256_file(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=int, default=18000)
    ap.add_argument("--interval", type=int, default=60)
    ap.add_argument("--run-id", default="")
    args = ap.parse_args()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    run_start = datetime.now(timezone.utc)
    run_end = run_start + timedelta(seconds=args.duration)
    run_id = args.run_id or run_start.strftime("%Y%m%dT%H%M%SZ")
    WATCHDOG_LOG.write_text("", encoding="utf-8")

    seen_lines: Set[str] = set()
    incidents: List[Dict[str, Any]] = []
    incident_keys: Set[str] = set()
    trade_events: List[Dict[str, Any]] = []
    new_signals: List[Dict[str, Any]] = []
    new_errors: List[Dict[str, Any]] = []
    new_warnings: List[Dict[str, Any]] = []
    ws_resets = 0
    signals_total = 0
    signals_rejected = 0
    signals_passed = 0
    errors_total = 0
    warnings_total = 0
    polls = 0
    last_runtime_poll: Optional[Dict[str, Any]] = None
    last_summary: Dict[str, Any] = {}
    scan_since = run_start - timedelta(minutes=15)
    completed = False

    def add_incident(kind: str, detail: str, key: Optional[str] = None) -> None:
        k = key or f"{kind}:{detail[:80]}"
        if k in incident_keys:
            return
        incident_keys.add(k)
        rec = {"ts": iso(datetime.now(timezone.utc)), "kind": kind, "detail": detail}
        incidents.append(rec)

    while True:
        now = datetime.now(timezone.utc)
        p_utc = iso(now)
        poll: Dict[str, Any] = {"ts": p_utc, "run_id": run_id, "elapsed_s": int((now - run_start).total_seconds())}
        # 1. containers / services
        container_info = run(["docker", "inspect", "-f",
                              "{{.State.Running}}|{{.State.Status}}|{{.RestartCount}}|{{.State.StartedAt}}",
                              CONTAINER]).strip()
        parts = container_info.split("|")
        poll["container"] = container_info
        if len(parts) >= 4:
            poll["container_running"] = (parts[0] == "true")
            poll["container_status"] = parts[1]
            poll["container_restarts"] = int(parts[2]) if parts[2].isdigit() else None
            poll["container_started_at"] = parts[3]
        else:
            poll["container_running"] = False
            poll["container_status"] = "inspect_failed"
            add_incident("container_down", container_info, "container_down")
        if not poll.get("container_running"):
            add_incident("container_down", container_info or "docker inspect failed", "container_down")
        shadow_service = run(["systemctl", "is-active", "okx-rejected-shadow.service"]).strip()
        poll["shadow_service"] = shadow_service
        if shadow_service != "active":
            add_incident("shadow_service_down", shadow_service, "shadow_service_down")
        watchdog_service = run(["systemctl", "is-active", "okx-watchdog-5h.service"]).strip()
        poll["watchdog_service"] = watchdog_service

        # 2. code and version
        sha = sha256_file(STRATEGY_PATH)
        poll["strategy_sha256"] = sha
        poll["strategy_sha256_matches_expected"] = (sha == EXPECTED_SHA)
        if sha != EXPECTED_SHA:
            add_incident("strategy_sha_mismatch", f"actual={sha} expected={EXPECTED_SHA}", "strategy_sha_mismatch")
        version = safe_json(VERSION_PATH) or {}
        poll["version"] = {k: version.get(k) for k in ("version", "strategy_sha256", "risk_control_version", "stats_since_utc")}

        # 3. runtime state
        rt = safe_json(RUNTIME_PATH) or {}
        updated = parse_iso(rt.get("updated_at"))
        stale_sec = int((now - updated).total_seconds()) if updated else None
        poll["runtime_updated_at"] = rt.get("updated_at")
        poll["runtime_stale_sec"] = stale_sec
        if stale_sec is not None and stale_sec > 1200:
            add_incident("runtime_stale", f"stale_sec={stale_sec}", "runtime_stale")
        if stale_sec is None:
            add_incident("runtime_missing", "runtime_state.json missing/invalid", "runtime_missing")
        rolling = rt.get("rolling") or {}
        poll["rolling"] = {k: rolling.get(k) for k in ("window", "rounds", "wins", "sl_losses", "win_rate", "sl_rate", "rolling_net_pnl", "drawdown_from_peak", "pnl_decay_warning")}
        poll["halted"] = bool(rt.get("halted")) if rt else None
        poll["exit_total"] = rt.get("exit_total")
        poll["exit_counts"] = rt.get("exit_counts") or {}
        syms = {}
        for s, v in (rt.get("symbols") or {}).items():
            syms[s] = {k: v.get(k) for k in ("in_position", "pos_side", "position_qty", "total_trades", "winning_trades", "realized_pnl", "halted", "exit_stage")}
        poll["symbols"] = syms
        last_runtime_poll = {"ts": p_utc, "rolling": poll["rolling"], "exit_total": poll["exit_total"],
                             "exit_counts": poll["exit_counts"], "symbols": syms, "halted": poll["halted"]}
        if HALT_PATH.exists() or poll.get("halted"):
            add_incident("halt_active", "halt.json exists or runtime halted=true", "halt_active")

        # 4. logs delta
        since_s = iso(max(scan_since, now - timedelta(hours=2))).replace("+00:00", "Z")
        raw_logs = run(["docker", "logs", CONTAINER, "--since", since_s], timeout=30)
        scan_since = now
        poll_new_events: List[str] = []
        for line in raw_logs.splitlines():
            if not line.strip():
                continue
            h = hashlib.sha1(line.encode("utf-8", "ignore")).hexdigest()
            if h in seen_lines:
                continue
            seen_lines.add(h)
            ts_m = _TS_RE.search(line)
            line_ts = ts_m.group(1) if ts_m else p_utc
            if _ERROR_RE.search(line):
                errors_total += 1
                rec = {"ts": line_ts, "line": line[:1000]}
                new_errors.append(rec)
                known = ("Cannot open NETTING position" in line and
                         any(fid in line for fid in ("4907189174", "4907189175", "4907189176")))
                if not known:
                    add_incident("strategy_error", line[:500], f"strategy_error:{line_ts}:{line[:120]}")
                poll_new_events.append("ERROR: " + line[:400])
            elif _WARN_RE.search(line):
                warnings_total += 1
                rec = {"ts": line_ts, "line": line[:1000]}
                new_warnings.append(rec)
                if "connection error, terminating" in line:
                    ws_resets += 1
            if "SIGNAL:" in line:
                m = _SIGNAL_RE.search(line)
                if m:
                    passed = (m.group("passed") == "True")
                    signals_total += 1
                    if passed:
                        signals_passed += 1
                    else:
                        signals_rejected += 1
                    sig = {
                        "ts": line_ts,
                        "symbol": m.group("symbol"),
                        "direction": m.group("direction"),
                        "score": float(m.group("score")),
                        "u": float(m.group("u")),
                        "C": float(m.group("C")),
                        "gate_passed": passed,
                    }
                    new_signals.append(sig)
                    poll_new_events.append(f"SIGNAL {sig}")
            if _TRADE_RE.search(line):
                ev = {"ts": line_ts, "line": line[:1200]}
                trade_events.append(ev)
                poll_new_events.append("TRADE: " + line[:500])
                if any(x in line for x in ("Order REJECTED", "Order DENIED")):
                    add_incident("order_rejected_or_denied", line[:500], "order_reject")
                if "GLOBAL HALT" in line:
                    add_incident("global_halt", line[:500], "global_halt")
        poll["new_log_events"] = len(poll_new_events)
        poll["new_errors"] = [e["line"] for e in new_errors[-5:]]
        poll["new_error_count_delta"] = len(poll_new_events)
        poll["ws_resets_total"] = ws_resets

        # 5. shadow log
        shadow_lines = 0
        if SHADOW_PATH.exists():
            try:
                shadow_lines = sum(1 for ln in SHADOW_PATH.read_text(encoding="utf-8").splitlines() if ln.strip())
            except Exception:
                shadow_lines = 0
        shadow_sum = safe_json(SHADOW_SUMMARY) or {}
        poll["shadow_log_lines"] = shadow_lines
        poll["shadow_summary"] = {k: shadow_sum.get(k) for k in ("total_rejected_signals", "closed_outcomes", "mean_shadow_r", "status_counts")}

        polls += 1
        poll["counts"] = {
            "polls": polls, "signals_total": signals_total, "signals_gate_rejected": signals_rejected,
            "signals_gate_passed": signals_passed, "errors_total": errors_total, "warnings_total": warnings_total,
            "ws_resets": ws_resets, "trade_events": len(trade_events),
        }
        with WATCHDOG_LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(poll, ensure_ascii=False) + "\n")

        elapsed = int((now - run_start).total_seconds())
        completed = elapsed >= args.duration
        last_summary = {
            "run_id": run_id,
            "run_start_utc": iso(run_start),
            "run_end_utc": iso(run_end),
            "duration_target_s": args.duration,
            "elapsed_s": elapsed,
            "completed": completed,
            "polls": polls,
            "last_poll_utc": p_utc,
            "container_status": poll.get("container_status"),
            "container_running": poll.get("container_running"),
            "container_restarts": poll.get("container_restarts"),
            "container_info": poll.get("container"),
            "shadow_service": shadow_service,
            "watchdog_service": watchdog_service,
            "strategy_sha256": sha,
            "strategy_sha256_matches_expected": (sha == EXPECTED_SHA),
            "runtime_stale_sec": stale_sec,
            "runtime_last": last_runtime_poll,
            "counts": poll["counts"],
            "signals_recent": new_signals[-50:],
            "trade_events": trade_events[-100:],
            "errors_recent": new_errors[-50:],
            "warnings_recent": new_warnings[-30:],
            "incidents": incidents,
            "shadow_log_lines": shadow_lines,
            "shadow_summary": shadow_sum,
            "completed_ts": p_utc if completed else None,
        }
        WATCHDOG_SUMMARY.write_text(json.dumps(last_summary, indent=2, ensure_ascii=False), encoding="utf-8")

        if completed:
            break
        remaining = args.duration - elapsed
        time.sleep(min(args.interval, max(1, remaining)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
