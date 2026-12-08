"""Explicit synthetic display fixture, never an order or strategy result.

Pause the preview observer before using, then restore it after inspection.
Usage: python scripts/check_overlay_display.py BUY_STOP|SELL_STOP|EXPIRED|ICT_SELL
"""
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/"src")]
from chart_monitor.preview import unavailable,write_packet


def main():
    side=sys.argv[1] if len(sys.argv)>1 else ""
    if side not in {"BUY_STOP","SELL_STOP","EXPIRED","ICT_SELL"}:raise SystemExit("Choose an explicit display fixture")
    import MetaTrader5 as mt5
    from xauusd.data.terminal import discover_terminal_path

    if not mt5.initialize(path=discover_terminal_path(),timeout=10000):
        raise SystemExit("Demo terminal unavailable")
    try:
        account=mt5.account_info()
        if account is None or account.trade_mode!=mt5.ACCOUNT_TRADE_MODE_DEMO:
            raise SystemExit("Refusing a non-demo account")
        tick=mt5.symbol_info_tick("XAUUSD")
        now=datetime.now(timezone.utc)
        buy=side not in {"SELL_STOP","ICT_SELL"}
        entry=round(tick.ask+3 if buy or side=="ICT_SELL" else tick.bid-3,2)
        data=unavailable("SYNTHETIC UI FIXTURE. No order, forecast or performance evidence.",now=now)
        data.update(account_login=account.login,status="WATCH",side="BUY_STOP" if buy else "SELL_STOP",
                    entry=entry,stop=round(entry-2 if buy else entry+2,2),target=round(entry+4 if buy else entry-4,2),
                    bid=tick.bid,ask=tick.ask,quote_time=now.timestamp(),
                    expires_at=(now+timedelta(minutes=1)).timestamp(),engine_status="DISPLAY TEST",
                    profile="SYNTHETIC_DISPLAY_TEST",regime="fixture",move_m15=0,
                    sizing="Display fixture: 0.01 lots (example only)")
        if side=="ICT_SELL":
            data.update(status="ICT_WATCH",side="SELL_LIMIT",
                        ict_status="New York | Asia high swept | M5 shift | FVG",
                        ict_level=entry+1.5,ict_swing=entry-1.5,
                        ict_gap_low=entry-0.5,ict_gap_high=entry+0.5)
        if side=="EXPIRED":data["expires_at"]=(now-timedelta(seconds=1)).timestamp()
        path=Path(mt5.terminal_info().commondata_path)/"Files/XauSetupPreview/preview.csv"
        write_packet(data,path)
        public={k:v for k,v in data.items() if k!="account_login"}
        (ROOT/"var/reports"/f"overlay_{side.lower()}_fixture.json").write_text(json.dumps(public,indent=2),encoding="utf-8")
        print({k:public[k] for k in ("side","entry","stop","target","profile")})
    finally:mt5.shutdown()


if __name__=="__main__":main()
