#!/usr/bin/env python3
"""Read-only walk-forward validation across three untouched 30-day windows."""
import importlib.util, json, time
from datetime import datetime, timezone

spec = importlib.util.spec_from_file_location("xtra_backtest", "railway/backtest.py")
bt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bt)

WINDOWS = [
    ("2026-08-01T00:00:00Z", "2026-08-31T00:00:00Z"),
    ("2026-08-31T00:00:00Z", "2026-09-30T00:00:00Z"),
    ("2026-09-30T00:00:00Z", "2026-10-30T00:00:00Z"),
]
def epoch(s):
    return int(datetime.fromisoformat(s.replace("Z","+00:00")).timestamp())

def signal_factory(long_rsi, short_rsi, momentum=False):
    def signal(closes, price, change):
        if len(closes)<55: return None
        e20=bt._ema(closes,20); e50=bt._ema(closes,50)
        rv=bt._rsi(closes); mv=bt._macd(closes)
        if rv is None or mv is None: return None
        up=e20>e50 and price>e20 and mv>0 and long_rsi[0]<=rv<=long_rsi[1]
        down=e20<e50 and price<e20 and mv<0 and short_rsi[0]<=rv<=short_rsi[1]
        if momentum:
            up=up and price>closes[-2]
            down=down and price<closes[-2]
        if not (up or down): return None
        side="LONG" if up else "SHORT"
        score=75
        if (side=="LONG" and price>closes[-2]) or (side=="SHORT" and price<closes[-2]): score+=10
        if (side=="LONG" and change>0) or (side=="SHORT" and change<0): score+=5
        return side,score
    return signal

VARIANTS = [
    {"name":"baseline","long":[55,68],"short":[32,45],"momentum":False,"stop":.005,"t1":.010,"t2":.015},
    {"name":"narrow_rsi","long":[58,66],"short":[34,42],"momentum":False,"stop":.005,"t1":.010,"t2":.015},
    {"name":"candle_confirmed","long":[55,68],"short":[32,45],"momentum":True,"stop":.005,"t1":.010,"t2":.015},
    {"name":"narrow_rsi_wider_targets","long":[58,66],"short":[34,42],"momentum":True,"stop":.007,"t1":.012,"t2":.018},
]
SYMBOLS=("BTC_USDT","ETH_USDT","SOL_USDT")
# Cache candles so each market/window is downloaded once, then reused by all variants.
candle_cache={}
original_candles=bt._candles_mexc
def cached_candles(symbol,start,end):
    key=(symbol,start,end)
    if key not in candle_cache:
        candle_cache[key]=original_candles(symbol,start,end)
    return candle_cache[key]
bt._candles_mexc=cached_candles

results=[]
original_time=time.time
try:
    for start_text,end_text in WINDOWS:
        start_ts,end_ts=epoch(start_text),epoch(end_text)
        time.time=lambda: end_ts
        for variant in VARIANTS:
            bt._signal=signal_factory(variant["long"],variant["short"],variant["momentum"])
            bt.STOP_PCT=variant["stop"]; bt.TARGET1_PCT=variant["t1"]; bt.TARGET2_PCT=variant["t2"]
            for symbol in SYMBOLS:
                try:
                    result=bt.run_backtest("mexc",symbol,30)
                    item={"window_start_utc":start_text,"window_end_utc":end_text,
                          "variant":variant["name"],**result}
                except Exception as exc:
                    item={"window_start_utc":start_text,"window_end_utc":end_text,
                          "variant":variant["name"],"symbol":symbol,"ok":False,"error":str(exc)}
                results.append(item)
                print(json.dumps(item,ensure_ascii=False))
                time.sleep(.15)
finally:
    time.time=original_time
    bt._candles_mexc=original_candles

with open("multi-period-validation.json","w",encoding="utf-8") as f:
    json.dump(results,f,ensure_ascii=False,indent=2)
if not any(x.get("ok") for x in results):
    raise SystemExit("No valid results.")
