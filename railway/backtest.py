#!/usr/bin/env python3
"""Read-only historical signal backtest for XTRA TRADE PRO; reports compounded returns, closed trades and diagnostics."""
import json, math, time, urllib.parse, urllib.request
from datetime import datetime, timezone

INTERVAL_SECONDS = 900
MAX_DAYS = 30
MAX_CANDLES = MAX_DAYS * 24 * 4
STOP_PCT = 0.003
TARGET1_PCT = 0.003
TARGET2_PCT = 0.006

def _get(url):
    req=urllib.request.Request(url, headers={"User-Agent":"XTRA-TRADE-PRO-backtest/1.0","Accept":"application/json"})
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.loads(response.read().decode())

def _ema(values, period):
    if len(values)<period: return None
    k=2/(period+1); value=sum(values[:period])/period
    for item in values[period:]: value=item*k+value*(1-k)
    return value

def _rsi(values, period=14):
    if len(values)<=period: return None
    changes=[b-a for a,b in zip(values[-period-1:-1],values[-period:])]
    gains=sum(max(x,0) for x in changes)/period
    losses=sum(max(-x,0) for x in changes)/period
    if losses==0: return 100.0
    return 100-(100/(1+gains/losses))

def _macd(values):
    a=_ema(values,12); b=_ema(values,26)
    return None if a is None or b is None else a-b

def _signal(closes, price, change):
    if len(closes)<55: return None
    e20=_ema(closes,20); e50=_ema(closes,50); rv=_rsi(closes); mv=_macd(closes)
    score=0
    if e20>e50 and price>e20: score+=35
    elif e20<e50 and price<e20: score-=35
    if rv is not None:
        if 52<=rv<=70: score+=20
        elif 30<=rv<=48: score-=20
        elif rv>75: score-=10
        elif rv<25: score+=10
    if mv is not None:
        if mv>0: score+=20
        elif mv<0: score-=20
    if price>closes[-2]: score+=10
    elif price<closes[-2]: score-=10
    if change>0: score+=10
    elif change<0: score-=10
    if score>=35: return ("LONG",abs(score))
    if score<=-35: return ("SHORT",abs(score))
    return None

def _candles_mexc(symbol, start, end):
    output=[]
    cursor=start
    while cursor<end:
        chunk_end=min(end,cursor+1000*INTERVAL_SECONDS)
        query=urllib.parse.urlencode({"interval":"Min15","start":cursor,"end":chunk_end})
        payload=_get("https://contract.mexc.com/api/v1/contract/kline/"+urllib.parse.quote(symbol,safe="_")+"?"+query)
        data=payload.get("data") or {}
        times=data.get("time") or []
        fields=[data.get(k) or [] for k in ("open","high","low","close")]
        for row in zip(times,*fields):
            try:
                ts=int(row[0]); vals=[float(x) for x in row[1:]]
                if len(vals)==4 and all(math.isfinite(x) and x>0 for x in vals):
                    output.append((ts,*vals))
            except (TypeError,ValueError): pass
        cursor=chunk_end
        if len(times)<2: break
        time.sleep(0.12)
    return output

def _candles_binance(symbol, start_ms, end_ms):
    output=[]; cursor=start_ms
    while cursor<end_ms:
        query=urllib.parse.urlencode({"symbol":symbol.replace("_",""),"interval":"15m","startTime":cursor,"endTime":end_ms*1000,"limit":1000})
        rows=_get("https://fapi.binance.com/fapi/v1/klines?"+query)
        if not isinstance(rows,list) or not rows: break
        for row in rows:
            try:
                vals=[float(row[i]) for i in (1,2,3,4)]
                if all(math.isfinite(x) and x>0 for x in vals):
                    output.append((int(row[0]//1000),*vals))
            except (TypeError,ValueError,IndexError): pass
        cursor=int(rows[-1][0]//1000)+INTERVAL_SECONDS
        if len(rows)<1000: break
        time.sleep(0.12)
    return output

def run_backtest(exchange, symbol, days=30, fee_rate=0.0005, slippage_rate=0.0002):
    exchange=str(exchange).lower()
    symbol=str(symbol).upper().strip()
    if exchange not in ("mexc","binance"): raise ValueError("EXCHANGE_MUST_BE_MEXC_OR_BINANCE")
    if not symbol or len(symbol)>40 or not symbol.replace("_","").isalnum(): raise ValueError("INVALID_SYMBOL")
    days=max(1,min(MAX_DAYS,int(days)))
    if not (0<=fee_rate<=0.01 and 0<=slippage_rate<=0.01): raise ValueError("INVALID_COST_ASSUMPTIONS")
    end=int(time.time()); start=end-days*86400
    candles=_candles_mexc(symbol,start,end) if exchange=="mexc" else _candles_binance(symbol,start,end)
    candles=sorted({x[0]:x for x in candles}.values(),key=lambda x:x[0])
    if len(candles)<100: raise RuntimeError("INSUFFICIENT_HISTORICAL_CANDLES:"+str(len(candles)))
    trades=[]
    # One position at a time. Signals during an open trade are ignored.
    # Signal uses only closed candles; entry is the next candle open.
    i=55
    while i < len(candles)-2:
        history=candles[:i+1]
        closes=[x[4] for x in history]
        previous=history[-2][4]
        price=history[-1][4]
        change=(price/previous-1)*100 if previous else 0
        signal=_signal(closes,price,change)
        if not signal:
            i += 1
            continue
        side,score=signal
        entry_index=i+1
        entry_raw=candles[entry_index][1]
        entry=entry_raw*(1+slippage_rate if side=="LONG" else 1-slippage_rate)
        stop=entry*(1-STOP_PCT if side=="LONG" else 1+STOP_PCT)
        t1=entry*(1+TARGET1_PCT if side=="LONG" else 1-TARGET1_PCT)
        t2=entry*(1+TARGET2_PCT if side=="LONG" else 1-TARGET2_PCT)
        outcome="OPEN_AT_END"; exit_price=candles[-1][4]; exit_index=len(candles)-1
        for j in range(entry_index,len(candles)):
            _,o,h,l,candle_close=candles[j]
            stop_hit=(l<=stop if side=="LONG" else h>=stop)
            first_hit=(h>=t1 if side=="LONG" else l<=t1)
            second_hit=(h>=t2 if side=="LONG" else l<=t2)
            # If stop and a target occur in one candle, assume stop first.
            if stop_hit:
                outcome="STOP"; exit_price=stop; exit_index=j; break
            if second_hit:
                outcome="TARGET2"; exit_price=t2; exit_index=j; break
            if first_hit:
                outcome="TARGET1_ONLY"; exit_price=t1; exit_index=j; break
        direction=1 if side=="LONG" else -1
        gross=(exit_price/entry-1)*direction
        net=gross-2*fee_rate-2*slippage_rate
        trades.append({"side":side,"score":score,"entry_time":candles[entry_index][0],"exit_time":candles[exit_index][0],
                       "outcome":outcome,"gross_return_pct":round(gross*100,4),"net_return_pct":round(net*100,4)})
        # No overlapping trades: resume signal search only after this trade exits.
        if outcome=="OPEN_AT_END":
            break
        i=max(i+1,exit_index)
    closed=[x for x in trades if x["outcome"]!="OPEN_AT_END"]
    wins=sum(1 for x in closed if x["net_return_pct"]>0)
    losses=sum(1 for x in closed if x["net_return_pct"]<=0)
    gross_total=sum(x["gross_return_pct"] for x in closed)
    avg_win=sum(x["net_return_pct"] for x in closed if x["net_return_pct"]>0)/wins if wins else None
    avg_loss=sum(x["net_return_pct"] for x in closed if x["net_return_pct"]<=0)/losses if losses else None
    gross_profit=sum(x["net_return_pct"] for x in closed if x["net_return_pct"]>0)
    gross_loss=abs(sum(x["net_return_pct"] for x in closed if x["net_return_pct"]<=0))
    profit_factor=round(gross_profit/gross_loss,3) if gross_loss else None
    expectancy=sum(x["net_return_pct"] for x in closed)/len(closed) if closed else None
    equity=peak=1.0; max_dd=0.0
    for trade in closed:
        equity *= max(0.0,1.0+trade["net_return_pct"]/100.0)
        peak=max(peak,equity)
        if peak>0: max_dd=max(max_dd,(peak-equity)/peak*100.0)
    total=(equity-1.0)*100.0
    long=[x for x in closed if x["side"]=="LONG"]; short=[x for x in closed if x["side"]=="SHORT"]
    def side_summary(items):
        n=len(items); side_equity=1.0
        for item in items: side_equity *= max(0.0,1.0+item["net_return_pct"]/100.0)
        return {"trades":n,"wins":sum(1 for x in items if x["net_return_pct"]>0),
                "net_return_pct":round((side_equity-1.0)*100.0,3),
                "win_rate_pct":round(100*sum(1 for x in items if x["net_return_pct"]>0)/n,2) if n else None}
    return {"ok":True,"exchange":exchange,"symbol":symbol,"days":days,"interval":"15m",
            "candles":len(candles),"signals":len(trades),"closed_trades":len(closed),
            "wins":wins,"losses":losses,"win_rate_pct":round(100*wins/len(closed),2) if closed else None,
            "net_return_pct":round(total,3),"max_drawdown_pct":round(max_dd,3),
            "gross_sum_pct":round(gross_total,3),
            "expectancy_per_trade_pct":round(expectancy,4) if expectancy is not None else None,
            "average_win_pct":round(avg_win,4) if avg_win is not None else None,
            "average_loss_pct":round(avg_loss,4) if avg_loss is not None else None,
            "profit_factor":profit_factor,
            "estimated_round_trip_cost_pct":round((2*fee_rate+2*slippage_rate)*100,4),
            "long":side_summary(long),"short":side_summary(short),
            "outcomes":{name:sum(1 for x in trades if x["outcome"]==name) for name in ("STOP","TARGET1_ONLY","TARGET2","OPEN_AT_END")},
            "assumptions":{"stop_pct":STOP_PCT*100,"target1_pct":TARGET1_PCT*100,"target2_pct":TARGET2_PCT*100,
                           "fee_per_side_pct":fee_rate*100,"slippage_per_side_pct":slippage_rate*100,
                           "same_candle_rule":"STOP_FIRST","entry":"NEXT_CANDLE_OPEN"},
            "sample_trades":trades[-20:],"orders_enabled":False}
