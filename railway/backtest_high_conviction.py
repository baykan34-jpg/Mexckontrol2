#!/usr/bin/env python3
"""Read-only high-conviction signal experiments."""
import importlib.util,json,time
from datetime import datetime
spec=importlib.util.spec_from_file_location("xtra_backtest","railway/backtest.py")
bt=importlib.util.module_from_spec(spec);spec.loader.exec_module(bt)
WINDOWS=[("2026-08-01T00:00:00Z","2026-08-31T00:00:00Z"),("2026-08-31T00:00:00Z","2026-09-30T00:00:00Z"),("2026-09-30T00:00:00Z","2026-10-30T00:00:00Z")]
def epoch(s): return int(datetime.fromisoformat(s.replace("Z","+00:00")).timestamp())
def make_signal(v):
 def signal(closes,price,change):
  if len(closes)<60:return None
  e20=bt._ema(closes,20);e50=bt._ema(closes,50);e50p=bt._ema(closes[:-5],50)
  r=bt._rsi(closes);m=bt._macd(closes)
  if r is None or m is None or not e50p or not price:return None
  spread=abs(e20-e50)/price*100;slope=(e50/e50p-1)*100
  long=(e20>e50 and price>e20 and m>0 and r>=v["rsi_long"] and r<=68 and slope>=v["slope"] and spread>=v["spread"])
  short=(e20<e50 and price<e20 and m<0 and r<=v["rsi_short"] and r>=32 and slope<=-v["slope"] and spread>=v["spread"])
  if not(long or short):return None
  side="LONG" if long else "SHORT"
  if v["momentum"]:
   recent=closes[-4:]
   if side=="LONG" and not(recent[-1]>recent[-2]>recent[-3]):return None
   if side=="SHORT" and not(recent[-1]<recent[-2]<recent[-3]):return None
  score=75
  if (side=="LONG" and price>closes[-2]) or (side=="SHORT" and price<closes[-2]):score+=10
  if (side=="LONG" and change>0) or (side=="SHORT" and change<0):score+=5
  return side,score
 return signal
VARIANTS=[
 {"name":"baseline","spread":0.0,"slope":0.0,"rsi_long":55,"rsi_short":45,"momentum":False},
 {"name":"stronger_ema_spread_0_20","spread":0.20,"slope":0.0,"rsi_long":55,"rsi_short":45,"momentum":False},
 {"name":"stronger_slope_0_15","spread":0.0,"slope":0.15,"rsi_long":55,"rsi_short":45,"momentum":False},
 {"name":"narrow_rsi_plus_3c_momentum","spread":0.10,"slope":0.10,"rsi_long":58,"rsi_short":42,"momentum":True},
]
SYMBOLS=("BTC_USDT","ETH_USDT","SOL_USDT")
cache={};original=bt._candles_mexc
def cached(symbol,start,end):
 key=(symbol,start,end)
 if key not in cache:cache[key]=original(symbol,start,end)
 return cache[key]
bt._candles_mexc=cached
results=[];real_time=time.time
try:
 for a,b in WINDOWS:
  time.time=lambda:epoch(b)
  for v in VARIANTS:
   bt._signal=make_signal(v)
   for symbol in SYMBOLS:
    try:
     r=bt.run_backtest("mexc",symbol,30)
     results.append({"window_start_utc":a,"window_end_utc":b,"variant":v["name"],**r})
    except Exception as e:results.append({"window_start_utc":a,"window_end_utc":b,"variant":v["name"],"symbol":symbol,"ok":False,"error":str(e)})
finally:
 time.time=real_time;bt._candles_mexc=original
with open("high-conviction-results.json","w",encoding="utf-8") as f:json.dump(results,f,ensure_ascii=False,indent=2)
print(json.dumps({"tests":len(results),"successful":sum(bool(x.get("ok")) for x in results),"results_file":"high-conviction-results.json"}))
if not any(x.get("ok") for x in results):raise SystemExit("No successful tests")
