"""Read-only native preview collector. No order functions are called."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/"src")]

from dotenv import dotenv_values
from chart_monitor.ict_preview import enrich
from chart_monitor.preview import account_journal_dir, make_preview, watch_sizing
from xauusd.calendar_feed import fetch_calendar
from xauusd.config import load_config
from xauusd.data.mt5_feed import FeedError, Mt5Feed
from xauusd.domain import AccountMode, MarketSnapshot


def collect():
    local=dotenv_values(ROOT/"var/secrets/demo_account.env")
    # Demo safety rests on account trade_mode + login identity (enforced by the
    # feed), not on a server-name string this broker renames at will.
    if not str(local.get("MT5_SERVER") or "").strip() or not str(local.get("MT5_LOGIN","")).isdigit():
        raise RuntimeError("Demo identity is not configured")
    cfg=load_config(ROOT/"config/active.yaml")
    from xauusd.data.terminal import discover_terminal_path

    feed=Mt5Feed(expected_login=int(local["MT5_LOGIN"]),expected_mode=AccountMode.DEMO,
                 terminal_path=discover_terminal_path(),
                 timestamp_offset_minutes=cfg.broker_timestamp_offset_minutes)
    try:
        feed.connect()
        import MetaTrader5 as mt5
        info=mt5.terminal_info()
        health,events=fetch_calendar(ROOT/"var/calendar")
        symbol=feed.resolve_symbol("XAUUSD",exact=cfg.symbol_map["XAUUSD"])
        bars={"M15":feed.get_bars(symbol,"M15",360), "H1":feed.get_bars(symbol,"H1",240)}
        try:
            bars["M5"] = feed.get_bars(symbol, "M5", 192)
        except FeedError:
            bars["M5"] = []
        spec=feed.get_symbol_spec(symbol)
        account=feed.get_account()
        if account.mode is not AccountMode.DEMO:raise RuntimeError("Not a demo account")
        quote=feed.get_quote(symbol)
        now=datetime.now(timezone.utc)
        snap=MarketSnapshot(symbol=symbol,quote=quote,bars=bars,symbol_spec=spec,account=account,
                            source_health=[health],events=events,dataset_version="prospective-mt5-preview",snapshot_at=now)
        preview=make_preview(snap,cfg,now=now)
        # In DEMO_RESEARCH the chart shows the scanner's chosen setup, not the
        # legacy single-profile watch: same packet format, scanner levels.
        if getattr(cfg, "operating_mode", "RESEARCH") == "DEMO_RESEARCH" and not account.open_positions and not account.pending_orders:
            try:
                from xauusd.scanner import apply_pending_style, scan, setup_state

                scanned = scan(snap, cfg)
                best = scanned.best
                if best is not None and best.approved:
                    cand = apply_pending_style(best.candidate, cfg)
                    preview = {**preview, "status": "WATCH",
                               "side": "BUY_STOP" if cand.side.value == "BUY" else "SELL_STOP",
                               "entry": cand.entry, "stop": cand.stop, "target": cand.target,
                               "expires_at": cand.expiry.timestamp(),
                               "reason": f"Scanner {best.strategy} score {best.score:.2f} | {cand.trigger_note}",
                               "execution_allowed": False}
                elif best is not None:
                    preview = {**preview, "status": "WAIT",
                               "reason": f"Scanner {best.strategy}: {setup_state(best)} {best.blockers or best.reasons}",
                               "execution_allowed": False}
            except Exception as exc:
                preview["engine_status"] = f"scanner unavailable: {type(exc).__name__}"
        try:
            enrich(preview, snap, ROOT / "var/preview/ict_shadow.sqlite3")
        except (OSError, sqlite3.Error):
            preview["ict_status"] = "Shadow journal unavailable"
        if preview["status"] in {"WATCH", "SCENARIO", "ICT_WATCH"}:
            side = mt5.ORDER_TYPE_BUY if preview["side"].startswith("BUY") else mt5.ORDER_TYPE_SELL
            stop_pnl = mt5.order_calc_profit(
                side, symbol, float(spec.volume_min), preview["entry"], preview["stop"]
            )
            preview["sizing"] = watch_sizing(snap, cfg, stop_pnl)
        try:
            acct_dir = account_journal_dir(ROOT, int(local["MT5_LOGIN"]))
            latest_path = acct_dir / "latest.json"
            if not latest_path.exists():
                latest_path = ROOT / "var/demo/latest.json"
            latest=json.loads(latest_path.read_text())
            age=(now-datetime.fromisoformat(latest["updated_at_utc"])).total_seconds()
            if 0<=age<=60:
                engine = latest["result"]
                decision = engine.get("decision", {})
                blockers = decision.get("blockers", [])
                blocker = engine.get("blocker") or (blockers[0] if blockers else "")
                blocker = blocker.split(":", 1)[0]
                status = engine.get("status", "unavailable")
                preview["engine_status"] = f"{status} ({blocker})" if blocker else status
        except (ValueError,OSError,KeyError):pass
        return {"ok":True,"preview":preview,"common_files":str(Path(info.commondata_path)/"Files")}
    finally:
        feed.disconnect()


if __name__=="__main__":
    try:result=collect()
    except Exception as exc:result={"ok":False,"error_type":type(exc).__name__}
    print(json.dumps(result,default=str))
