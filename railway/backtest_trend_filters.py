#!/usr/bin/env python3
"""Read-only trend-strength and sideways-market filter experiments."""
import importlib.util, json, time
from datetime import datetime, timezone

spec=importlib.util.spec_from_file_location("xtra_backtest","railway/backtest.py")
bt=importlib.util.module_from_spec(spec); spec.loader.exec_module(bt)
WINDOWS=[
 ("2026-08-01T00:00:00Z","2026-08-31T00:00:00Z"),
 ("2026-08-31T00:00:00Z","2026-09-30T00:00:00Z"),
 ("2026-09-30T00:00:00Z","2026-10-30T00:00:00Z"),
]
def epoch(s): return int(datetime.fromisoformat(s.replace("Z","+00:00")).timestamp())

def signal_factory(min_spread_pct=0.0,min_slope_pct=0.0):
 def signal(closes,price,change):
  if len(closes)<60: return None
  e20=bt._ema(closes,20); e50=bt._ema(closes,50)
  e50_prev=bt._ema(closes[:-5],50)
  rv=bt._rsi(closes); mv=bt._macd(closes)
  if rv is None or mv is None or not price: return None
  spread=abs(e20-e50)/price*100
  slope=(e50/e50_prev-1)*100 if e50_prev else 0
  if spread<min_spread_pct: return None
  up=e20>e50 and price>e20 and mv>0 and 55<=rv<=68 and slope>=min_slope_pct
  down=e20<e50 and price<e20 and mv<0 and 32<=rv<=45 and slope<=-min_slope_pct
  if not (up or down): return None
  side="LONG" if up else "SHORT"
  score=75
  if (side=="LONG" and price>closes[-2]) or (side=="SHORT" and price<closes[-2]): score+=10
  if (side=="LONG" and change>0) or (side=="SHORT" and change<0): score+=5
  return side,score
 return signal

VARIANTS=[
 {"name":"baseline","spread":0.0,"slope":0.0,"stop":.005,"t1":.010,"t2":.015},
 {"name":"ema_spread_filter_0_10pct","spread":.10,"slope":0.0,"stop":.005,"t1":.010,"t2":.015},
 {"name":"ema50_slope_filter_0_10pct","spread":0.0,"slope":.10,"stop":.005,"t1":.010,"t2":.015},
 {"name":"combined_spread_slope_filter","spread":.10,"slope":.10,"stop":.007,"t1":.012,"t2":.018},
]
SYMBOLS=("BTC_USDT","ETH_USDT","SOL_USDT")
cache={}; original_candles=bt._candles_mexc
def cached(symbol,start,end):
 key=(symbol,start,end)
 if key not in cache: cache[key]=original_candles(symbol,start,end)
 return cache[key]
bt._candles_mexc=cached
results=[]; original_time=time.time
try:
 for start_text,end_text in WINDOWS:
  end_ts=epoch(end_text); time.time=lambda:end_ts
  for v in VARIANTS:
   bt._signal=signal_factory(v["spread"],v["slope"])
   bt.STOP_PCT=v["stop"]; bt.TARGET1_PCT=v["t1"]; bt.TARGET2_PCT=v["t2"]
   for symbol in SYMBOLS:
    try:
     result=bt.run_backtest("mexc",symbol,30)
     item={"window_start_utc":start_text,"window_end_utc":end_text,"variant":v["name"],**result}
    except Exception as exc:
     item={"window_start_utc":start_text,"window_end_utc":end_text,"variant":v["name"],"symbol":symbol,"ok":False,"error":str(exc)}
    results.append(item); print(json.dumps(item,ensure_ascii=False)); time.sleep(.15)
finally:
 time.time=original_time; bt._candles_mexc=original_candles
with open("trend-filter-results.json","w",encoding="utf-8") as f: json.dump(results,f,ensure_ascii=False,indent=2)
if not any(x.get("ok") for x in results): raise SystemExit("No valid results.")
