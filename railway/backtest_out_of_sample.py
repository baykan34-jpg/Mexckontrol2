#!/usr/bin/env python3
"""Out-of-sample, read-only validation on a fixed historical window."""
import importlib.util, json, time
from datetime import datetime, timezone

spec = importlib.util.spec_from_file_location("xtra_backtest", "railway/backtest.py")
bt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bt)

WINDOW_END = 1795910400
WINDOW_START = WINDOW_END - 30 * 86400

def signal_factory(long_rsi, short_rsi, require_candle_momentum=False):
    def signal(closes, price, change):
        if len(closes) < 55:
            return None
        e20=bt._ema(closes,20); e50=bt._ema(closes,50)
        rv=bt._rsi(closes); mv=bt._macd(closes)
        if rv is None or mv is None:
            return None
        up=e20>e50 and price>e20 and mv>0 and long_rsi[0]<=rv<=long_rsi[1]
        down=e20<e50 and price<e20 and mv<0 and short_rsi[0]<=rv<=short_rsi[1]
        if require_candle_momentum:
            up = up and price > closes[-2]
            down = down and price < closes[-2]
        if not (up or down):
            return None
        side="LONG" if up else "SHORT"
        score=75
        if (side=="LONG" and price>closes[-2]) or (side=="SHORT" and price<closes[-2]):
            score+=10
        if (side=="LONG" and change>0) or (side=="SHORT" and change<0):
            score+=5
        return (side,score)
    return signal

variants = [
    {"name":"baseline","long_rsi":[55,68],"short_rsi":[32,45],"momentum":False,"stop":0.005,"target1":0.010,"target2":0.015},
    {"name":"narrow_rsi","long_rsi":[58,66],"short_rsi":[34,42],"momentum":False,"stop":0.005,"target1":0.010,"target2":0.015},
    {"name":"candle_confirmed","long_rsi":[55,68],"short_rsi":[32,45],"momentum":True,"stop":0.005,"target1":0.010,"target2":0.015},
    {"name":"narrow_rsi_wider_targets","long_rsi":[58,66],"short_rsi":[34,42],"momentum":True,"stop":0.007,"target1":0.012,"target2":0.018},
]
symbols=("BTC_USDT","ETH_USDT","SOL_USDT")
results=[]
original_time = time.time
try:
    # Freeze the backtest's end timestamp so every variant uses exactly
    # 2026-10-30 through 2026-11-29 UTC, independent of workflow run time.
    time.time = lambda: WINDOW_END
    for variant in variants:
        bt._signal=signal_factory(variant["long_rsi"],variant["short_rsi"],variant["momentum"])
        bt.STOP_PCT=variant["stop"]; bt.TARGET1_PCT=variant["target1"]; bt.TARGET2_PCT=variant["target2"]
        for symbol in symbols:
            try:
                result=bt.run_backtest("mexc",symbol,30)
                item={"variant":variant["name"],"window_start_utc":datetime.fromtimestamp(WINDOW_START,timezone.utc).isoformat(),
                      "window_end_utc":datetime.fromtimestamp(WINDOW_END,timezone.utc).isoformat(),**result}
                results.append(item)
                print(json.dumps(item,ensure_ascii=False))
            except Exception as exc:
                item={"variant":variant["name"],"symbol":symbol,"ok":False,"error":str(exc),
                      "window_start_utc":datetime.fromtimestamp(WINDOW_START,timezone.utc).isoformat(),
                      "window_end_utc":datetime.fromtimestamp(WINDOW_END,timezone.utc).isoformat()}
                results.append(item); print(json.dumps(item,ensure_ascii=False))
            time.sleep(0.2)
finally:
    time.time = original_time

with open("out-of-sample-results.json","w",encoding="utf-8") as f:
    json.dump(results,f,ensure_ascii=False,indent=2)
if not any(x.get("ok") for x in results):
    raise SystemExit("No valid out-of-sample result.")
