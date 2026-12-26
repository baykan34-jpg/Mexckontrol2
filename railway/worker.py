#!/usr/bin/env python3
"""XTRA TRADE PRO cloud market scanner. Public market data only; no order routes."""
import json, os, threading, time, urllib.request, urllib.parse, math, sqlite3, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from datetime import datetime, timezone

PORT=int(os.environ.get("PORT","8080"))
INTERVAL=int(os.environ.get("SCAN_INTERVAL_SECONDS","90"))
SCAN_LIMIT=max(10,min(60,int(os.environ.get("SCAN_LIMIT","40"))))
LOCK=threading.Lock()
STATE={"ok":True,"worker":"market_scanner","orders_enabled":False,"scanning":False,"last_scan":None,"last_error":None,"exchanges":{}}

def get_json(url, timeout=12):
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

def signal_from_closes(symbol, closes, price, change, volume):
    if len(closes)<55:return None
    e20=ema(closes,20); e50=ema(closes,50); rv=rsi(closes); mv=macd(closes)
    prev=closes[-2]
    score=0; side="NEUTRAL"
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
    if price>prev: score+=10
    elif price<prev: score-=10
    if change>0: score+=10
    elif change<0: score-=10
    if score>=35: side="LONG"
    elif score<=-35: side="SHORT"
    return {"symbol":symbol,"side":side,"score":abs(score),"price":price,"change24h":change,"rsi":round(rv,2) if rv is not None else None,"ema20":e20,"ema50":e50,"macd":mv,"volume24h":volume}

def scan_mexc():
    raw=get_json("https://api.mexc.com/api/v1/contract/ticker")
    rows=raw.get("data") or []
    rows=[x for x in rows if x.get("symbol","").endswith("_USDT")]
    rows.sort(key=lambda x:float(x.get("amount24") or 0),reverse=True)
    results=[]
    for t in rows[:SCAN_LIMIT]:
        sym=t["symbol"]
        try:
            q=urllib.parse.urlencode({"interval":"Min15"})
            k=get_json("https://api.mexc.com/api/v1/contract/kline/"+urllib.parse.quote(sym,safe="_")+"?"+q)
            d=k.get("data") or {}; closes=[float(x) for x in d.get("close",[])]
            price=float(t.get("lastPrice") or 0); change=float(t.get("riseFallRate") or 0)*100
            sig=signal_from_closes(sym,closes,price,change,float(t.get("amount24") or 0))
            if sig: results.append(sig)
        except Exception: continue
        time.sleep(0.12)
    results.sort(key=lambda x:x["score"],reverse=True)
    return {"scanned":len(results),"longs":[x for x in results if x["side"]=="LONG"],"shorts":[x for x in results if x["side"]=="SHORT"],"all":results}

def scan_binance():
    tickers=get_json("https://fapi.binance.com/fapi/v1/ticker/24hr")
    rows=[x for x in tickers if x.get("symbol","").endswith("USDT")]
    rows.sort(key=lambda x:float(x.get("quoteVolume") or 0),reverse=True)
    results=[]
    for t in rows[:SCAN_LIMIT]:
        sym=t["symbol"]
        try:
            params=urllib.parse.urlencode({"symbol":sym,"interval":"15m","limit":100})
            candles=get_json("https://fapi.binance.com/fapi/v1/klines?"+params)
            closes=[float(x[4]) for x in candles]
            sig=signal_from_closes(sym,closes,float(t.get("lastPrice") or 0),float(t.get("priceChangePercent") or 0),float(t.get("quoteVolume") or 0))
            if sig: results.append(sig)
        except Exception: continue
        time.sleep(0.08)
    results.sort(key=lambda x:x["score"],reverse=True)
    return {"scanned":len(results),"longs":[x for x in results if x["side"]=="LONG"],"shorts":[x for x in results if x["side"]=="SHORT"],"all":results}

def scan_loop():
    while True:
        with LOCK: STATE["scanning"]=True
        errors=[]
        for name,fn in (("mexc",scan_mexc),("binance",scan_binance)):
            try:
                result=fn()
                with LOCK: STATE["exchanges"][name]=result
            except Exception as e: errors.append(name+": "+str(e)[:180])
        with LOCK:
            STATE["last_scan"]=datetime.now(timezone.utc).isoformat()
            STATE["last_error"]="; ".join(errors) if errors else None
            STATE["scanning"]=False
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
    """Signed MEXC Futures POST; kept separate from public routes."""
    key=os.environ.get("MEXC_ACCESS_KEY","").strip()
    secret=os.environ.get("MEXC_SECRET_KEY","").strip()
    if not key or not secret: raise RuntimeError("MEXC_API_KEYS_MISSING")
    body=json.dumps(payload,separators=(",",":"),ensure_ascii=False)
    ts=str(int(time.time()*1000))
    sig=hmac.new(secret.encode(),(key+ts+body).encode(),hashlib.sha256).hexdigest()
    req=urllib.request.Request("https://api.mexc.com"+path,data=body.encode(),method="POST",
        headers={"ApiKey":key,"Request-Time":ts,"Signature":sig,"Recv-Window":"10000",
                 "Content-Type":"application/json","User-Agent":"XTRA-TRADE-PRO/1.0","Accept":"application/json"})
    with urllib.request.urlopen(req,timeout=12) as r: data=json.loads(r.read().decode())
    if not data.get("success"): raise RuntimeError("MEXC_API_REJECTED_"+str(data.get("code","unknown")))
    return data.get("data")

def mexc_contract_sizing(symbol, margin_usdt=25, leverage=10):
    """Read-only contract validation and conservative market-order volume estimate."""
    from decimal import Decimal, ROUND_DOWN
    meta=get_json("https://api.mexc.com/api/v1/contract/detail/country?"+urlencode({"symbol":symbol}))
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
    tick=get_json("https://api.mexc.com/api/v1/contract/ticker?"+urlencode({"symbol":symbol}))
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
MAX_MARGIN_USDT=25.0
MAX_LEVERAGE=10
MAX_OPEN_POSITIONS=5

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
            margin_usdt REAL NOT NULL CHECK(margin_usdt=25),
            leverage INTEGER NOT NULL CHECK(leverage=10),
            status TEXT NOT NULL CHECK(status IN
              ('PREFLIGHTED','AWAITING_CONFIRMATION','SUBMITTING','FILLED','PROTECTED','FAILED','CANCELLED')),
            external_oid TEXT UNIQUE, order_id TEXT, position_id TEXT,
            entry_price REAL, stop_loss REAL, take_profit REAL,
            error_code TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS system_controls(
            key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        con.execute("INSERT OR IGNORE INTO system_controls(key,value,updated_at) VALUES('live_orders_enabled','0',?)",
                    (datetime.now(timezone.utc).isoformat(),))

def create_trade_intent(symbol,side,idempotency_key,stop_loss=None,take_profit=None):
    symbol=str(symbol).upper(); side=str(side).upper(); idem=str(idempotency_key).strip()
    if not symbol.endswith("_USDT") or not symbol.replace("_","").isalnum() or len(symbol)>40:
        raise ValueError("INVALID_MEXC_CONTRACT")
    if side not in ("LONG","SHORT"): raise ValueError("INVALID_SIDE")
    if len(idem)<12 or len(idem)>100: raise ValueError("IDEMPOTENCY_KEY_REQUIRED")
    now=datetime.now(timezone.utc).isoformat()
    intent_id=str(uuid.uuid4()); external_oid="XTRA"+uuid.uuid4().hex[:28]
    with DB_LOCK, db_connect() as con:
        existing=con.execute("SELECT * FROM trade_intents WHERE idempotency_key=?",(idem,)).fetchone()
        if existing:
            if existing["symbol"]!=symbol or existing["side"]!=side:
                raise ValueError("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_TRADE")
            return dict(existing),False
        con.execute("""INSERT INTO trade_intents
            (id,idempotency_key,symbol,side,margin_usdt,leverage,status,external_oid,stop_loss,take_profit,created_at,updated_at)
            VALUES(?,?,?,?,25,10,'AWAITING_CONFIRMATION',?,?,?,?,?)""",
            (intent_id,idem,symbol,side,external_oid,stop_loss,take_profit,now,now))
        row=con.execute("SELECT * FROM trade_intents WHERE id=?",(intent_id,)).fetchone()
        return dict(row),True

TRADE_TRANSITIONS={
    "AWAITING_CONFIRMATION":{"PREFLIGHTED","CANCELLED"},
    "PREFLIGHTED":{"AWAITING_CONFIRMATION","SUBMITTING","FAILED","CANCELLED"},
    "SUBMITTING":{"FILLED","FAILED"},
    "FILLED":{"PROTECTED","FAILED"},
    "PROTECTED":set(),"FAILED":set(),"CANCELLED":set()
}

def transition_trade_intent(intent_id,new_status,*,error_code=None,order_id=None,position_id=None,entry_price=None):
    """Atomic, monotonic state transition. Live submission remains separately fail-closed."""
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

def list_trade_intents(limit=20):
    limit=max(1,min(100,int(limit)))
    with DB_LOCK, db_connect() as con:
        rows=con.execute("SELECT id,symbol,side,margin_usdt,leverage,status,order_id,position_id,entry_price,stop_loss,take_profit,error_code,created_at,updated_at FROM trade_intents ORDER BY created_at DESC LIMIT ?",(limit,)).fetchall()
        return [dict(x) for x in rows]

def get_live_order_switch():
    with DB_LOCK, db_connect() as con:
        row=con.execute("SELECT value FROM system_controls WHERE key='live_orders_enabled'").fetchone()
        return bool(row and row["value"]=="1")

def disable_live_orders(reason="MANUAL_OR_SAFETY_STOP"):
    now=datetime.now(timezone.utc).isoformat()
    with DB_LOCK, db_connect() as con:
        con.execute("INSERT INTO system_controls(key,value,updated_at) VALUES('live_orders_enabled','0',?) ON CONFLICT(key) DO UPDATE SET value='0',updated_at=excluded.updated_at",(now,))
        con.execute("INSERT OR IGNORE INTO system_controls(key,value,updated_at) VALUES('last_kill_reason',?,?)",(str(reason)[:120],now))

def mexc_order_by_external_oid(symbol, external_oid):
    """Read-only reconciliation lookup after an uncertain order response."""
    if not symbol.endswith("_USDT") or not external_oid or len(external_oid)>64:
        raise ValueError("INVALID_ORDER_LOOKUP")
    return mexc_private_get("/api/v1/private/order/external/"+urllib.parse.quote(symbol,safe="_")+"/"+urllib.parse.quote(external_oid,safe=""))

def find_position_for_fill(symbol, side, order):
    """Match a filled open order to exactly one live position."""
    if not isinstance(order,dict) or int(order.get("state",0))!=3:
        return None
    if float(order.get("dealVol") or 0)<=0 or float(order.get("dealAvgPrice") or 0)<=0:
        return None
    positions=mexc_private_get("/api/v1/private/position/open_positions") or []
    want_type=1 if side=="LONG" else 2
    order_pid=str(order.get("positionId") or "")
    matches=[p for p in positions if str(p.get("symbol","")).upper()==symbol
             and int(p.get("positionType",0))==want_type
             and int(p.get("state",1))==1
             and (not order_pid or str(p.get("positionId"))==order_pid)]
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

def execute_confirmed_trade(intent_id, confirmation_id):
    """Live executor. Requires global kill switch and an explicit per-intent confirmation."""
    if not confirmation_id or len(str(confirmation_id))<16:
        raise ValueError("EXPLICIT_CONFIRMATION_REQUIRED")
    if not get_live_order_switch():
        raise RuntimeError("LIVE_ORDERS_KILL_SWITCH_OFF")
    with DB_LOCK, db_connect() as con:
        row=con.execute("SELECT * FROM trade_intents WHERE id=?",(str(intent_id),)).fetchone()
        if not row: raise ValueError("TRADE_INTENT_NOT_FOUND")
        intent=dict(row)
    if intent["status"]!="PREFLIGHTED":
        raise ValueError("TRADE_NOT_PREFLIGHTED")
    if not intent.get("stop_loss") or not intent.get("take_profit"):
        raise ValueError("TP_SL_REQUIRED")
    sizing=mexc_contract_sizing(intent["symbol"],25,10)
    side=1 if intent["side"]=="LONG" else 3
    payload={"symbol":intent["symbol"],"price":0,"vol":sizing["volume"],
             "leverage":10,"side":side,"type":5,"openType":2,
             "externalOid":intent["external_oid"],"positionMode":configured_position_mode()}
    transition_trade_intent(intent_id,"SUBMITTING")
    try:
        try:
            response=mexc_private_post("/api/v1/private/order/create",payload)
            order_id=str((response or {}).get("orderId") or "")
        except Exception:
            # A timeout may still have placed the order. Reconcile by unique externalOid; never blindly resubmit.
            found=mexc_order_by_external_oid(intent["symbol"],intent["external_oid"])
            order_id=str((found or {}).get("orderId") or "")
            if not order_id: raise RuntimeError("ORDER_SUBMISSION_UNCERTAIN_MANUAL_RECONCILIATION_REQUIRED")
        if not order_id: raise RuntimeError("MEXC_ORDER_ID_MISSING")
        order=None
        for _ in range(12):
            order=mexc_private_get("/api/v1/private/order/get/"+urllib.parse.quote(order_id,safe=""))
            if isinstance(order,dict) and int(order.get("state",0)) in (3,4,5): break
            time.sleep(1)
        if not isinstance(order,dict) or int(order.get("state",0))!=3:
            raise RuntimeError("ORDER_NOT_CONFIRMED_FILLED")
        position=find_position_for_fill(intent["symbol"],intent["side"],order)
        if not position: raise RuntimeError("FILLED_ORDER_POSITION_NOT_UNIQUELY_IDENTIFIED")
        tp_payload=build_position_tpsl_payload(position,intent["stop_loss"],intent["take_profit"])
        tp_result=mexc_private_post("/api/v1/private/stoporder/place",tp_payload)
        if isinstance(tp_result,list):
            if not tp_result or any(int(x.get("errorCode",0))!=0 for x in tp_result if isinstance(x,dict)):
                raise RuntimeError("MEXC_TPSL_REJECTED")
        verify=verify_position_tpsl(position,intent["stop_loss"],intent["take_profit"])
        if not verify.get("verified"):
            raise RuntimeError("POSITION_TPSL_NOT_VERIFIED_MANUAL_INTERVENTION_REQUIRED")
        transition_trade_intent(intent_id,"FILLED",order_id=order_id,position_id=str(position["positionId"]),entry_price=float(order.get("dealAvgPrice") or 0))
        result=transition_trade_intent(intent_id,"PROTECTED")
        return {"ok":True,"status":"PROTECTED","intent":result,"order_id":order_id,"position_id":str(position["positionId"]),"entry_price":order.get("dealAvgPrice"),"volume":order.get("dealVol"),"tpsl":verify}
    except Exception as exc:
        # Any uncertainty after submission is a hard stop. Never retry or open another position
        # until the account is reconciled by an operator.
        disable_live_orders("EXECUTION_FAILURE_REQUIRES_RECONCILIATION")
        try:
            transition_trade_intent(intent_id,"FAILED",error_code=str(exc)[:120],order_id=locals().get("order_id"))
        except Exception:
            pass
        raise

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

def validate_new_position_candidate(symbol, positions):
    """Pure fail-closed gate: any same-symbol position blocks both LONG and SHORT."""
    symbol=str(symbol or "").upper()
    active=active_open_positions(positions)
    if len(active)>=MAX_OPEN_POSITIONS:
        return {"ok":False,"error":"MAX_5_POSITIONS_REACHED","open_positions":len(active)}
    if any(str(p.get("symbol","")).upper()==symbol for p in active):
        return {"ok":False,"error":"POSITION_ALREADY_OPEN_FOR_SYMBOL","open_positions":len(active)}
    return {"ok":True,"open_positions":len(active)}

def trade_preflight(body):
    """Validate a proposed first test without placing any order."""
    if not isinstance(body,dict): return {"ok":False,"error":"INVALID_BODY"}
    symbol=str(body.get("symbol","")).upper()
    side=str(body.get("side","")).upper()
    if not symbol.endswith("_USDT") or len(symbol)>40 or not symbol.replace("_","").isalnum():
        return {"ok":False,"error":"INVALID_MEXC_CONTRACT"}
    if side not in ("LONG","SHORT"): return {"ok":False,"error":"INVALID_SIDE"}
    if body.get("margin") not in (25,25.0,"25") or body.get("leverage") not in (10,10.0,"10"):
        return {"ok":False,"error":"FIRST_TEST_LIMIT_IS_25_USDT_10X"}
    if not os.environ.get("MEXC_ACCESS_KEY") or not os.environ.get("MEXC_SECRET_KEY"):
        return {"ok":False,"error":"MEXC_API_KEYS_MISSING"}
    try:
        position_mode=configured_position_mode()
        assets=mexc_private_get("/api/v1/private/account/assets")
        positions=mexc_private_get("/api/v1/private/position/open_positions")
        stops=mexc_private_get("/api/v1/private/stoporder/open_orders")
        positions=active_open_positions(positions)
        position_gate=validate_new_position_candidate(symbol,positions)
        if not position_gate.get("ok"): return position_gate
        usdt=[a for a in (assets or []) if str(a.get("currency","")).upper()=="USDT"]
        if not usdt: return {"ok":False,"error":"USDT_ASSET_NOT_FOUND"}
        sizing=mexc_contract_sizing(symbol,25,10)
        sl=float(body.get("stop_loss") or 0); tp=float(body.get("take_profit") or 0); px=float(sizing["price"])
        if sl<=0 or tp<=0: return {"ok":False,"error":"STOP_LOSS_AND_TAKE_PROFIT_REQUIRED"}
        if side=="LONG" and not sl<px<tp: return {"ok":False,"error":"LONG_STOP_TARGET_DIRECTION_INVALID","reference_price":px}
        if side=="SHORT" and not tp<px<sl: return {"ok":False,"error":"SHORT_STOP_TARGET_DIRECTION_INVALID","reference_price":px}
        return {"ok":True,"orders_enabled":False,"order_sent":False,
                "symbol":symbol,"side":side,"margin_usdt":25,"leverage":10,
                "open_type":"CROSS","position_mode":position_mode,"sizing":sizing,
                "open_positions":len(positions),"open_tpsl_orders":len(stops or []),
                "account_authenticated":True,"note":"Read-only sizing preflight; no order was sent."}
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
                str(body.get("idempotency_key","")),float(body.get("stop_loss",0)),float(body.get("take_profit",0)))
            if intent["status"]=="AWAITING_CONFIRMATION":
                intent=transition_trade_intent(intent["id"],"PREFLIGHTED")
            self.send_json({"ok":True,"intent":intent,"created":created,
                "orders_enabled":False,"order_sent":False,
                "message":"Ön kontrol tamamlandı. Canlı emir kilidi kapalı; emir gönderilmedi."})
        except Exception as e:
            self.send_json({"ok":False,"orders_enabled":False,"order_sent":False,"error":str(e)[:120]})
    def do_GET(self):
        if self.path=="/health":
            self.send_json({"ok":True,"service":"xtra-trade-pro","worker":"market_scanner","orders_enabled":False}); return
        if self.path=="/api/mexc/connection":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"authenticated":false,"error":"APP_AUTH_REQUIRED"}'); return
            self.send_json(mexc_connection_probe()); return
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
        if self.path=="/api/trade/intents":
            if not app_authorized(self.headers):
                self.send_response(401); self.send_header("Content-Type","application/json"); self.end_headers()
                self.wfile.write(b'{"ok":false,"error":"APP_AUTH_REQUIRED"}'); return
            self.send_json({"ok":True,"orders_enabled":get_live_order_switch(),"intents":list_trade_intents()}); return
        if self.path in ("/status","/api/status"):
            with LOCK: data=dict(STATE); data["orders_enabled"]=False
            self.send_json(data); return
        if self.path in ("/api/signals","/signals"):
            with LOCK: data={"last_scan":STATE["last_scan"],"last_error":STATE["last_error"],"exchanges":STATE["exchanges"],"orders_enabled":False}
            self.send_json(data); return
        self.send_response(404); self.end_headers()
    def log_message(self,fmt,*args): print("[http] "+(fmt%args),flush=True)

if __name__=="__main__":
    init_trade_db()
    disable_live_orders("LIVE_EXECUTION_NOT_IMPLEMENTED")

    threading.Thread(target=scan_loop,daemon=True).start()
    print("XTRA cloud scanner started; real orders disabled",flush=True)
    ThreadingHTTPServer(("0.0.0.0",PORT),Handler).serve_forever()
