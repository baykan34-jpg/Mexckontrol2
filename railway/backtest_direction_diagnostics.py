#!/usr/bin/env python3
"""Read-only LONG vs SHORT diagnostics for the independently tested candidate."""
import importlib.util,json,time
from datetime import datetime
spec=importlib.util.spec_from_file_location("xtra_backtest","railway/backtest.py")
bt=importlib.util.module_from_spec(spec);spec.loader.exec_module(bt)
WINDOWS=[("2026-10-30T00:00:00Z","2026-11-29T00:00:00Z"),("2026-11-29T00:00:00Z","2026-12-29T00:00:00Z")]
SYMBOLS=("BTC_USDT","ETH_USDT","SOL_USDT","BNB_USDT","XRP_USDT","DOGE_USDT","ADA_USDT","LINK_USDT","AVAX_USDT","SUI_USDT")
def epoch(s):return int(datetime.fromisoformat(s.replace("Z","+00:00")).timestamp())
def candidate_signal(allowed):
 def signal(closes,price,change):
  if len(closes)<60:return None
  e20=bt._ema(closes,20);e50=bt._ema(closes,50);e50p=bt._ema(closes[:-5],50)
  r=bt._rsi(closes);m=bt._macd(closes)
  if r is None or m is None or not e50p or not price:return None
  spread=abs(e20-e50)/price*100;slope=(e50/e50p-1)*100
  long=e20>e50 and price>e20 and m>0 and 58<=r<=68 and slope>=.10 and spread>=.10
  short=e20<e50 and price<e20 and m<0 and 32<=r<=42 and slope<=-.10 and spread>=.10
  if long:
   recent=closes[-4:]
   if not(recent[-1]>recent[-2]>recent[-3]):long=False
  if short:
   recent=closes[-4:]
   if not(recent[-1]<recent[-2]<recent[-3]):short=False
  if not(long or short):return None
  side="LONG" if long else "SHORT"
  if side not in allowed:return None
  score=75
  if (side=="LONG" and price>closes[-2]) or (side=="SHORT" and price<closes[-2]):score+=10
  if (side=="LONG" and change>0) or (side=="SHORT" and change<0):score+=5
  return side,score
 return signal
cache={};original=bt._candles_mexc
def cached(symbol,start,end):
 key=(symbol,start,end)
 if key not in cache:cache[key]=original(symbol,start,end)
 return cache[key]
bt._candles_mexc=cached
results=[];real_time=time.time
try:
 for start,end in WINDOWS:
  time.time=lambda:epoch(end)
  for side in ("LONG","SHORT"):
   bt._signal=candidate_signal({side})
   for symbol in SYMBOLS:
    try:
     r=bt.run_backtest("mexc",symbol,30)
     results.append({"window_start_utc":start,"window_end_utc":end,"side_filter":side,**r})
    except Exception as e:results.append({"window_start_utc":start,"window_end_utc":end,"side_filter":side,"symbol":symbol,"ok":False,"error":str(e)})
finally:
 time.time=real_time;bt._candles_mexc=original
with open("direction-diagnostics-results.json","w",encoding="utf-8") as f:json.dump(results,f,ensure_ascii=False,indent=2)
summary={}
for side in ("LONG","SHORT"):
 rows=[x for x in results if x.get("side_filter")==side and x.get("ok")]
 summary[side]={"successful_tests":len(rows),"positive_tests":sum(x["net_return_pct"]>0 for x in rows),"avg_net_return_pct":round(sum(x["net_return_pct"] for x in rows)/len(rows),3) if rows else None,"avg_max_drawdown_pct":round(sum(x["max_drawdown_pct"] for x in rows)/len(rows),3) if rows else None,"total_closed_trades":sum(x["closed_trades"] for x in rows)}
print(json.dumps({"planned_tests":len(WINDOWS)*len(SYMBOLS)*2,"successful_tests":sum(bool(x.get("ok")) for x in results),"summary":summary},ensure_ascii=False))
if not any(x.get("ok") for x in results):raise SystemExit("No successful tests")
