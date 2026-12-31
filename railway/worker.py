#!/usr/bin/env python3
"""XTRA TRADE PRO worker: scans markets; order execution is fail-closed behind two switches."""
import json, os, threading, time, urllib.request, urllib.parse, math, sqlite3, uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone

PORT=int(os.environ.get("PORT","8080"))
INTERVAL=int(os.environ.get("SCAN_INTERVAL_SECONDS","90"))
SCAN_LIMIT=max(0,min(2000,int(os.environ.get("SCAN_LIMIT","0"))))
LOCK=threading.Lock()
STATE={"ok":True,"worker":"market_scanner","orders_enabled":False,"scanning":False,"scanning_enabled":True,"last_scan":None,"last_error":None,"scan_progress":{"exchange":None,"done":0,"total":0,"failed":0},"exchanges":{}}

def get_json(url, timeout=8):
    req=urllib.request.Request(url,headers={"User-Agent":"XTRA-TRADE-PRO/1.0","Accept":"application/json"})
    with urllib.request.urlopen(req,timeout=timeout) as r: return json.loads(r.read().decode())

def ema(values, period):
    if len(values)<period: return None
    k=2/(period+1); out=sum(values[:period])/period
    for v in values[period:]: out=v*k+out*(1-k)
    return out

def rsi(values, period=14):
    if len(values)<=period: return None
    gains=[]; losses=[]
    for a,b in zip(values[-period-1:-1],values[-period:]):
        d=b-a; gains.append(max(d,0)); losses.append(max(-d,0))
    ag=sum(gains)/period; al=sum(losses)/period
    if al==0: return 100.0
    return 100-(100/(1+ag/al))

def macd(values):
    a=ema(values,12); b=ema(values,26)
    if a is None or b is None:return None
    return a-b

def select_scan_universe(rows, symbol_key, volume_key, limit=SCAN_LIMIT):
    """Sort eligible USDT perpetual tickers; limit=0 means every returned contract."""
    sample=str((rows or [{}])[0].get(symbol_key,"")).upper()
    suffix="_USDT" if "_" in sample else "USDT"
    eligible=[row for row in (rows or []) if str(row.get(symbol_key,"")).upper().endswith(suffix)]
    eligible.sort(key=lambda row:float(row.get(volume_key) or 0),reverse=True)
    return eligible[:limit] if limit>0 else eligible


def signal_from_closes(symbol, closes, price, change, volume):
    if len(closes)<55:return None
    e20=ema(closes,20); e50=ema(closes,50); rv=rsi(closes); mv=macd(closes)
    if rv is None or mv is None:return None
    long_ok=(e20>e50 and price>e20 and mv>0 and 55<=rv<=68)
    short_ok=(e20<e50 and price<e20 and mv<0 and 32<=rv<=45)
    if not (long_ok or short_ok):
        side="NEUTRAL"; score=0
    else:
        side="LONG" if long_ok else "SHORT"; score=75
        if (side=="LONG" and price>closes[-2]) or (side=="SHORT" and price<closes[-2]): score+=10
        if (side=="LONG" and change>0) or (side=="SHORT" and change<0): score+=5
    return {"symbol":symbol,"side":side,"score":score,"price":price,"change24h":change,"rsi":round(rv,2),"ema20":e20,"ema50":e50,"macd":mv,"volume24h":volume}
def set_scan_progress(exchange, done, total, failed):
    with LOCK:
        STATE["scan_progress"]={"exchange":exchange,"done":done,"total":total,"failed":failed}

def scan_mexc():
    set_scan_progress("MEXC",0,0,0)
    # MEXC occasionally returns an empty/incomplete ticker payload during transient
    # upstream responses. Retry instead of treating that as a successful zero-market scan.
    rows=[]
    last_error=None
    for attempt in range(3):
        try:
            raw=get_json("https://api.mexc.com/api/v1/contract/ticker",timeout=15)
            data=raw.get("data") if isinstance(raw,dict) else None
            if isinstance(data,list) and data:
                rows=select_scan_universe(data,"symbol","amount24")
                if rows:
                    break
            last_error="MEXC_TICKER_EMPTY_OR_INVALID"
        except Exception as exc:
            last_error=type(exc).__name__
        if attempt<2:
            print("[scanner] MEXC ticker retry "+str(attempt+1)+"/2 reason="+str(last_error),flush=True)
            time.sleep(1.5*(attempt+1))
    if not rows:
        raise RuntimeError("MEXC_TICKER_UNAVAILABLE_AFTER_RETRIES:"+str(last_error))
    print("[scanner] MEXC ticker list received contracts="+str(len(rows)),flush=True)
    results=[]; failed=0; done=0
    set_scan_progress("MEXC",0,len(rows),0)
    def fetch_signal(t):
        sym=t["symbol"]
        try:
            q=urllib.parse.urlencode({"interval":"Min15"})
            k=get_json("https://api.mexc.com/api/v1/contract/kline/"+urllib.parse.quote(sym,safe="_")+"?"+q,timeout=5)
            d=k.get("data") or {}; closes=[float(x) for x in d.get("close",[])]
            price=float(t.get("lastPrice") or 0); change=float(t.get("riseFallRate") or 0)*100
            sig=signal_from_closes(sym,closes,price,change,float(t.get("amount24") or 0))
            return sig,False
        except Exception:
            return None,True
    workers=max(2,min(12,int(os.environ.get("SCAN_CONCURRENCY","8"))))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures=[pool.submit(fetch_signal,t) for t in rows]
        for future in as_completed(futures):
            sig,had_error=future.result()
            if sig: results.append(sig)
            if had_error: failed+=1
            done+=1
            set_scan_progress("MEXC",done,len(rows),failed)
            if done==1 or done%25==0 or done==len(rows):
                print("[scanner] MEXC progress "+str(done)+"/"+str(len(rows))+" failed="+str(failed),flush=True)
    results.sort(key=lambda x:x["score"],reverse=True)
    longs=[x for x in results if x["side"]=="LONG"]; shorts=[x for x in results if x["side"]=="SHORT"]
    update_signal_tracking("mexc",rows,results)
    return {"scanned":len(rows)-failed,"contracts_total":len(rows),"failed":failed,"signals":len(longs)+len(shorts),"longs":longs,"shorts":shorts,"all":results}

def scan_binance():
    set_scan_progress("Binance",0,0,0)
    tickers=get_json("https://fapi.binance.com/fapi/v1/ticker/24hr",timeout=8)
    rows=select_scan_universe(tickers,"symbol","quoteVolume")
    print("[scanner] Binance ticker list received contracts="+str(len(rows)),flush=True)
    results=[]; failed=0; done=0
    set_scan_progress("Binance",0,len(rows),0)
    def fetch_signal(t):
        sym=t["symbol"]
        try:
            params=urllib.parse.urlencode({"symbol":sym,"interval":"15m","limit":100})
            candles=get_json("https://fapi.binance.com/fapi/v1/klines?"+params,timeout=5)
            closes=[float(x[4]) for x in candles]
            sig=signal_from_closes(sym,closes,float(t.get("lastPrice") or 0),float(t.get("priceChangePercent") or 0),float(t.get("quoteVolume") or 0))
            return sig,False
        except Exception:
            return None,True
    workers=max(2,min(12,int(os.environ.get("SCAN_CONCURRENCY","8"))))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures=[pool.submit(fetch_signal,t) for t in rows]
        for future in as_completed(futures):
            sig,had_error=future.result()
            if sig: results.append(sig)
            if had_error: failed+=1
            done+=1
            set_scan_progress("Binance",done,len(rows),failed)
            if done==1 or done%25==0 or done==len(rows):
                print("[scanner] Binance progress "+str(done)+"/"+str(len(rows))+" failed="+str(failed),flush=True)
    results.sort(key=lambda x:x["score"],reverse=True)
    longs=[x for x in results if x["side"]=="LONG"]; shorts=[x for x in results if x["side"]=="SHORT"]
    update_signal_tracking("binance",rows,results)
    return {"scanned":len(rows)-failed,"contracts_total":len(rows),"failed":failed,"signals":len(longs)+len(shorts),"longs":longs,"shorts":shorts,"all":results}

def update_signal_tracking(exchange, ticker_rows, signals):
    """Persist signal lifecycles and evaluate every tracked symbol against each fresh ticker scan."""
    now=datetime.now(timezone.utc).isoformat()
    prices={}
    for row in ticker_rows or []:
        symbol=str(row.get("symbol") or "").upper()
        raw=row.get("lastPrice") if exchange=="mexc" else row.get("lastPrice")
        try:
            price=float(raw or 0)
            if symbol and price>0 and math.isfinite(price): prices[symbol]=price
        except (TypeError,ValueError):
            continue
    with DB_LOCK, db_connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS signal_tracking(
            id INTEGER PRIMARY KEY AUTOINCREMENT, exchange TEXT NOT NULL,
            symbol TEXT NOT NULL, side TEXT NOT NULL, score REAL NOT NULL DEFAULT 0,
            entry REAL NOT NULL, last_price REAL NOT NULL, stop REAL NOT NULL,
            target1 REAL NOT NULL, target2 REAL NOT NULL, status TEXT NOT NULL,
            first_seen TEXT NOT NULL, last_seen TEXT NOT NULL)""")
        rows=con.execute("SELECT * FROM signal_tracking WHERE exchange=? AND status IN ('TAKİPTE','HEDEF 1')",(exchange,)).fetchall()
        for item in rows:
            price=prices.get(item["symbol"])
            if price is None: continue
            long=item["side"]=="LONG"
            stop_hit=price<=item["stop"] if long else price>=item["stop"]
            t2_hit=price>=item["target2"] if long else price<=item["target2"]
            t1_hit=price>=item["target1"] if long else price<=item["target1"]
            status=item["status"]
            if stop_hit and t2_hit: status="SEVİYE ATLADI"
            elif stop_hit: status="STOP"
            elif t2_hit: status="HEDEF 2"
            elif t1_hit: status="HEDEF 1"
            con.execute("UPDATE signal_tracking SET last_price=?,last_seen=?,status=? WHERE id=?",
                        (price,now,status,item["id"]))
        for sig in signals or []:
            if not isinstance(sig,dict) or sig.get("side") not in ("LONG","SHORT"): continue
            symbol=str(sig.get("symbol") or "").upper()
            try: entry=float(prices.get(symbol) or sig.get("price") or 0)
            except (TypeError,ValueError): continue
            if not symbol or entry<=0 or not math.isfinite(entry): continue
            exists=con.execute("SELECT id FROM signal_tracking WHERE exchange=? AND symbol=? AND side=? AND status IN ('TAKİPTE','HEDEF 1') LIMIT 1",
                               (exchange,symbol,sig["side"])).fetchone()
            if exists: continue
            risk=entry*0.003
            long=sig["side"]=="LONG"
            stop=entry-risk if long else entry+risk
            target1=entry+risk if long else entry-risk
            target2=entry+2*risk if long else entry-2*risk
            con.execute("""INSERT INTO signal_tracking
                (exchange,symbol,side,score,entry,last_price,stop,target1,target2,status,first_seen,last_seen)
                VALUES(?,?,?,?,?,?,?,?,?,'TAKİPTE',?,?)""",
                (exchange,symbol,sig["side"],float(sig.get("score") or 0),entry,entry,stop,target1,target2,now,now))
        # Bound storage while retaining the latest 1,000 signal histories.
        con.execute("DELETE FROM signal_tracking WHERE id NOT IN (SELECT id FROM signal_tracking ORDER BY id DESC LIMIT 1000)")

def list_signal_tracking(limit=100):
    with DB_LOCK, db_connect() as con:
        try:
            rows=con.execute("SELECT * FROM signal_tracking ORDER BY last_seen DESC,id DESC LIMIT ?",
                             (max(1,min(300,int(limit))),)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(x) for x in rows]


def set_scanning_enabled(enabled):
    """Pause/resume new market scans only; never touches exchange positions or TP/SL."""
    with LOCK:
        STATE["scanning_enabled"]=bool(enabled)
        if not enabled:
            STATE["scanning"]=False
        return {"ok":True,"scanning_enabled":STATE["scanning_enabled"],
                "positions_untouched":True,"tpsl_untouched":True}



def manual_position_tpsl_preview(position_id):
    """Preview signal-derived protection for one exact manual MEXC position; read-only."""
    pid=str(position_id or "").strip()
    if not pid.isdigit() or int(pid)<=0: return {"ok":False,"error":"INVALID_POSITION_ID"}
    positions=active_open_positions(mexc_open_position_rows())
    matches=[p for p in positions if str(p.get("positionId") or "")==pid]
    if len(matches)!=1: return {"ok":False,"error":"POSITION_NOT_FOUND_OR_AMBIGUOUS"}
    p=matches[0]; symbol=str(p.get("symbol") or "").upper()
    ptype=int(p.get("positionType") or 0)
    side="LONG" if ptype==1 else "SHORT" if ptype==2 else ""
    if not side: return {"ok":False,"error":"POSITION_SIDE_INVALID"}
    signals=[x for x in list_signal_tracking(300)
             if str(x.get("exchange") or "").lower()=="mexc"
             and str(x.get("symbol") or "").upper()==symbol
             and str(x.get("side") or "").upper()==side
             and str(x.get("status") or "") in ("TAKİPTE","HEDEF 1")]
    if not signals: return {"ok":False,"error":"MATCHING_ACTIVE_SIGNAL_NOT_FOUND"}
    signal=max(signals,key=lambda x:(str(x.get("last_seen") or ""),int(x.get("id") or 0)))
    try:
        seen=datetime.fromisoformat(str(signal.get("last_seen")).replace("Z","+00:00"))
        if seen.tzinfo is None: seen=seen.replace(tzinfo=timezone.utc)
        age=(datetime.now(timezone.utc)-seen.astimezone(timezone.utc)).total_seconds()
        entry=float(p.get("holdAvgPrice") or p.get("openAvgPrice") or 0)
        volume=float(p.get("holdVol") or 0)
        sl=float(signal.get("stop") or 0); tp=float(signal.get("target2") or signal.get("target1") or 0)
    except (TypeError,ValueError): return {"ok":False,"error":"POSITION_OR_SIGNAL_DATA_INVALID"}
    if age<0 or age>600: return {"ok":False,"error":"MATCHING_SIGNAL_STALE","signal_age_seconds":int(age)}
    if entry<=0 or volume<=0 or sl<=0 or tp<=0: return {"ok":False,"error":"POSITION_OR_SIGNAL_DATA_INVALID"}
    if (side=="LONG" and not sl<entry<tp) or (side=="SHORT" and not tp<entry<sl):
        return {"ok":False,"error":"SIGNAL_TPSL_DIRECTION_INVALID"}
    stops=mexc_private_get("/api/v1/private/stoporder/open_orders",{"symbol":symbol}) or []
    assessment=assess_position_tpsl(p,stops)
    if assessment.get("active_tpsl_orders",0):
        if assessment.get("verified") and abs(float(assessment.get("stop_loss") or 0)-sl)<1e-10 and abs(float(assessment.get("take_profit") or 0)-tp)<1e-10:
            return {"ok":True,"already_protected":True,"position_id":pid,"symbol":symbol,"side":side,"stop_loss":sl,"take_profit":tp}
        return {"ok":False,"error":"EXISTING_TPSL_REQUIRES_MANUAL_REVIEW"}
    return {"ok":True,"already_protected":False,"position_id":pid,"symbol":symbol,"side":side,
            "quantity":volume,"entry_price":entry,"stop_loss":sl,"take_profit":tp,
            "signal_id":signal.get("id"),"signal_last_seen":signal.get("last_seen"),
            "signal_age_seconds":int(age),"requires_explicit_confirmation":True}


def apply_manual_position_tpsl(position_id):
    """Apply TP/SL only to one freshly revalidated position after explicit user confirmation."""
    if os.environ.get("XTRA_MANUAL_TPSL_ENABLED","").strip()!="1":
        return {"ok":False,"error":"MANUAL_TPSL_FEATURE_DISABLED","order_sent":False}
    preview=manual_position_tpsl_preview(position_id)
    if not preview.get("ok") or preview.get("already_protected"): return preview
    # Re-read immediately before write; preview validates the exact ID, side, symbol and full live volume.
    import live_execution
    position_id=str(preview["position_id"])
    fresh=[p for p in active_open_positions(mexc_open_position_rows()) if str(p.get("positionId") or "")==position_id]
    if len(fresh)!=1: return {"ok":False,"error":"POSITION_CHANGED_BEFORE_CONFIRMATION","order_sent":False}
    p=fresh[0]
    if str(p.get("symbol") or "").upper()!=preview["symbol"] or (("LONG" if int(p.get("positionType") or 0)==1 else "SHORT" if int(p.get("positionType") or 0)==2 else "")!=preview["side"]) or abs(float(p.get("holdVol") or 0)-float(preview["quantity"]))>1e-9:
        return {"ok":False,"error":"POSITION_CHANGED_BEFORE_CONFIRMATION","order_sent":False}
    result=live_execution.place_position_tpsl(p["positionId"],p["holdVol"],preview["stop_loss"],preview["take_profit"])
    verified=verify_position_tpsl(p,preview["stop_loss"],preview["take_profit"])
    return {"ok":bool(verified.get("verified")),"order_sent":True,"verified":bool(verified.get("verified")),
            "position_id":position_id,"symbol":preview["symbol"],"side":preview["side"],
            "stop_loss":preview["stop_loss"],"take_profit":preview["take_profit"],
            "verification":verified,"exchange_result":result if verified.get("verified") else None}

def monitor_mexc_positions_cloud():
    """Read-only cloud monitor: detect live MEXC positions without verified position-level TP/SL."""
    if not os.environ.get("MEXC_ACCESS_KEY") or not os.environ.get("MEXC_SECRET_KEY"):
        return {"checked":0,"alerts":0,"status":"MEXC_API_KEYS_MISSING"}
    try:
        positions=bot_owned_open_positions(mexc_private_get("/api/v1/private/position/open_positions") or [])
        stops=mexc_private_get("/api/v1/private/stoporder/open_orders") or []
    except Exception as exc:
        print("[position-monitor] read failed: "+str(exc)[:120],flush=True)
        return {"checked":0,"alerts":0,"status":"READ_FAILED"}
    alerts=0
    now=datetime.now(timezone.utc).isoformat()
    for position in positions:
        assessment=assess_position_tpsl(position,stops)
        if assessment.get("verified"): continue
        pid=str(position.get("positionId") or "")
        symbol=str(position.get("symbol") or "").upper()
        try: volume=float(position.get("holdVol") or 0)
        except (TypeError,ValueError): volume=0
        if not pid or not symbol.endswith("_USDT") or volume<=0: continue
        with DB_LOCK, db_connect() as con:
            existing=con.execute("SELECT id FROM emergency_incidents WHERE position_id=? AND status='OPEN' LIMIT 1",(pid,)).fetchone()
            if existing: continue
            con.execute("INSERT INTO emergency_incidents(id,intent_id,symbol,position_id,volume,reason,status,created_at) VALUES(?,?,?,?,?,?,'OPEN',?)",
                (str(uuid.uuid4()),"cloud-monitor",symbol,pid,volume,"CLOUD_MONITOR_"+str(assessment.get("status") or "TP_SL_NOT_VERIFIED"),now))
        disable_live_orders("UNPROTECTED_POSITION:"+symbol+":"+pid)
        alerts+=1
        print("[position-monitor] ALERT "+symbol+" position="+pid+" status="+str(assessment.get("status")),flush=True)
    return {"checked":len(positions),"alerts":alerts,"status":"OK"}


def auto_execute_mexc_signals(scan_result):
    """Automatic signal execution is intentionally disabled; execution requires an explicit user-confirmed app request."""
    return {"enabled":False,"submitted":0,"reason":"MANUAL_USER_CONFIRMATION_REQUIRED"}
    if not isinstance(scan_result,dict):
        return {"enabled":False,"submitted":0,"reason":"INVALID_SCAN_RESULT"}
    margin=float(os.environ.get("XTRA_AUTO_MARGIN_USDT","25"))
    if not (0 < margin <= MAX_MARGIN_USDT):
        disable_live_orders("AUTO_MARGIN_OUT_OF_RANGE")
        return {"enabled":False,"submitted":0,"reason":"AUTO_MARGIN_OUT_OF_RANGE"}
    submitted=[]; skipped=[]
    for sig in (scan_result.get("longs",[]) + scan_result.get("shorts",[])):
        if not isinstance(sig,dict) or int(sig.get("score") or 0)<85: continue
        symbol=str(sig.get("symbol") or "").upper(); side=str(sig.get("side") or "").upper()
        try: entry=float(sig.get("price") or 0)
        except (TypeError,ValueError): continue
        if not symbol.endswith("_USDT") or entry<=0 or side not in ("LONG","SHORT"): continue
        stop=entry*(0.997 if side=="LONG" else 1.003)
        target=entry*(1.006 if side=="LONG" else 0.994)
        bucket=datetime.now(timezone.utc).strftime("%Y%m%d%H")
        idem="auto:mexc:"+symbol+":"+side+":"+bucket
        try:
            check=trade_preflight({"symbol":symbol,"side":side,"margin":margin,"leverage":MAX_LEVERAGE,"stop_loss":stop,"take_profit":target})
            if not check.get("ok"):
                skipped.append({"symbol":symbol,"reason":check.get("error","PREFLIGHT_FAILED")}); continue
            intent,created=create_trade_intent(symbol,side,idem,margin,MAX_LEVERAGE,stop,target)
            if intent.get("status")=="AWAITING_CONFIRMATION": intent=transition_trade_intent(intent["id"],"PREFLIGHTED")
            result=execute_preflighted_trade_intent(intent["id"])
            submitted.append({"symbol":symbol,"side":side,"status":result.get("status"),"order_sent":bool(result.get("order_sent"))})
            if result.get("status") in ("UNPROTECTED_POSITION","PARTIAL_ORDER_CANCEL_HANDLER_MISSING","PARTIAL_ORDER_CANCEL_NOT_VERIFIED","PARTIAL_ORDER_CANCEL_ERROR"):
                disable_live_orders("AUTO_EXECUTION_PROTECTION_OR_PARTIAL_FILL_FAILURE"); break
        except Exception as exc:
            skipped.append({"symbol":symbol,"reason":str(exc)[:100]})
    return {"enabled":True,"submitted":sum(1 for x in submitted if x["order_sent"]),"results":submitted[:20],"skipped":skipped[:20]}

def scan_loop():
    while True:
        with LOCK:
            enabled=STATE.get("scanning_enabled",True)
            if not enabled:
                STATE["scanning"]=False
        if not enabled:
            time.sleep(max(5,min(30,INTERVAL)))
            continue
        with LOCK:
            STATE["scanning"]=True
            STATE["scan_started_at"]=datetime.now(timezone.utc).isoformat()
            STATE["last_error"]=None
        print("[scanner] cycle started",flush=True)
        errors=[]
        for name,fn in (("mexc",scan_mexc),("binance",scan_binance)):
            try:
                print("[scanner] "+name+" started",flush=True)
                result=fn()
                with LOCK: STATE["exchanges"][name]=result
                # Scanning only: never submit live orders from background signal discovery.
                print("[scanner] "+name+" complete scanned="+str(result.get("scanned",0))+" total="+str(result.get("contracts_total",0))+" failed="+str(result.get("failed",0))+" signals="+str(result.get("signals",0)),flush=True)
            except Exception as e:
                message=name+": "+str(e)[:180]
                errors.append(message)
                with LOCK:
                    STATE["last_error"]="; ".join(errors)
                    STATE["scan_progress"]={"exchange":name.upper(),"done":0,"total":0,"failed":1}
                print("[scanner] "+message,flush=True)
        try:
            monitor_result=monitor_mexc_positions_cloud()
            STATE["position_monitor"]=monitor_result
            print("[position-monitor] checked="+str(monitor_result.get("checked",0))+" alerts="+str(monitor_result.get("alerts",0))+" status="+str(monitor_result.get("status")),flush=True)
        except Exception as exc:
            STATE["position_monitor"]={"checked":0,"alerts":0,"status":"ERROR"}
            print("[position-monitor] error: "+str(exc)[:160],flush=True)
        with LOCK:
            STATE["last_scan"]=datetime.now(timezone.utc).isoformat()
            STATE["last_error"]="; ".join(errors) if errors else None
            STATE["scanning"]=False
            STATE["scan_progress"]={"exchange":None,"done":0,"total":0,"failed":0}
        print("[scanner] cycle complete errors="+str(len(errors)),flush=True)
        time.sleep(max(30,INTERVAL))

import hmac, hashlib
from urllib.parse import urlencode

def app_authorized(headers):
    expected=os.environ.get("XTRA_APP_TOKEN","").strip()
    supplied=str(headers.get("X-XTRA-Token","")).strip()
    return bool(expected and supplied and hmac.compare_digest(expected,supplied))
def mexc_private_get(path, params=None):
    key=os.environ.get("MEXC_ACCESS_KEY","").strip()
    secret=os.environ.get("MEXC_SECRET_KEY","").strip()
    if not key or not secret: raise RuntimeError("MEXC_API_KEYS_MISSING")
    params=params or {}
    query=urlencode(sorted((k,str(v)) for k,v in params.items() if v is not None))
    ts=str(int(time.time()*1000))
    sig=hmac.new(secret.encode(),(key+ts+query).encode(),hashlib.sha256).hexdigest()
    url="https://api.mexc.com"+path+(("?"+query) if query else "")
    req=urllib.request.Request(url,headers={"ApiKey":key,"Request-Time":ts,"Signature":sig,"Recv-Window":"10000","User-Agent":"XTRA-TRADE-PRO/1.0","Accept":"application/json"})
    with urllib.request.urlopen(req,timeout=12) as r: data=json.loads(r.read().decode())
    if not data.get("success"): raise RuntimeError("MEXC_API_REJECTED_"+str(data.get("code","unknown")))
    return data.get("data")


def mexc_private_post(path, payload):
    """Signed MEXC Futures JSON POST. Caller must enforce the live-order kill switch.

    MEXC signs the exact compact JSON body for POST requests; never reuse the GET
    query-string signature. This transport is deliberately not wired to an HTTP
    route or background scanner until execution tests and explicit live approval.
    """
    key=os.environ.get("MEXC_ACCESS_KEY","").strip()
    secret=os.environ.get("MEXC_SECRET_KEY","").strip()
    if not key or not secret:
        raise RuntimeError("MEXC_API_KEYS_MISSING")
    if not isinstance(payload,dict) or not path.startswith("/api/v1/private/"):
        raise ValueError("INVALID_PRIVATE_POST_REQUEST")
    body=json.dumps(payload,separators=(",",":"),ensure_ascii=False,allow_nan=False)
    ts=str(int(time.time()*1000))
    signature=hmac.new(secret.encode(),(key+ts+body).encode(),hashlib.sha256).hexdigest()
    req=urllib.request.Request(
        "https://api.mexc.com"+path,
        data=body.encode("utf-8"),
        headers={"ApiKey":key,"Request-Time":ts,"Signature":signature,
                 "Recv-Window":"10000","Content-Type":"application/json",
                 "User-Agent":"XTRA-TRADE-PRO/1.0","Accept":"application/json"},
        method="POST")
    with urllib.request.urlopen(req,timeout=12) as response:
        result=json.loads(response.read().decode("utf-8"))
    if not isinstance(result,dict) or not result.get("success"):
        code=result.get("code","unknown") if isinstance(result,dict) else "invalid_response"
        raise RuntimeError("MEXC_API_REJECTED_"+str(code))
    return result.get("data")

def mexc_contract_sizing(symbol, margin_usdt=25, leverage=10):
    """Read-only contract validation and conservative market-order volume estimate."""
    from decimal import Decimal, ROUND_DOWN
    # Futures metadata uses the dedicated contract API host.
    meta=get_json("https://contract.mexc.com/api/v1/contract/detail/country?"+urlencode({"symbol":symbol}))
    if not meta.get("success"): raise RuntimeError("MEXC_CONTRACT_METADATA_FAILED")
    item=meta.get("data")
    if isinstance(item,list): item=next((x for x in item if x.get("symbol")==symbol),None)
    if not isinstance(item,dict) or item.get("symbol")!=symbol: raise RuntimeError("MEXC_CONTRACT_NOT_FOUND")
    if int(item.get("futureType",0))!=1 or str(item.get("quoteCoin","")).upper()!="USDT" or str(item.get("settleCoin","")).upper()!="USDT":
        raise RuntimeError("CONTRACT_NOT_USDT_PERPETUAL")
    if int(item.get("state",0))!=0: raise RuntimeError("CONTRACT_NOT_ACTIVE")
    if item.get("apiAllowed") is False: raise RuntimeError("CONTRACT_API_TRADING_NOT_ALLOWED")
    if int(item.get("positionOpenType",0)) not in (2,3): raise RuntimeError("CROSS_MARGIN_NOT_SUPPORTED")
    max_lev=int(item.get("countryConfigContractMaxLeverage") or item.get("maxLeverage") or 0)
    if max_lev<leverage or int(item.get("minLeverage",1))>leverage: raise RuntimeError("LEVERAGE_NOT_SUPPORTED")
    contract_size=Decimal(str(item.get("contractSize") or "0"))
    vol_unit=Decimal(str(item.get("volUnit") or "0"))
    min_vol=Decimal(str(item.get("minVol") or "0"))
    max_vol=Decimal(str(item.get("maxVol") or "0"))
    if min(contract_size,vol_unit,min_vol,max_vol)<=0: raise RuntimeError("INVALID_CONTRACT_PRECISION")
    tick=get_json("https://contract.mexc.com/api/v1/contract/ticker?"+urlencode({"symbol":symbol}))
    td=tick.get("data")
    if isinstance(td,list): td=next((x for x in td if x.get("symbol")==symbol),None)
    if not isinstance(td,dict): raise RuntimeError("MEXC_TICKER_UNAVAILABLE")
    price=Decimal(str(td.get("fairPrice") or td.get("lastPrice") or "0"))
    if price<=0: raise RuntimeError("INVALID_MARKET_PRICE")
    target_notional=Decimal(str(margin_usdt))*Decimal(str(leverage))
    raw_vol=target_notional/(price*contract_size)
    vol=(raw_vol/vol_unit).to_integral_value(rounding=ROUND_DOWN)*vol_unit
    if vol<min_vol: raise RuntimeError("MINIMUM_CONTRACT_SIZE_EXCEEDS_25_USDT_MARGIN")
    if vol>max_vol: raise RuntimeError("MAXIMUM_CONTRACT_SIZE_EXCEEDED")
    estimated_notional=vol*contract_size*price
    estimated_margin=estimated_notional/Decimal(str(leverage))
    if estimated_margin>Decimal(str(margin_usdt))*Decimal("1.01"):
        raise RuntimeError("ROUNDED_SIZE_EXCEEDS_MARGIN_CAP")
    return {"contract_size":str(contract_size),"price":str(price),"volume":str(vol),
            "vol_unit":str(vol_unit),"min_volume":str(min_vol),"max_volume":str(max_vol),
            "estimated_notional_usdt":float(estimated_notional),
            "estimated_margin_usdt":float(estimated_margin),
            "price_scale":int(item.get("priceScale",0)),"vol_scale":int(item.get("volScale",0)),
            "max_leverage":max_lev,"contract_state":int(item.get("state",0))}

# Durable order-intent journal. It records intent only; it never submits orders.
DATA_DIR=os.environ.get("XTRA_DATA_DIR","/data")
DB_PATH=os.path.join(DATA_DIR,"xtra_trades.sqlite3")
DB_LOCK=threading.RLock()
MAX_MARGIN_USDT=50.0
MAX_LEVERAGE=10
MAX_OPEN_POSITIONS=5
MAX_DAILY_LOSS_USDT=30.0

def configured_position_mode():
    """Require an explicitly verified account mode; never assume Hedge Mode."""
    raw=str(os.environ.get("MEXC_POSITION_MODE","")).strip()
    if raw not in ("1","2"):
        raise RuntimeError("MEXC_POSITION_MODE_NOT_CONFIGURED")
    return int(raw)

def db_connect():
    os.makedirs(DATA_DIR,exist_ok=True)
    con=sqlite3.connect(DB_PATH,timeout=10)
    con.row_factory=sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=FULL")
    return con

def init_trade_db():
    with DB_LOCK, db_connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS trade_intents(
            id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
            symbol TEXT NOT NULL, side TEXT NOT NULL,
            margin_usdt REAL NOT NULL CHECK(margin_usdt>0 AND margin_usdt<=50),
            leverage INTEGER NOT NULL CHECK(leverage=10),
            status TEXT NOT NULL CHECK(status IN
              ('PREFLIGHTED','AWAITING_CONFIRMATION','SUBMITTING','FILLED','PROTECTED','FAILED','CANCELLED')),
            external_oid TEXT UNIQUE, order_id TEXT, position_id TEXT,
            entry_price REAL, stop_loss REAL, take_profit REAL,
            error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        # Migrate databases created by the old fixed-25-USDT schema.
        schema_row=con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='trade_intents'").fetchone()
        schema_sql=(schema_row["sql"] or "") if schema_row else ""
        if "CHECK(margin_usdt=25)" in schema_sql.replace(" ",""):
            con.execute("ALTER TABLE trade_intents RENAME TO trade_intents_legacy")
            con.execute("""CREATE TABLE trade_intents(
                id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
                symbol TEXT NOT NULL, side TEXT NOT NULL,
                margin_usdt REAL NOT NULL CHECK(margin_usdt>0 AND margin_usdt<=50),
                leverage INTEGER NOT NULL CHECK(leverage=10),
                status TEXT NOT NULL CHECK(status IN
                  ('PREFLIGHTED','AWAITING_CONFIRMATION','SUBMITTING','FILLED','PROTECTED','FAILED','CANCELLED')),
                external_oid TEXT UNIQUE, order_id TEXT, position_id TEXT,
                entry_price REAL, stop_loss REAL, take_profit REAL,
                error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
            con.execute("""INSERT INTO trade_intents
                (id,idempotency_key,symbol,side,margin_usdt,leverage,status,external_oid,order_id,position_id,entry_price,stop_loss,take_profit,error_code,created_at,updated_at)
                SELECT id,idempotency_key,symbol,side,margin_usdt,leverage,status,external_oid,order_id,position_id,entry_price,stop_loss,take_profit,error_code,created_at,updated_at
                FROM trade_intents_legacy""")
            con.execute("DROP TABLE trade_intents_legacy")
        con.execute("""CREATE TABLE IF NOT EXISTS system_controls(
            key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        con.execute("INSERT OR IGNORE INTO system_controls(key,value,updated_at) VALUES('live_orders_enabled','0',?)",
                    (datetime.now(timezone.utc).isoformat(),))
        con.execute("""CREATE TABLE IF NOT EXISTS bot_daily_pnl(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trade_intent_id TEXT NOT NULL UNIQUE,
            pnl_usdt REAL NOT NULL,
            trade_day_utc TEXT NOT NULL,
            created_at TEXT NOT NULL)""")
        con.execute("INSERT OR IGNORE INTO system_controls(key,value,updated_at) VALUES('daily_loss_limit_usdt','30',?)",
                    (datetime.now(timezone.utc).isoformat(),))
        con.execute("""CREATE TABLE IF NOT EXISTS emergency_incidents(
            id TEXT PRIMARY KEY, intent_id TEXT NOT NULL, symbol TEXT NOT NULL,
            position_id TEXT NOT NULL, volume REAL NOT NULL, reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN', created_at TEXT NOT NULL)""")

def bot_daily_loss_status():
    """Daily realized/unrealized PnL for bot-owned position IDs only; manual positions excluded."""
    from zoneinfo import ZoneInfo
    local_now=datetime.now(ZoneInfo("Europe/Istanbul"))
    day=local_now.date().isoformat()
    utc_start=local_now.replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc)
    start_ms=int(utc_start.timestamp()*1000)
    end_ms=int(datetime.now(timezone.utc).timestamp()*1000)
    realized=0.0
    unrealized=0.0
    synced=0
    with DB_LOCK, db_connect() as con:
        intents=con.execute("SELECT id,position_id,status,symbol FROM trade_intents WHERE position_id IS NOT NULL AND position_id!='' AND status IN ('FILLED','PROTECTED')").fetchall()
        known={str(x["position_id"]):dict(x) for x in intents}
        if len(known) != len(intents):
            return {"ok":False,"error":"BOT_POSITION_ID_COLLISION","daily_loss_limit_usdt":MAX_DAILY_LOSS_USDT,
                    "halt_new_entries":True,"source":"bot_position_ids_only"}
    if known:
        try:
            history_rows=[]
            page_num=1
            total_pages=1
            while page_num<=total_pages:
                history=mexc_private_get("/api/v1/private/position/list/history_positions",
                    {"start_time":start_ms,"end_time":end_ms,"page_num":page_num,"page_size":100}) or {}
                if not isinstance(history,dict):
                    raise RuntimeError("MEXC_HISTORY_FORMAT_INVALID")
                page_rows=history.get("resultList")
                if not isinstance(page_rows,list):
                    raise RuntimeError("MEXC_HISTORY_RESULT_LIST_INVALID")
                try:
                    total_pages=max(1,int(history.get("totalPage") or 1))
                    current_page=int(history.get("currentPage") or page_num)
                except (TypeError,ValueError):
                    raise RuntimeError("MEXC_HISTORY_PAGINATION_INVALID")
                if current_page!=page_num or total_pages>100:
                    raise RuntimeError("MEXC_HISTORY_PAGINATION_UNSAFE")
                history_rows.extend(page_rows)
                if not page_rows:
                    break
                page_num+=1
            seen_realized={}
            for item in history_rows:
                if not isinstance(item,dict): raise RuntimeError("MEXC_HISTORY_ROW_INVALID")
                pid=str(item.get("positionId") or "")
                if pid not in known: continue
                raw=item.get("realised")
                if raw is None: raise RuntimeError("MEXC_REALIZED_PNL_MISSING")
                value=float(raw)
                if not math.isfinite(value): raise RuntimeError("MEXC_REALIZED_PNL_INVALID")
                if pid in seen_realized:
                    if abs(seen_realized[pid]-value)>1e-10:
                        raise RuntimeError("MEXC_DUPLICATE_POSITION_PNL_CONFLICT")
                    continue
                seen_realized[pid]=value
                with DB_LOCK, db_connect() as con:
                    con.execute("INSERT INTO bot_daily_pnl(trade_intent_id,pnl_usdt,trade_day_utc,created_at) VALUES(?,?,?,?) ON CONFLICT(trade_intent_id) DO UPDATE SET pnl_usdt=excluded.pnl_usdt,trade_day_utc=excluded.trade_day_utc",
                        (known[pid]["id"],value,day,datetime.now(timezone.utc).isoformat()))
                realized+=value
                synced+=1
        except Exception as exc:
            return {"ok":False,"error":"DAILY_PNL_RECONCILIATION_FAILED","detail":str(exc)[:100],
                    "daily_loss_limit_usdt":MAX_DAILY_LOSS_USDT,"halt_new_entries":True,
                    "source":"bot_position_ids_only"}
        try:
            open_rows=mexc_private_get("/api/v1/private/position/open_positions") or []
            if not isinstance(open_rows,list): raise RuntimeError("MEXC_OPEN_POSITIONS_FORMAT_INVALID")
            for pos in open_rows:
                pid=str(pos.get("positionId") or "")
                if pid not in known or int(pos.get("state",0))!=1 or float(pos.get("holdVol") or 0)<=0: continue
                raw=pos.get("unrealisedPnl")
                if raw is None: raw=pos.get("unRealizedPnl")
                if raw is None: raise RuntimeError("MEXC_UNREALIZED_PNL_MISSING")
                value=float(raw)
                if not math.isfinite(value): raise RuntimeError("MEXC_UNREALIZED_PNL_INVALID")
                unrealized+=value
        except Exception as exc:
            return {"ok":False,"error":"DAILY_PNL_RECONCILIATION_FAILED","detail":str(exc)[:100],
                    "daily_loss_limit_usdt":MAX_DAILY_LOSS_USDT,"halt_new_entries":True,
                    "source":"bot_position_ids_only"}
    total=realized+unrealized
    halted=total <= -MAX_DAILY_LOSS_USDT
    return {"ok":not halted,"trade_day_istanbul":day,"realized_pnl_usdt":round(realized,8),
            "unrealized_pnl_usdt":round(unrealized,8),"total_pnl_usdt":round(total,8),
            "daily_loss_limit_usdt":MAX_DAILY_LOSS_USDT,
            "remaining_loss_budget_usdt":round(max(0,MAX_DAILY_LOSS_USDT+total),8),
            "bot_positions_reconciled":len(known),"closed_positions_synced":synced,
            "halt_new_entries":halted,"source":"bot_position_ids_only"}

def create_trade_intent(symbol,side,idempotency_key,margin_usdt=25,leverage=10,stop_loss=None,take_profit=None):
    symbol=str(symbol).upper(); side=str(side).upper(); idem=str(idempotency_key).strip()
    if not symbol.endswith("_USDT") or not symbol.replace("_","").isalnum() or len(symbol)>40:
        raise ValueError("INVALID_MEXC_CONTRACT")
    if side not in ("LONG","SHORT"): raise ValueError("INVALID_SIDE")
    if len(idem)<12 or len(idem)>100: raise ValueError("IDEMPOTENCY_KEY_REQUIRED")
    margin_usdt=float(margin_usdt); leverage=int(leverage)
    if not (0 < margin_usdt <= MAX_MARGIN_USDT) or leverage != MAX_LEVERAGE:
        raise ValueError("LIMIT_IS_MAX_50_USDT_AND_10X")
    now=datetime.now(timezone.utc).isoformat()
    intent_id=str(uuid.uuid4()); external_oid="XTRA"+uuid.uuid4().hex[:28]
    with DB_LOCK, db_connect() as con:
        existing=con.execute("SELECT * FROM trade_intents WHERE idempotency_key=?",(idem,)).fetchone()
        if existing:
            if (existing["symbol"]!=symbol or existing["side"]!=side
                or float(existing["margin_usdt"])!=margin_usdt or int(existing["leverage"])!=leverage):
                raise ValueError("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_TRADE")
            return dict(existing),False
        con.execute("""INSERT INTO trade_intents
            (id,idempotency_key,symbol,side,margin_usdt,leverage,status,external_oid,stop_loss,take_profit,created_at,updated_at)
            VALUES(?,?,?,?,?,?,'AWAITING_CONFIRMATION',?,?,?,?,?)""",
            (intent_id,idem,symbol,side,margin_usdt,leverage,external_oid,stop_loss,take_profit,now,now))
        row=con.execute("SELECT * FROM trade_intents WHERE id=?",(intent_id,)).fetchone()
        return dict(row),True

TRADE_TRANSITIONS={
    "AWAITING_CONFIRMATION":{"PREFLIGHTED","CANCELLED"},
    "PREFLIGHTED":{"AWAITING_CONFIRMATION","SUBMITTING","CANCELLED"},
    "SUBMITTING":{"FILLED","FAILED"},"FILLED":{"PROTECTED","FAILED"},"PROTECTED":set(),
    "FAILED":set(),"CANCELLED":set()
}

def transition_trade_intent(intent_id,new_status,*,error_code=None,order_id=None,position_id=None,entry_price=None):
    """Atomic, monotonic lifecycle transition; callers must persist submission identity first."""
    now=datetime.now(timezone.utc).isoformat()
    with DB_LOCK, db_connect() as con:
        row=con.execute("SELECT * FROM trade_intents WHERE id=?",(str(intent_id),)).fetchone()
        if not row: raise ValueError("TRADE_INTENT_NOT_FOUND")
        old=row["status"]
        if new_status not in TRADE_TRANSITIONS.get(old,set()):
            raise ValueError("INVALID_TRADE_STATE_TRANSITION")
        con.execute("""UPDATE trade_intents SET status=?,error_code=?,order_id=COALESCE(?,order_id),
            position_id=COALESCE(?,position_id),entry_price=COALESCE(?,entry_price),updated_at=? WHERE id=? AND status=?""",
            (new_status,error_code,order_id,position_id,entry_price,now,str(intent_id),old))
        if con.total_changes<1: raise RuntimeError("TRADE_STATE_UPDATE_CONFLICT")
        updated=con.execute("SELECT * FROM trade_intents WHERE id=?",(str(intent_id),)).fetchone()
        return dict(updated)

def claim_trade_intent_for_submission(intent_id):
    """Atomically claim one preflighted intent before any network request.

    BEGIN IMMEDIATE serializes competing workers. The persisted external_oid is
    returned to the sole claimant and must be used for exchange reconciliation.
    """
    now=datetime.now(timezone.utc).isoformat()
    with DB_LOCK, db_connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("SELECT * FROM trade_intents WHERE id=?",(str(intent_id),)).fetchone()
        if not row: raise ValueError("TRADE_INTENT_NOT_FOUND")
        if row["status"]!="PREFLIGHTED":
            return {"claimed":False,"status":row["status"],"intent":dict(row)}
        if not row["external_oid"] or not str(row["external_oid"]).startswith("XTRA"):
            raise RuntimeError("PERSISTED_EXTERNAL_OID_MISSING")
        cur=con.execute("""UPDATE trade_intents SET status='SUBMITTING',updated_at=?
            WHERE id=? AND status='PREFLIGHTED'""",(now,str(intent_id)))
        if cur.rowcount!=1:
            return {"claimed":False,"status":"CLAIM_CONFLICT","intent":None}
        claimed=con.execute("SELECT * FROM trade_intents WHERE id=?",(str(intent_id),)).fetchone()
        return {"claimed":True,"status":"SUBMITTING","intent":dict(claimed)}

def list_trade_intents(limit=20):
    limit=max(1,min(100,int(limit)))
    with DB_LOCK, db_connect() as con:
        rows=con.execute("SELECT id,symbol,side,margin_usdt,leverage,status,order_id,position_id,entry_price,stop_loss,take_profit,error_code,created_at,updated_at FROM trade_intents ORDER BY created_at DESC LIMIT ?",(limit,)).fetchall()
        return [dict(x) for x in rows]

def unresolved_execution_intents():
    """Return intents requiring exchange reconciliation before another entry."""
    with DB_LOCK, db_connect() as con:
        rows=con.execute(
            "SELECT id,symbol,side,status,external_oid,order_id,position_id "
            "FROM trade_intents WHERE status IN ('SUBMITTING','FILLED') "
            "ORDER BY created_at ASC"
        ).fetchall()
        return [dict(row) for row in rows]


def execution_recovery_gate():
    """Fail closed while an earlier submission/fill has not reached verified protection."""
    pending=unresolved_execution_intents()
    if pending:
        return {"ok":False,"error":"EXECUTION_RECOVERY_REQUIRED",
                "unresolved_count":len(pending),
                "unresolved_intent_ids":[x["id"] for x in pending]}
    return {"ok":True,"unresolved_count":0}


def get_live_order_switch():
    with DB_LOCK, db_connect() as con:
        row=con.execute("SELECT value FROM system_controls WHERE key='live_orders_enabled'").fetchone()
        return bool(row and row["value"]=="1")

def disable_live_orders(reason="MANUAL_OR_SAFETY_STOP"):
    now=datetime.now(timezone.utc).isoformat()
    with DB_LOCK, db_connect() as con:
        con.execute("INSERT INTO system_controls(key,value,updated_at) VALUES('live_orders_enabled','0',?) ON CONFLICT(key) DO UPDATE SET value='0',updated_at=excluded.updated_at",(now,))
        con.execute("INSERT OR IGNORE INTO system_controls(key,value,updated_at) VALUES('last_kill_reason',?,?)",(str(reason)[:120],now))

def trigger_unprotected_position_alert(*, intent, position, reason):
    """Persist a critical unprotected-position incident and disable any new live entries."""
    if not isinstance(intent, dict) or not isinstance(position, dict):
        raise ValueError("EMERGENCY_CONTEXT_REQUIRED")
    pid=str(position.get("positionId") or "")
    symbol=str(position.get("symbol") or intent.get("symbol") or "").upper()
    volume=float(position.get("holdVol") or 0)
    if not pid or not symbol.endswith("_USDT") or volume <= 0:
        raise ValueError("EMERGENCY_POSITION_INVALID")
    now=datetime.now(timezone.utc).isoformat()
    incident_id=str(uuid.uuid4())
    disable_live_orders("UNPROTECTED_POSITION:"+symbol+":"+pid)
    with DB_LOCK, db_connect() as con:
        con.execute("""INSERT INTO emergency_incidents
            (id,intent_id,symbol,position_id,volume,reason,status,created_at)
            VALUES(?,?,?,?,?,?,'OPEN',?)""",
            (incident_id,str(intent.get("id") or "unknown"),symbol,pid,volume,str(reason)[:160],now))
    return {"incident_id":incident_id,"new_entries_disabled":True,
            "alert_status":"PERSISTED_FOR_OPERATOR","automatic_close":False}


def list_emergency_incidents():
    with DB_LOCK, db_connect() as con:
        rows=con.execute("SELECT * FROM emergency_incidents ORDER BY created_at DESC LIMIT 100").fetchall()
        return [dict(row) for row in rows]


def mexc_order_by_external_oid(symbol, external_oid):
    """Read-only reconciliation lookup after an uncertain order response."""
    if not symbol.endswith("_USDT") or not external_oid or len(external_oid)>64:
        raise ValueError("INVALID_ORDER_LOOKUP")
    return mexc_private_get("/api/v1/private/order/external/"+urllib.parse.quote(symbol,safe="_")+"/"+urllib.parse.quote(external_oid,safe=""))

def reconcile_trade_intent(intent_id):
    """Read-only recovery for an already-submitted intent; never submits or retries an order.

    Reconciles by the persisted externalOid, then requires the exact positionId from
    the filled order before associating a position. Missing TP/SL creates an incident
    and disables new entries; this function never closes or modifies a position.
    """
    with DB_LOCK, db_connect() as con:
        row=con.execute("SELECT * FROM trade_intents WHERE id=?",(str(intent_id),)).fetchone()
    if not row:
        return {"ok":False,"error":"TRADE_INTENT_NOT_FOUND"}
    intent=dict(row)
    if intent.get("status") not in ("SUBMITTING","FILLED"):
        return {"ok":False,"error":"INTENT_NOT_RECOVERABLE","status":intent.get("status")}
    if not intent.get("external_oid"):
        disable_live_orders("RECOVERY_EXTERNAL_OID_MISSING")
        return {"ok":False,"error":"RECOVERY_EXTERNAL_OID_MISSING","halt_new_entries":True}
    try:
        order=mexc_order_by_external_oid(intent["symbol"],intent["external_oid"])
    except Exception:
        disable_live_orders("RECOVERY_ORDER_LOOKUP_FAILED")
        return {"ok":False,"error":"RECOVERY_ORDER_LOOKUP_FAILED","halt_new_entries":True}
    if not isinstance(order,dict) or str(order.get("externalOid") or "")!=str(intent["external_oid"]):
        disable_live_orders("RECOVERY_ORDER_IDENTITY_MISMATCH")
        return {"ok":False,"error":"RECOVERY_ORDER_IDENTITY_MISMATCH","halt_new_entries":True}
    try:
        state=int(order.get("state",0))
    except (TypeError,ValueError):
        state=0
    if state == 1:
        return {"ok":False,"status":"SUBMITTING","error":"ORDER_NOT_FILLED_YET","retry_order":False}
    if state == 2:
        # A partially filled order may still have a live remainder. Do not mark it
        # protected or allow another entry: the remaining quantity could fill later.
        try:
            partial_volume=float(order.get("dealVol") or 0)
        except (TypeError,ValueError):
            partial_volume=0
        if partial_volume<=0:
            return {"ok":False,"status":"SUBMITTING","error":"PARTIAL_ORDER_WITHOUT_FILL_DATA","retry_order":False}
        position=find_position_for_fill(intent["symbol"],intent["side"],order)
        if not position:
            disable_live_orders("RECOVERY_PARTIAL_FILL_POSITION_NOT_FOUND")
            return {"ok":False,"error":"RECOVERY_PARTIAL_FILL_POSITION_NOT_FOUND","halt_new_entries":True}
        if intent["status"]=="SUBMITTING":
            intent=transition_trade_intent(intent["id"],"FILLED",
                order_id=str(order.get("orderId") or ""),
                position_id=str(position.get("positionId") or ""),
                entry_price=float(order.get("dealAvgPrice") or 0))
        incident=trigger_unprotected_position_alert(
            intent=intent,position=position,reason="PARTIAL_ORDER_REMAINDER_STILL_OPEN")
        return {"ok":False,"status":"FILLED","error":"PARTIAL_ORDER_REMAINDER_STILL_OPEN",
                "incident":incident,"order_sent":False,"retry_order":False}
    if state in (4,5):
        if intent["status"]=="SUBMITTING":
            updated=transition_trade_intent(intent["id"],"FAILED",error_code="EXCHANGE_ORDER_NOT_FILLED")
        else:
            return {"ok":False,"status":intent["status"],"error":"FILLED_INTENT_EXCHANGE_STATE_CONFLICT"}
        return {"ok":False,"status":updated["status"],"error":"EXCHANGE_ORDER_NOT_FILLED"}
    if state!=3 or float(order.get("dealVol") or 0)<=0:
        disable_live_orders("RECOVERY_ORDER_STATE_UNKNOWN")
        return {"ok":False,"error":"RECOVERY_ORDER_STATE_UNKNOWN","halt_new_entries":True}
    position=find_position_for_fill(intent["symbol"],intent["side"],order)
    if not position:
        disable_live_orders("RECOVERY_EXACT_POSITION_NOT_FOUND")
        return {"ok":False,"error":"RECOVERY_EXACT_POSITION_NOT_FOUND","halt_new_entries":True}
    if intent["status"]=="SUBMITTING":
        intent=transition_trade_intent(intent["id"],"FILLED",
            order_id=str(order.get("orderId") or ""),
            position_id=str(position.get("positionId") or ""),
            entry_price=float(order.get("dealAvgPrice") or 0))
    try:
        protection=verify_position_tpsl(position,intent.get("stop_loss"),intent.get("take_profit"))
    except Exception:
        protection={"verified":False,"status":"TP_SL_VERIFICATION_FAILED"}
    if protection.get("verified"):
        if intent["status"]=="FILLED":
            updated=transition_trade_intent(intent["id"],"PROTECTED")
        else:
            updated=intent
        return {"ok":True,"status":updated["status"],"position_id":str(position["positionId"]),
                "tpsl_verified":True,"order_sent":False}
    with DB_LOCK, db_connect() as con:
        prior=con.execute("SELECT id FROM emergency_incidents WHERE intent_id=? AND status='OPEN' LIMIT 1",
                          (intent["id"],)).fetchone()
    if prior:
        incident={"incident_id":prior["id"],"new_entries_disabled":True,
                  "alert_status":"ALREADY_PERSISTED","automatic_close":False}
    else:
        incident=trigger_unprotected_position_alert(intent=intent,position=position,
                    reason=str(protection.get("status") or "TP_SL_NOT_VERIFIED"))
    return {"ok":False,"status":"FILLED","error":"POSITION_TP_SL_NOT_VERIFIED",
            "protection":protection,"incident":incident,"order_sent":False}

def find_position_for_fill(symbol, side, order):
    """Match a filled open order to exactly one live position."""
    if not isinstance(order,dict) or int(order.get("state",0)) not in (2,3):
        return None
    if float(order.get("dealVol") or 0)<=0 or float(order.get("dealAvgPrice") or 0)<=0:
        return None
    positions=mexc_open_position_rows()
    want_type=1 if side=="LONG" else 2
    order_pid=str(order.get("positionId") or "")
    # Never infer ownership from symbol/side alone: an existing manual position
    # could otherwise be mistaken for the position created by this order.
    if not order_pid:
        return None
    matches=[p for p in positions if str(p.get("symbol","")).upper()==symbol
             and int(p.get("positionType",0))==want_type
             and int(p.get("state",1))==1
             and str(p.get("positionId") or "")==order_pid]
    if len(matches)!=1: return None
    p=matches[0]
    if float(p.get("holdVol") or 0)<=0: return None
    return p

def build_position_tpsl_payload(position, stop_loss, take_profit):
    """Build-only: validates direction and binds protection to a specific position."""
    if not isinstance(position,dict): raise ValueError("POSITION_REQUIRED")
    pid=int(position.get("positionId") or 0); vol=float(position.get("holdVol") or 0)
    if pid<=0 or vol<=0: raise ValueError("INVALID_POSITION")
    entry=float(position.get("holdAvgPrice") or 0); sl=float(stop_loss); tp=float(take_profit)
    ptype=int(position.get("positionType") or 0)
    if entry<=0 or sl<=0 or tp<=0 or ptype not in (1,2): raise ValueError("INVALID_TPSL_LEVELS")
    if ptype==1 and not (sl<entry<tp): raise ValueError("LONG_TPSL_DIRECTION_INVALID")
    if ptype==2 and not (tp<entry<sl): raise ValueError("SHORT_TPSL_DIRECTION_INVALID")
    return {"positionId":pid,"vol":vol,"lossTrend":2,"profitTrend":2,
            "stopLossPrice":sl,"takeProfitPrice":tp,"volType":2,
            "takeProfitType":0,"stopLossType":0,
            "takeProfitOrderPrice":tp,"stopLossOrderPrice":sl,
            "takeProfitReverse":2,
            "stopLossReverse":2,"priceProtect":1}

def assess_position_tpsl(position, stop_orders):
    """Require one active position-level TP/SL order covering the full live position."""
    pid=str(position.get("positionId") or "")
    symbol=str(position.get("symbol") or "").upper()
    ptype=int(position.get("positionType") or 0)
    hold=float(position.get("holdVol") or 0)
    if not pid or not symbol or ptype not in (1,2) or hold<=0:
        return {"verified":False,"status":"POSITION_DATA_INVALID","active_tpsl_orders":0}
    candidates=[]
    for order in stop_orders or []:
        try:
            if (str(order.get("positionId") or "") != pid
                or str(order.get("symbol") or "").upper() != symbol
                or int(order.get("positionType") or 0) != ptype
                or int(order.get("state",0)) != 1
                or int(order.get("volType",0)) != 2
                or int(order.get("errorCode") or 0) != 0
                or int(order.get("isFinished",0)) != 0):
                continue
            sl=float(order.get("stopLossPrice") or 0)
            tp=float(order.get("takeProfitPrice") or 0)
            vol=float(order.get("vol") or 0)
            # MEXC documents realityVol as the actual placed quantity.
            # Missing/zero values are unknown, never silently treated as full coverage.
            raw_actual=order.get("realityVol")
            if raw_actual is None:
                continue
            actual=float(raw_actual)
            if sl<=0 or tp<=0 or vol<=0 or actual<=0:
                continue
            tolerance=max(1e-9,hold*1e-8)
            if abs(vol-hold)<=tolerance and abs(actual-hold)<=tolerance:
                candidates.append(order)
        except (TypeError,ValueError):
            continue
    if len(candidates)==1:
        x=candidates[0]
        return {"verified":True,"status":"FULLY_PROTECTED","position_id":pid,
                "tpsl_id":str(x.get("id") or ""),"volume":x.get("vol"),
                "stop_loss":x.get("stopLossPrice"),"take_profit":x.get("takeProfitPrice"),
                "active_tpsl_orders":1}
    return {"verified":False,"status":"TP_SL_MISSING_OR_PARTIAL" if not candidates else "TP_SL_AMBIGUOUS",
            "position_id":pid,"active_tpsl_orders":len(candidates)}

def verify_position_tpsl(position, stop_loss, take_profit):
    """Read-only verification of active TP and SL for the exact position."""
    pid=str(position.get("positionId") or ""); symbol=str(position.get("symbol") or "")
    want_type=int(position.get("positionType") or 0)
    rows=mexc_private_get("/api/v1/private/stoporder/open_orders",{"symbol":symbol}) or []
    assessment=assess_position_tpsl(position,rows)
    if assessment.get("verified") and abs(float(assessment.get("stop_loss") or 0)-float(stop_loss))<1e-10 and abs(float(assessment.get("take_profit") or 0)-float(take_profit))<1e-10:
        return assessment
    return {"verified":False,"position_id":pid,"status":assessment.get("status","TP_SL_NOT_VERIFIED"),
            "active_candidates":assessment.get("active_tpsl_orders",0)}

def mexc_open_position_rows():
    """Normalize the MEXC open_positions data payload; reject unknown shapes."""
    raw=mexc_private_get("/api/v1/private/position/open_positions")
    if raw is None or raw==[]:
        return []
    if isinstance(raw,list):
        return raw
    if isinstance(raw,dict):
        for key in ("resultList","list","positions"):
            value=raw.get(key)
            if isinstance(value,list):
                return value
        if raw.get("total",0)==0 and not any(isinstance(v,list) for v in raw.values()):
            return []
    raise RuntimeError("MEXC_OPEN_POSITIONS_RESPONSE_FORMAT_INVALID")


def active_open_positions(positions):
    """Only count genuinely open positions; never treat closed/zero-volume rows as live."""
    active=[]
    for p in positions or []:
        try:
            if int(p.get("state",0))==1 and float(p.get("holdVol") or 0)>0:
                active.append(p)
        except (TypeError,ValueError):
            raise RuntimeError("POSITION_STATE_UNREADABLE")
    return active

def bot_owned_open_positions(positions):
    """Return only open MEXC positions whose IDs are recorded by this bot."""
    active=active_open_positions(positions)
    with DB_LOCK, db_connect() as con:
        # Only verified fills belong to the bot; stale intents must not claim manual positions.
        rows=con.execute("SELECT DISTINCT position_id FROM trade_intents WHERE position_id IS NOT NULL AND position_id!='' AND status IN ('FILLED','PROTECTED')").fetchall()
    owned={str(row["position_id"]) for row in rows}
    return [p for p in active if str(p.get("positionId") or "") in owned]

def validate_new_position_candidate(symbol, positions, *, existing_positions=None):
    """Count only bot-owned positions, but block a symbol occupied by any account position.

    MEXC can merge/net same-contract exposure; opening beside a manual position would
    make ownership and protective TP/SL attribution ambiguous. Manual positions do
    not consume the bot's five-position allowance.
    """
    symbol=str(symbol or "").upper()
    active=active_open_positions(positions)
    account_active=active_open_positions(existing_positions if existing_positions is not None else positions)
    if len(active)>=MAX_OPEN_POSITIONS:
        return {"ok":False,"error":"MAX_5_POSITIONS_REACHED","open_positions":len(active)}
    if any(str(p.get("symbol","")).upper()==symbol for p in account_active):
        return {"ok":False,"error":"POSITION_ALREADY_OPEN_FOR_SYMBOL","open_positions":len(active)}
    return {"ok":True,"open_positions":len(active)}

def trade_preflight(body):
    """Validate a proposed trade; read-only checks only, no order submission."""
    daily=bot_daily_loss_status()
    if not daily.get("ok"):
        return {"ok":False,"error":"DAILY_LOSS_LIMIT_REACHED","daily_risk":daily}
    if not isinstance(body,dict): return {"ok":False,"error":"INVALID_BODY"}
    symbol=str(body.get("symbol","")).upper()
    side=str(body.get("side","")).upper()
    if not symbol.endswith("_USDT") or len(symbol)>40 or not symbol.replace("_","").isalnum():
        return {"ok":False,"error":"INVALID_MEXC_CONTRACT"}
    if side not in ("LONG","SHORT"): return {"ok":False,"error":"INVALID_SIDE"}
    try:
        margin=float(body.get("margin",0)); leverage=float(body.get("leverage",0))
    except (TypeError,ValueError):
        return {"ok":False,"error":"INVALID_MARGIN_OR_LEVERAGE"}
    if not (0 < margin <= MAX_MARGIN_USDT) or leverage != MAX_LEVERAGE:
        return {"ok":False,"error":"LIMIT_IS_MAX_50_USDT_AND_10X","max_margin_usdt":MAX_MARGIN_USDT,"allowed_leverage":MAX_LEVERAGE}
    if not os.environ.get("MEXC_ACCESS_KEY") or not os.environ.get("MEXC_SECRET_KEY"):
        return {"ok":False,"error":"MEXC_API_KEYS_MISSING"}
    try:
        recovery=execution_recovery_gate()
        if not recovery.get("ok"): return recovery
        position_mode=configured_position_mode()
        assets=mexc_private_get("/api/v1/private/account/assets")
        account_positions=mexc_private_get("/api/v1/private/position/open_positions")
        stops=mexc_private_get("/api/v1/private/stoporder/open_orders")
        positions=bot_owned_open_positions(account_positions)
        position_gate=validate_new_position_candidate(symbol,positions,existing_positions=account_positions)
        if not position_gate.get("ok"): return position_gate
        usdt=[a for a in (assets or []) if str(a.get("currency","")).upper()=="USDT"]
        if not usdt: return {"ok":False,"error":"USDT_ASSET_NOT_FOUND"}
        sizing=mexc_contract_sizing(symbol,margin,leverage)
        sl=float(body.get("stop_loss") or 0); tp=float(body.get("take_profit") or 0); px=float(sizing["price"])
        if sl<=0 or tp<=0: return {"ok":False,"error":"STOP_LOSS_AND_TAKE_PROFIT_REQUIRED"}
        if side=="LONG" and not sl<px<tp: return {"ok":False,"error":"LONG_STOP_TARGET_DIRECTION_INVALID","reference_price":px}
        if side=="SHORT" and not tp<px<sl: return {"ok":False,"error":"SHORT_STOP_TARGET_DIRECTION_INVALID","reference_price":px}
        return {"ok":True,"orders_enabled":False,"order_sent":False,
                "symbol":symbol,"side":side,"margin_usdt":margin,"leverage":leverage,
                "open_type":"CROSS","position_mode":position_mode,"sizing":sizing,
                "open_positions":len(positions),"open_tpsl_orders":len(stops or []),
                "account_authenticated":True,"note":"Manual mode: read-only sizing preflight; open/close orders only in the MEXC app."}
    except Exception as e:
        msg=str(e)
        return {"ok":False,"error":msg if msg.startswith("MEXC_") else "MEXC_PREFLIGHT_FAILED"}

def mexc_connection_probe():
    configured=bool(os.environ.get("MEXC_ACCESS_KEY") and os.environ.get("MEXC_SECRET_KEY"))
    if not configured:
        return {"configured":False,"authenticated":False,"orders_enabled":False,"error":"MEXC_API_KEYS_MISSING"}
    try:
        assets=mexc_private_get("/api/v1/private/account/assets")
        positions=mexc_private_get("/api/v1/private/position/open_positions")
        stops=mexc_private_get("/api/v1/private/stoporder/open_orders")
        return {
            "configured":True,"authenticated":True,
            "account_read":True,"positions_read":True,"tpsl_read":True,
            "usdt_account_found":any(str(x.get("currency","")).upper()=="USDT" for x in (assets or [])),
            "open_positions":len(positions or []),"open_tpsl_orders":len(stops or []),
            "orders_enabled":False,
            "checked_at":datetime.now(timezone.utc).isoformat()
        }
    except Exception as e:
        msg=str(e)
        code=msg if msg.startswith("MEXC_") else "MEXC_CONNECTION_FAILED"
        return {"configured":True,"authenticated":False,"orders_enabled":False,"error":code,"checked_at":datetime.now(timezone.utc).isoformat()}

def execute_preflighted_trade_intent(intent_id):
    """Explicitly confirmed execution entrypoint; guarded by two independent kill switches."""
    if os.environ.get("XTRA_LIVE_TRADING","").strip() != "1":
        return {"ok":False,"status":"LIVE_TRADING_ENV_DISABLED","order_sent":False}
    if not get_live_order_switch():
        return {"ok":False,"status":"DATABASE_LIVE_SWITCH_DISABLED","order_sent":False}
    recovery=execution_recovery_gate()
    if not recovery.get("ok"):
        return {"ok":False,"status":"EXECUTION_RECOVERY_REQUIRED","recovery":recovery,"order_sent":False}
    try:
        mode=configured_position_mode()
        positions=active_open_positions(mexc_open_position_rows())
        if len(positions)>=MAX_OPEN_POSITIONS:
            return {"ok":False,"status":"MAX_OPEN_POSITIONS_REACHED","order_sent":False}
        pnl=bot_daily_loss_status()
        if not pnl.get("ok"):
            return {"ok":False,"status":"DAILY_LOSS_LIMIT_OR_RECONCILIATION_HALT","risk":pnl,"order_sent":False}
        with DB_LOCK, db_connect() as con:
            row=con.execute("SELECT * FROM trade_intents WHERE id=?",(str(intent_id),)).fetchone()
        if not row:
            return {"ok":False,"status":"TRADE_INTENT_NOT_FOUND","order_sent":False}
        intent=dict(row)
        if intent.get("status")!="PREFLIGHTED":
            return {"ok":False,"status":"INTENT_NOT_PREFLIGHTED","current_status":intent.get("status"),"order_sent":False}
        if float(intent.get("margin_usdt") or 0)<=0 or float(intent["margin_usdt"])>MAX_MARGIN_USDT or int(intent.get("leverage") or 0)!=MAX_LEVERAGE:
            return {"ok":False,"status":"RISK_LIMIT_INVALID","order_sent":False}
        claim=claim_trade_intent_for_submission(intent_id)
        if not claim.get("claimed"):
            return {"ok":False,"status":"INTENT_CLAIM_FAILED","current_status":claim.get("status"),"order_sent":False}
        intent=claim["intent"]
        intent["position_mode"]=mode
        from execution_flow import execute_claimed_intent
        import live_execution
        def mark_filled(*,order_id,position_id,entry_price):
            return transition_trade_intent(intent["id"],"FILLED",order_id=order_id,position_id=position_id,entry_price=entry_price)
        def mark_protected():
            return transition_trade_intent(intent["id"],"PROTECTED")
        def mark_failed(*,error_code):
            return transition_trade_intent(intent["id"],"FAILED",error_code=error_code)
        result=execute_claimed_intent(
            intent,
            calculate_volume=lambda symbol,margin,leverage:mexc_contract_sizing(symbol,margin,leverage),
            submit_entry=lambda **kw:live_execution.submit_market_entry(**kw),
            lookup_order=lambda symbol,oid:mexc_order_by_external_oid(symbol,oid),
            find_position=find_position_for_fill,
            place_tpsl=lambda **kw:live_execution.place_position_tpsl(**kw),
            verify_tpsl=verify_position_tpsl,
            mark_filled=mark_filled,
            mark_protected=mark_protected,
            cancel_entry=lambda symbol,oid:live_execution.cancel_order_by_external_oid(symbol,oid),
            # Protective failure is alert-only. Never submit a second live order
            # (including an emergency close) without a separate user confirmation.
            on_unprotected=lambda **kw:trigger_unprotected_position_alert(**kw),
            mark_failed=mark_failed,
        )
        # Report a sent order only for states that prove an entry fill was
        # reconciled. Unknown submission outcomes are not reported as success.
        result["order_sent"] = result.get("status") in (
            "PROTECTED", "UNPROTECTED_POSITION",
            "PARTIAL_ORDER_CANCEL_HANDLER_MISSING",
            "PARTIAL_ORDER_CANCEL_NOT_VERIFIED",
            "PARTIAL_ORDER_CANCEL_ERROR",
        )
        return result
    except Exception as exc:
        disable_live_orders("EXECUTION_ENTRYPOINT_ERROR")
        return {"ok":False,"status":"EXECUTION_ENTRYPOINT_ERROR","error":str(exc)[:120],"order_sent":False}


class Handler(BaseHTTPRequestHandler):
    def send_json(self,obj):
        body=json.dumps(obj,separators=(",",":"),allow_nan=False).encode()
        self.send_response(200); self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin","*"); self.send_header("Cache-Control","no-store")
        self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
    def do_OPTIONS(self):
        self.send_response(204); self.send_header("Access-Control-Allow-Origin","*")
        self.send_header("Access-Control-Allow-Methods","GET, POST, OPTIONS"); self.send_header("Access-Control-Allow-Headers","Content-Type, X-XTRA-Confirm, X-XTRA-Token")
        self.end_headers()
    def do_POST(self):
        if self.path=="/api/mexc/positions/tpsl-apply":
            if not app_authorized(self.headers):
                self.send_json({"ok":False,"error":"APP_AUTH_REQUIRED","order_sent":False}); return
            if self.headers.get("X-XTRA-Confirm","").strip()!="APPLY_TPSL":
                self.send_response(403); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"EXPLICIT_TPSL_CONFIRMATION_REQUIRED","order_sent":false}'); return
            try:
                length=int(self.headers.get("Content-Length","0"))
                if length<2 or length>1024: raise ValueError("INVALID_BODY_SIZE")
                body=json.loads(self.rfile.read(length).decode("utf-8"))
                self.send_json(apply_manual_position_tpsl(body.get("position_id")))
            except Exception as exc:
                self.send_json({"ok":False,"error":str(exc)[:140],"order_sent":False})
            return
        if self.path == "/api/trade/execute":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED","order_sent":false}'); return
            if self.headers.get("X-XTRA-Confirm","").strip() != "EXECUTE":
                self.send_response(403); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"EXPLICIT_EXECUTION_CONFIRMATION_REQUIRED","order_sent":false}'); return
            try:
                length=int(self.headers.get("Content-Length","0"))
                if length<2 or length>1024: raise ValueError("INVALID_BODY_SIZE")
                body=json.loads(self.rfile.read(length).decode("utf-8"))
                intent_id=str(body.get("intent_id") or "").strip()
                if not intent_id: raise ValueError("INTENT_ID_REQUIRED")
                self.send_json(execute_preflighted_trade_intent(intent_id))
            except Exception as exc:
                self.send_json({"ok":False,"error":str(exc)[:120],"order_sent":False})
            return

        if self.path == "/api/backtest/batch":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            try:
                length=int(self.headers.get("Content-Length","0"))
                if length<2 or length>4096: raise ValueError("INVALID_BODY_SIZE")
                body=json.loads(self.rfile.read(length).decode("utf-8"))
                exchange=str(body.get("exchange","mexc")).lower()
                if exchange not in ("mexc","binance"): raise ValueError("INVALID_EXCHANGE")
                symbols=body.get("symbols")
                if symbols is None:
                    with LOCK:
                        exchange_data=STATE.get("exchanges",{}).get(exchange,{})
                        symbols=[x.get("symbol") for x in (exchange_data.get("longs",[])+exchange_data.get("shorts",[]))]
                symbols=list(dict.fromkeys(str(x).upper().strip() for x in symbols if x))
                if not symbols: raise ValueError("NO_SYMBOLS_AVAILABLE")
                if len(symbols)>10: raise ValueError("MAX_10_SYMBOLS_PER_BATCH")
                from backtest import run_backtest
                results=[]; failed=[]
                for symbol in symbols:
                    try:
                        results.append(run_backtest(exchange,symbol,int(body.get("days",30)),
                            float(body.get("fee_rate",0.0005)),float(body.get("slippage_rate",0.0002))))
                    except Exception as exc:
                        failed.append({"symbol":symbol,"error":str(exc)[:140]})
                ranked=sorted(results,key=lambda x:(x.get("net_return_pct") if x.get("net_return_pct") is not None else -1e9),reverse=True)
                self.send_json({"ok":True,"exchange":exchange,"requested":len(symbols),
                    "completed":len(results),"failed":failed,"results":ranked,
                    "orders_enabled":False,"mode":"HISTORICAL_SIMULATION_ONLY"})
            except Exception as e:
                self.send_json({"ok":False,"error":str(e)[:180],"orders_enabled":False})
            return
        if self.path == "/api/backtest":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            try:
                length=int(self.headers.get("Content-Length","0"))
                if length<2 or length>2048: raise ValueError("INVALID_BODY_SIZE")
                body=json.loads(self.rfile.read(length).decode("utf-8"))
                from backtest import run_backtest
                result=run_backtest(
                    exchange=str(body.get("exchange","mexc")).lower(),
                    symbol=str(body.get("symbol","")).upper(),
                    days=int(body.get("days",30)),
                    fee_rate=float(body.get("fee_rate",0.0005)),
                    slippage_rate=float(body.get("slippage_rate",0.0002))
                )
                result["orders_enabled"]=False
                result["mode"]="HISTORICAL_SIMULATION_ONLY"
                self.send_json(result)
            except Exception as e:
                self.send_json({"ok":False,"error":str(e)[:180],"orders_enabled":False})
            return
        if self.path in ("/api/scanning/start","/api/scanning/stop"):
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            self.send_json(set_scanning_enabled(self.path.endswith("/start")))
            return
        if self.path not in ("/api/trade/preflight","/api/trade/intent"):
            self.send_response(404); self.end_headers(); return
        if not app_authorized(self.headers):
            self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
            self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
        try:
            length=int(self.headers.get("Content-Length","0"))
            if length<2 or length>4096: raise ValueError("INVALID_BODY_SIZE")
            body=json.loads(self.rfile.read(length).decode("utf-8"))
            result=trade_preflight(body)
            if self.path=="/api/trade/preflight":
                self.send_json(result); return
            if not result.get("ok"):
                self.send_json(result); return
            intent,created=create_trade_intent(result["symbol"],result["side"],
                str(body.get("idempotency_key","")),result["margin_usdt"],result["leverage"],
                float(body.get("stop_loss",0)),float(body.get("take_profit",0)))
            if intent["status"]=="AWAITING_CONFIRMATION":
                intent=transition_trade_intent(intent["id"],"PREFLIGHTED")
            self.send_json({"ok":True,"intent":intent,"created":created,
                "orders_enabled":False,"order_sent":False,
                "message":"Manuel işlem modu: ön kontrol tamamlandı. Bot emir göndermez; işlemi MEXC uygulamasından sen açarsın."})
        except Exception as e:
            self.send_json({"ok":False,"orders_enabled":False,"order_sent":False,"error":str(e)[:120]})
    def do_GET(self):
        # Public read-only market-data proxy. Keeps exchange API access on the cloud
        # worker so Android WebView/browser CORS restrictions cannot blank the dashboard.
        parsed=urllib.parse.urlsplit(self.path)
        if parsed.path=="/api/market/tickers":
            try:
                exchange=(urllib.parse.parse_qs(parsed.query).get("exchange",[""])[0]).lower()
                if exchange=="binance":
                    payload=get_json("https://fapi.binance.com/fapi/v1/ticker/24hr",timeout=12)
                elif exchange=="mexc":
                    payload=get_json("https://api.mexc.com/api/v1/contract/ticker",timeout=15)
                else:
                    self.send_json({"ok":False,"error":"INVALID_EXCHANGE"}); return
                self.send_json(payload)
            except Exception as exc:
                self.send_json({"ok":False,"error":"MARKET_TICKER_UPSTREAM_FAILED","detail":str(exc)[:100]})
            return
        if parsed.path=="/api/market/klines":
            try:
                q=urllib.parse.parse_qs(parsed.query)
                exchange=q.get("exchange",[""])[0].lower()
                symbol=q.get("symbol",[""])[0].upper()
                if not symbol or len(symbol)>40 or not all(ch.isalnum() or ch=="_" for ch in symbol):
                    raise ValueError("INVALID_SYMBOL")
                if exchange=="binance":
                    interval=q.get("interval",["15m"])[0]
                    if interval not in ("1m","5m","15m","30m","1h","4h","1d"): raise ValueError("INVALID_INTERVAL")
                    params=urllib.parse.urlencode({"symbol":symbol,"interval":interval,"limit":100})
                    payload=get_json("https://fapi.binance.com/fapi/v1/klines?"+params,timeout=12)
                elif exchange=="mexc":
                    interval=q.get("interval",["Min15"])[0]
                    if interval not in ("Min1","Min5","Min15","Min30","Min60","Hour4","Day1"): raise ValueError("INVALID_INTERVAL")
                    payload=get_json("https://api.mexc.com/api/v1/contract/kline/"+urllib.parse.quote(symbol,safe="_")+"?"+urllib.parse.urlencode({"interval":interval}),timeout=12)
                else:
                    raise ValueError("INVALID_EXCHANGE")
                self.send_json(payload)
            except Exception as exc:
                self.send_json({"ok":False,"error":"MARKET_KLINES_UPSTREAM_FAILED","detail":str(exc)[:100]})
            return
        if self.path=="/health":
            self.send_json({"ok":True,"service":"xtra-trade-pro","worker":"market_scanner","orders_enabled":False}); return
        if self.path=="/api/mexc/connection":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"authenticated":false,"error":"APP_AUTH_REQUIRED"}'); return
            self.send_json(mexc_connection_probe()); return
        if parsed.path=="/api/mexc/positions/tpsl-preview":
            if not app_authorized(self.headers):
                self.send_json({"ok":False,"error":"APP_AUTH_REQUIRED"}); return
            try:
                pid=urllib.parse.parse_qs(parsed.query).get("position_id",[""])[0]
                self.send_json(manual_position_tpsl_preview(pid))
            except Exception as exc:
                self.send_json({"ok":False,"error":str(exc)[:140]})
            return
        if self.path=="/api/mexc/positions":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            try:
                positions=mexc_private_get("/api/v1/private/position/open_positions") or []
                stops=mexc_private_get("/api/v1/private/stoporder/open_orders") or []
                safe=[]
                for p in positions:
                    if int(p.get("state",1))!=1 or float(p.get("holdVol") or 0)<=0: continue
                    pid=str(p.get("positionId") or "")
                    symbol=str(p.get("symbol") or "")
                    ptype=int(p.get("positionType") or 0)
                    protection=assess_position_tpsl(p,stops)
                    safe.append({
                        "position_id":pid,"symbol":symbol,"side":"LONG" if ptype==1 else "SHORT" if ptype==2 else "UNKNOWN",
                        "quantity":p.get("holdVol"),"entry_price":p.get("holdAvgPrice") or p.get("openAvgPrice"),
                        "leverage":p.get("leverage"),"margin":p.get("margin"),"unrealized_pnl":p.get("unrealisedPnl") or p.get("unRealizedPnl"),
                        "liquidation_price":p.get("liquidatePrice"),
                        "stop_loss":protection.get("stop_loss"),"take_profit":protection.get("take_profit"),
                        "tpsl_verified":protection.get("verified",False),"tpsl_status":protection.get("status"),
                        "active_tpsl_orders":protection.get("active_tpsl_orders",0)
                    })
                self.send_json({"ok":True,"positions":safe,"count":len(safe),"orders_enabled":False})
            except Exception as e:
                msg=str(e); self.send_json({"ok":False,"error":msg if msg.startswith("MEXC_") else "MEXC_POSITION_READ_FAILED","orders_enabled":False})
            return
        if self.path=="/health/db-schema":
            try:
                with DB_LOCK, db_connect() as con:
                    row=con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='trade_intents'").fetchone()
                    schema=(row["sql"] or "") if row else ""
                    legacy=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_intents_legacy'").fetchone()
                    control=con.execute("SELECT value FROM system_controls WHERE key='live_orders_enabled'").fetchone()
                normalized="".join(schema.split()).lower()
                migrated=("check(margin_usdt>0andmargin_usdt<=50)" in normalized)
                self.send_json({"ok":bool(row),"table_exists":bool(row),"margin_schema_max_50":migrated,
                    "legacy_table_present":bool(legacy),"live_orders_enabled":(control["value"] if control else None),
                    "orders_enabled":False})
            except Exception:
                self.send_json({"ok":False,"error":"DB_SCHEMA_CHECK_FAILED","orders_enabled":False})
            return
        if self.path=="/api/system/db-status":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            try:
                with DB_LOCK, db_connect() as con:
                    row=con.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='trade_intents'").fetchone()
                    schema=(row["sql"] or "") if row else ""
                    count=con.execute("SELECT COUNT(*) AS n FROM trade_intents").fetchone()["n"] if row else 0
                    legacy=con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trade_intents_legacy'").fetchone()
                    control=con.execute("SELECT value FROM system_controls WHERE key='live_orders_enabled'").fetchone()
                normalized="".join(schema.split()).lower()
                migrated=("check(margin_usdt>0andmargin_usdt<=50)" in normalized)
                self.send_json({"ok":bool(row),"table_exists":bool(row),"margin_schema_max_50":migrated,
                    "trade_intent_rows":int(count),"legacy_table_present":bool(legacy),
                    "live_orders_enabled":(control["value"] if control else None),"orders_enabled":False})
            except Exception as e:
                self.send_json({"ok":False,"error":"DB_STATUS_READ_FAILED","orders_enabled":False})
            return
        if self.path=="/api/emergency/incidents":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            self.send_json({"ok":True,"incidents":list_emergency_incidents()}); return
        if self.path=="/api/trade/risk":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            self.send_json({"ok":True,"daily_risk":bot_daily_loss_status(),"orders_enabled":False}); return
        if self.path=="/api/trade/execution-status":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            env_enabled=os.environ.get("XTRA_LIVE_TRADING","").strip()=="1"
            db_enabled=get_live_order_switch()
            self.send_json({"ok":True,"execution_code_present":True,
                "environment_live_switch":env_enabled,"database_live_switch":db_enabled,
                "orders_enabled":bool(env_enabled and db_enabled),
                "order_submission_available":bool(env_enabled and db_enabled),
                "mode":"LIVE_DISABLED" if not (env_enabled and db_enabled) else "LIVE_SWITCHES_ENABLED",
                "note":"Status only; this endpoint never submits an exchange order."})
            return
        if self.path=="/api/trade/intents":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            self.send_json({"ok":True,"orders_enabled":get_live_order_switch(),"intents":list_trade_intents()}); return
        if self.path in ("/status","/api/status"):
            with LOCK: data=dict(STATE); data["orders_enabled"]=False
            self.send_json(data); return
        if self.path=="/api/signals/tracker":
            self.send_json({"ok":True,"items":list_signal_tracking(100),"orders_enabled":False}); return
        if self.path in ("/api/signals","/signals"):
            with LOCK: data={"last_scan":STATE["last_scan"],"last_error":STATE["last_error"],"exchanges":STATE["exchanges"],"scanning":STATE["scanning"],"scanning_enabled":STATE["scanning_enabled"],"scan_progress":dict(STATE.get("scan_progress") or {}),"orders_enabled":False}
            self.send_json(data); return
        self.send_response(404); self.end_headers()
    def log_message(self,fmt,*args): print("[http] "+(fmt%args),flush=True)


def emergency_close_unprotected_position(*, intent, position, reason):
    """Persist incident, request one exact-position close, and verify exchange state."""
    incident = trigger_unprotected_position_alert(intent=intent, position=position, reason=reason)
    try:
        import live_execution
        close = live_execution.close_exact_position(
            position, position_mode=int(position.get("positionMode") or configured_position_mode())
        )
        order = mexc_order_by_external_oid(position["symbol"], close["external_oid"])
        if not isinstance(order, dict) or str(order.get("externalOid") or "") != close["external_oid"]:
            return {**incident, "automatic_close": False, "close_status": "CLOSE_ORDER_NOT_RECONCILED"}
        if int(order.get("state", 0)) != 3 or float(order.get("dealVol") or 0) <= 0:
            return {**incident, "automatic_close": False, "close_status": "CLOSE_ORDER_NOT_FILLED_OR_UNCERTAIN"}
        remaining = [
            row for row in mexc_open_position_rows()
            if str(row.get("positionId") or "") == str(position.get("positionId"))
            and int(row.get("state", 1)) == 1 and float(row.get("holdVol") or 0) > 0
        ]
        if remaining:
            return {**incident, "automatic_close": False, "close_status": "POSITION_STILL_OPEN"}
        return {**incident, "automatic_close": True, "close_status": "POSITION_CLOSED_AND_VERIFIED"}
    except Exception as exc:
        return {**incident, "automatic_close": False,
                "close_status": "CLOSE_FAILED_OR_UNCERTAIN", "close_error": str(exc)[:120]}


if __name__=="__main__":
    init_trade_db()
    # Keep the persisted live-order switch fail-closed (default 0), but do not
    # overwrite an operator-controlled switch on every process restart. The
    # authenticated, per-intent execution route is installed; both independent
    # live switches must still be deliberately enabled before any order can send.
    import live_execution  # noqa: F401 - verify execution module is packaged at startup
    print("XTRA worker started; execution route installed; live-order switches remain fail-closed",flush=True)

    threading.Thread(target=scan_loop,daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0",PORT),Handler).serve_forever()