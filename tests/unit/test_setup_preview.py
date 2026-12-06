from datetime import timedelta
from pathlib import Path
import csv
import runpy

from xauusd.config import load_config
from xauusd.domain import SourceHealth, SourceStatus, MarketEvent, Importance
from chart_monitor.preview import FIELDS, make_preview, watch_sizing, write_packet, unavailable

builders = runpy.run_path(str(Path(__file__).with_name("test_strategy.py")))


def snapshot(side="BUY"):
    old = builders["buy_snapshot"]() if side=="BUY" else builders["sell_snapshot"]()
    shift = timedelta(days=2)
    now = old.quote.time+shift
    return old.model_copy(update={
        "quote":old.quote.model_copy(update={"time":now,"received_at":now,
                    "bid":old.quote.ask-0.02 if side=="BUY" else old.quote.bid,
                    "ask":old.quote.ask if side=="BUY" else old.quote.bid+0.02}),
        "snapshot_at":now,
        "account":old.account.model_copy(update={"snapshot_at":now}),
        "bars":{tf:[b.model_copy(update={"time":b.time+shift}) for b in rows] for tf,rows in old.bars.items()},
        "source_health":[SourceHealth(name="calendar",status=SourceStatus.OK,last_success_utc=now)],
    })


def test_buy_watch_is_future_conditional_and_not_an_order():
    snap=snapshot()
    out=make_preview(snap,load_config(),now=snap.snapshot_at)
    assert out["status"] == "WATCH"
    assert out["side"] == "BUY_STOP"
    assert out["entry"] > snap.quote.ask
    assert out["stop"] < out["entry"] < out["target"]
    assert abs((out["target"]-out["entry"])/(out["entry"]-out["stop"])-2)<0.02
    assert out["execution_allowed"] is False
    assert out["expires_at"] == (snap.bars["M15"][-1].time+timedelta(minutes=30)).timestamp()


def test_sell_watch_is_mirrored():
    snap=snapshot("SELL")
    out=make_preview(snap,load_config(),now=snap.snapshot_at)
    assert out["status"] == "WATCH"
    assert out["side"] == "SELL_STOP"
    assert out["target"] < out["entry"] < out["stop"]
    assert out["entry"] < snap.quote.bid


def test_stale_input_removes_all_price_markers():
    snap=snapshot()
    out=make_preview(snap,load_config(),now=snap.snapshot_at+timedelta(seconds=10))
    assert out["status"] != "WATCH"
    assert out["entry"] == out["stop"] == out["target"] == 0


def test_required_calendar_failure_removes_markers():
    snap=snapshot().model_copy(update={"source_health":[]})
    assert make_preview(snap,load_config(),now=snap.snapshot_at)["status"] != "WATCH"


def test_news_block_suppresses_watch():
    snap=snapshot()
    event=MarketEvent(event_id="cpi",title="CPI",importance=Importance.HIGH,scheduled_utc=snap.snapshot_at)
    snap=snap.model_copy(update={"events":[event]})
    assert make_preview(snap,load_config(),now=snap.snapshot_at)["status"] != "WATCH"


def test_existing_position_does_not_get_a_second_setup():
    snap=snapshot()
    snap=snap.model_copy(update={"account":snap.account.model_copy(update={"open_positions":1})})
    out=make_preview(snap,load_config(),now=snap.snapshot_at)
    assert out["status"] == "IN_POSITION"
    assert out["entry"] == 0


def test_crossed_watch_is_not_chased_higher():
    snap=snapshot()
    snap=snap.model_copy(update={"quote":snap.quote.model_copy(update={"bid":2010,"ask":2010.02})})
    out=make_preview(snap,load_config(),now=snap.snapshot_at)
    assert out["status"] == "WAIT"
    assert out["entry"] == 0


def test_sell_watch_is_cancelled_once_price_passes_its_stop():
    snap=snapshot("SELL")
    watch=make_preview(snap,load_config(),now=snap.snapshot_at)
    assert watch["status"] == "WATCH"
    stop=watch["stop"]
    snap=snap.model_copy(update={"quote":snap.quote.model_copy(update={"bid":stop,"ask":stop+0.02})})
    out=make_preview(snap,load_config(),now=snap.snapshot_at)
    assert out["status"] == "WAIT"
    assert out["entry"] == out["stop"] == out["target"] == 0
    assert "before the trigger" in out["reason"]


def test_buy_watch_is_cancelled_once_price_passes_its_stop():
    snap=snapshot()
    watch=make_preview(snap,load_config(),now=snap.snapshot_at)
    assert watch["status"] == "WATCH"
    stop=watch["stop"]
    snap=snap.model_copy(update={"quote":snap.quote.model_copy(update={"bid":stop-0.02,"ask":stop})})
    out=make_preview(snap,load_config(),now=snap.snapshot_at)
    assert out["status"] == "WAIT"
    assert out["entry"] == 0
    assert "before the trigger" in out["reason"]


def test_neutral_trend_with_mixed_m15_has_no_projection(monkeypatch):
    import chart_monitor.preview as module
    snap=snapshot()
    original=module.build_features(snap)
    original["h1"]["regime"]="neutral"
    original["m15"]["ema20"][-4] = original["m15"]["ema20"][-1]
    monkeypatch.setattr(module,"build_features",lambda _:original)
    out = module.make_preview(snap, load_config(), now=snap.snapshot_at)
    assert out["status"] == "WAIT"
    assert out["entry"] == out["stop"] == out["target"] == 0
    assert out["regime"] == "neutral"
    assert out["range_low"] < out["range_high"]
    assert isinstance(out["move_m15"], float)


def test_m15_bias_proposes_an_early_scenario_when_h1_is_neutral(monkeypatch):
    import chart_monitor.preview as module
    snap = snapshot("SELL")
    features = module.build_features(snap)
    features["h1"]["regime"] = "neutral"
    features["m15"]["ema20"][-4] = features["m15"]["ema20"][-1] + 1
    monkeypatch.setattr(module, "build_features", lambda _: features)
    out = make_preview(snap, load_config(), now=snap.snapshot_at)
    assert out["status"] == "SCENARIO"
    assert out["side"] == "SELL_STOP"
    assert out["target"] < out["entry"] < out["stop"]
    assert out["execution_allowed"] is False


def test_nearby_obstacle_downgrades_and_labels_projection(monkeypatch):
    import chart_monitor.preview as module
    snap = snapshot()
    cfg = load_config()
    watch = make_preview(snap, cfg, now=snap.snapshot_at)
    features = module.build_features(snap)
    features["prior_day"]["high"] = (watch["entry"] + watch["target"]) / 2
    monkeypatch.setattr(module, "build_features", lambda _: features)
    out = make_preview(snap, cfg, now=snap.snapshot_at)
    assert out["status"] == "SCENARIO"
    assert "H1 obstacle" in out["reason"]
    assert out["execution_allowed"] is False


def test_watch_sizing_reports_when_broker_minimum_exceeds_cap():
    snap = snapshot()
    assert watch_sizing(snap, load_config(), None) == "Lot estimate unavailable"
    assert watch_sizing(snap, load_config(), -100).startswith("No lot fits: min ")
    assert watch_sizing(snap, load_config(), -0.01).startswith("Preview: ")


def test_packet_is_one_bounded_ascii_row_without_injected_fields(tmp_path):
    data=unavailable("network;failure\nnot a trade",now=snapshot().snapshot_at)
    path=tmp_path/"preview.csv"
    write_packet(data,path)
    rows=list(csv.reader(path.read_text(encoding="ascii").splitlines(),delimiter=";"))
    assert len(rows)==1
    assert len(rows[0])==len(FIELDS)
    assert rows[0][0]=="3"
    assert "\n" not in rows[0][14]


def test_expired_and_future_candles_fail_closed():
    snap=snapshot()
    bars=dict(snap.bars)
    bars["M15"]=[b.model_copy(update={"time":b.time+timedelta(hours=1)}) for b in bars["M15"]]
    snap=snap.model_copy(update={"bars":bars})
    assert make_preview(snap,load_config(),now=snap.snapshot_at)["status"] != "WATCH"


def test_indicator_has_no_trade_or_network_or_file_write_surface():
    import re
    source=(Path(__file__).parents[2]/"overlays/XauSetupPreview.mq5").read_text()
    assert "indicator_chart_window" in source
    assert not re.search(r"\b(OrderSend|OrderSendAsync|CTrade|WebRequest|FileWrite)\s*\(",source)
    assert "#import" not in source
    assert "ACCOUNT_TRADE_MODE_DEMO" in source
    assert "TimeGMT" in source
    assert "SETUP INVALIDATED" in source
    assert "buy && tick.ask<=stop" in source and "sell && tick.bid>=stop" in source


def test_stale_h1_trend_cannot_support_a_fresh_preview():
    snap=snapshot()
    bars=dict(snap.bars)
    bars["H1"]=[b.model_copy(update={"time":b.time-timedelta(days=1)}) for b in bars["H1"]]
    snap=snap.model_copy(update={"bars":bars})
    assert make_preview(snap,load_config(),now=snap.snapshot_at)["status"] == "BLOCKED"


def test_observer_contains_no_order_calls_or_credentials_interface():
    import ast
    for filename in ("preview_worker.py","run_setup_overlay.py"):
        source=(Path(__file__).parents[2]/"scripts"/filename).read_text()
        tree=ast.parse(source)
        calls=[n.func.attr for n in ast.walk(tree) if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute)]
        assert not {"order_send","order_check","login"}.intersection(calls)
        assert "MT5_PASSWORD" not in source
