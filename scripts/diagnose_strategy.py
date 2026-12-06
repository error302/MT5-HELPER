"""Read-only explanation of current frozen-strategy trigger conditions."""
from datetime import datetime,timezone
from pathlib import Path
import json
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/"src")]
from dotenv import dotenv_values
from xauusd.config import load_config
from xauusd.data.mt5_feed import Mt5Feed
from xauusd.domain import AccountMode,MarketSnapshot
from xauusd.features import build_features
from xauusd.strategy import generate_candidate


def main():
    c=dotenv_values(ROOT/"var/secrets/demo_account.env")
    if c.get("MT5_SERVER")!="MetaQuotes-Demo":raise SystemExit("Demo scope required")
    cfg=load_config(ROOT/"config/default.yaml")
    feed=Mt5Feed(expected_login=int(c["MT5_LOGIN"]),expected_mode=AccountMode.DEMO,
                 terminal_path=r"C:\Program Files\MetaTrader 5\terminal64.exe",
                 timestamp_offset_minutes=cfg.broker_timestamp_offset_minutes)
    try:
        feed.connect()
        symbol=cfg.symbol_map["XAUUSD"]
        bars={tf:feed.get_bars(symbol,tf,240) for tf in ("M15","H1")}
        spec=feed.get_symbol_spec(symbol);account=feed.get_account();quote=feed.get_quote(symbol)
        if account.server!="MetaQuotes-Demo":raise SystemExit("Wrong server")
        now=datetime.now(timezone.utc)
        snap=MarketSnapshot(symbol=symbol,quote=quote,bars=bars,symbol_spec=spec,account=account,
                            source_health=[],events=[],dataset_version="diagnostic-only",snapshot_at=now)
        f=build_features(snap);m=f["m15"];h=f["h1"]
        previous,last=m["bars"][-2:];e20=m["last_ema20"]
        bull={"ema20_above_ema50":bool(h["ema20"][-1]>h["ema50"][-1]),
              "close_above_ema50":bool(h["bars"][-1].close>h["ema50"][-1]),
              "ema50_rising":bool(h["ema50"][-1]>h["ema50"][-4])}
        bear={"ema20_below_ema50":bool(h["ema20"][-1]<h["ema50"][-1]),
              "close_below_ema50":bool(h["bars"][-1].close<h["ema50"][-1]),
              "ema50_falling":bool(h["ema50"][-1]<h["ema50"][-4])}
        out={"generated_at_utc":now.isoformat(),"purpose":"Structural diagnostics only; no order or risk approval", "strategy":"ema-pullback-r1", "regime":h["regime"],
             "h1":{"bar_utc":h["bars"][-1].time.isoformat(),"close":h["bars"][-1].close,"ema20":float(h["ema20"][-1]),"ema50":float(h["ema50"][-1]),"bull_conditions":bull,"bear_conditions":bear},
             "m15":{"bar_utc":last.time.isoformat(),"close":last.close,"ema20":float(e20),"atr":float(m["last_atr"]),
                    "buy_conditions":{"ema_touch":bool(last.low<=e20),"close_above_ema":bool(last.close>e20),"close_above_previous_high":bool(last.close>previous.high)},
                    "sell_conditions":{"ema_touch":bool(last.high>=e20),"close_below_ema":bool(last.close<e20),"close_below_previous_low":bool(last.close<previous.low)}},
             "candidate_present":generate_candidate(snap,f) is not None}
        (ROOT/"var/reports/strategy_conditions_20261102.json").write_text(json.dumps(out,indent=2),encoding="utf-8")
        print(json.dumps(out,indent=2))
    finally:feed.disconnect()


if __name__=="__main__":main()
