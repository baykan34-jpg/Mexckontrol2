#!/usr/bin/env python3
"""XTRA TRADE PRO - MEXC Futures bridge.
Read-only routes remain available. Live orders are separately gated and OFF by default.
Never expose API credentials to the WebView or commit them to source control.
"""
import hashlib, hmac, json, os, time, urllib.error, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://api.mexc.com"
HOST = "127.0.0.1"
PORT = int(os.environ.get("XTRA_PORT", "8765"))
LOCAL_TOKEN = os.environ.get("XTRA_LOCAL_TOKEN", "")
ACCESS = os.environ.get("MEXC_ACCESS_KEY", "")
SECRET = os.environ.get("MEXC_SECRET_KEY", "")
LIVE_ENABLED = os.environ.get("XTRA_LIVE_TRADING", "0") == "1"
MAX_POSITIONS = 5
MAX_LEVERAGE = 10
MAX_MARGIN_USDT = 25.0
class MexcError(Exception): pass

def signed_request(method, path, params=None):
    if not ACCESS or not SECRET: raise MexcError("MEXC API anahtarlari Termux ortaminda tanimli degil.")
    params = params or {}
    stamp = str(int(time.time()*1000))
    if method == "GET":
        query = urllib.parse.urlencode(sorted((k,str(v)) for k,v in params.items() if v is not None))
        payload = query
        url = BASE + path + (("?" + query) if query else "")
        data = None
    else:
        payload = json.dumps(params, separators=(",",":"), ensure_ascii=False)
        url = BASE + path
        data = payload.encode()
    sign = hmac.new(SECRET.encode(), (ACCESS+stamp+payload).encode(), hashlib.sha256).hexdigest()
    req = urllib.request.Request(url, data=data, method=method, headers={
        "ApiKey":ACCESS,"Request-Time":stamp,"Signature":sign,"Recv-Window":"5000",
        "Content-Type":"application/json","Language":"en-US","User-Agent":"XTRA-TRADE-PRO"
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as r: result=json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise MexcError("MEXC HTTP %s: %s"%(e.code,e.read().decode("utf-8","replace")[:400]))
    except Exception as e: raise MexcError("MEXC baglanti hatasi: "+str(e))
    if not isinstance(result,dict) or result.get("success") is not True:
        raise MexcError("MEXC API reddetti: "+json.dumps(result,ensure_ascii=False)[:500])
    return result.get("data")

def signed_get(path, params=None): return signed_request("GET",path,params)
def account_snapshot(): return signed_get("/api/v1/private/account/assets")
def positions_snapshot(): return signed_get("/api/v1/private/position/open_positions")
def open_orders_snapshot():
    return signed_get("/api/v1/private/order/list/open_orders", {"page_num":1,"page_size":100})

def records(value):
    if isinstance(value,list): return value
    if isinstance(value,dict):
        for key in ("resultList","list","items","data"):
            if isinstance(value.get(key),list): return value[key]
    return []

def public_contract(symbol):
    url=BASE+"/api/v1/contract/detail/country?symbol="+urllib.parse.quote(symbol)
    try:
        with urllib.request.urlopen(url,timeout=10) as r: obj=json.loads(r.read().decode())
    except Exception as e: raise MexcError("Kontrat bilgisi alinamadi: "+str(e))
    if not isinstance(obj,dict) or obj.get("success") is not True: raise MexcError("Kontrat bilgisi API tarafindan reddedildi.")
    d=obj.get("data")
    if isinstance(d,list): d=next((x for x in d if x.get("symbol")==symbol),None)
    if not isinstance(d,dict): raise MexcError("Kontrat bulunamadi.")
    return d

def place_user_order(body):
    # Hard safety lock: MEXC order placement stays disabled until post-fill
    # position-level TP/SL creation and verification, emergency close handling,
    # idempotency, and cloud-worker tests are implemented and audited.
    raise MexcError("Gercek emirler guvenlik kilidinde: pozisyon bazli TP/SL ve dolum sonrasi dogrulama henuz test edilmedi.")
    if isinstance(body, dict) and body.get("source") == "auto":
        raise MexcError("Otomatik emirler TP/SL dogrulamasi ve bulut motoru tamamlanana kadar kilitli.")
    if not LIVE_ENABLED: raise MexcError("Gercek emir modu Termux'ta kapali. XTRA_LIVE_TRADING=1 olmadan emir gonderilmez.")
    if not isinstance(body,dict) or body.get("confirm") is not True: raise MexcError("Kullanici onayi bulunamadi.")
    symbol=str(body.get("symbol","")).upper()
    if not symbol.endswith("_USDT") or len(symbol)>32: raise MexcError("Gecersiz USDT perpetual sembolu.")
    side=str(body.get("side","")).upper()
    if side not in ("LONG","SHORT"): raise MexcError("Yon LONG veya SHORT olmali.")
    margin=float(body.get("margin",0)); leverage=int(body.get("leverage",0))
    entry=float(body.get("entry",0)); sl=float(body.get("stopLoss",0)); tp=float(body.get("takeProfit",0))
    if not (0 < margin <= MAX_MARGIN_USDT): raise MexcError("Teminat 0 ile %.2f USDT arasinda olmali."%MAX_MARGIN_USDT)
    if not (1 <= leverage <= MAX_LEVERAGE): raise MexcError("Kaldirac 1-%d araliginda olmali."%MAX_LEVERAGE)
    if entry<=0 or sl<=0 or tp<=0: raise MexcError("Giris, stop-loss ve take-profit zorunludur.")
    if side=="LONG" and not (sl<entry<tp): raise MexcError("LONG icin Stop < Giris < Hedef olmali.")
    if side=="SHORT" and not (tp<entry<sl): raise MexcError("SHORT icin Hedef < Giris < Stop olmali.")
    # Server-side cap includes live positions and pending orders; UI cannot bypass it.
    pos=records(positions_snapshot())
    active=[p for p in pos if int(p.get("state",1) or 1)==1 and float(p.get("holdVol",0) or 0)>0]
    orders=records(open_orders_snapshot())
    opening=[o for o in orders if int(o.get("side",0) or 0) in (1,3)]
    if len(active)+len(opening)>=MAX_POSITIONS: raise MexcError("5 pozisyon/emir siniri dolu. Once birini kapat.")
    desired_position_type = 1 if side == "LONG" else 2
    if any(p.get("symbol")==symbol and int(p.get("positionType",0) or 0)==desired_position_type for p in active):
        raise MexcError("Bu coin ve yon icin zaten acik pozisyon var.")
    if any(o.get("symbol")==symbol and int(o.get("side",0) or 0)==(1 if side=="LONG" else 3) for o in opening):
        raise MexcError("Bu coin ve yon icin bekleyen acilis emri var.")
    c=public_contract(symbol)
    if c.get("apiAllowed") is not True or int(c.get("state",0) or 0)!=0: raise MexcError("Bu kontrat API islemi icin uygun degil.")
    if leverage<int(c.get("minLeverage",1)) or leverage>min(int(c.get("maxLeverage",MAX_LEVERAGE)),MAX_LEVERAGE):
        raise MexcError("Bu kontratin kaldirac siniri disinda.")
    # User screenshot confirms Cross margin + Hedge position mode.
    if int(c.get("positionOpenType",3) or 3) not in (2,3): raise MexcError("Bu kontrat Cross margin desteklemiyor; emir guvenlik icin reddedildi.")
    size=float(c.get("contractSize",0)); step=float(c.get("volUnit",0)); minvol=float(c.get("minVol",0))
    if size<=0 or step<=0: raise MexcError("Kontrat miktar kurallari okunamadi.")
    raw=(margin*leverage)/(entry*size)
    vol=int(raw/step)*step
    if vol<minvol: raise MexcError("Teminat bu kontratin minimum emir miktarina yetmiyor.")
    # Market order; entry is used for conservative quantity sizing and SL/TP validation.
    oid="XTRA"+uuid.uuid4().hex[:24]
    params={"symbol":symbol,"price":str(entry),"vol":str(vol),"leverage":leverage,
            "side":1 if side=="LONG" else 3,"type":5,"openType":2,
            "externalOid":oid,"stopLossPrice":str(sl),"takeProfitPrice":str(tp),
            "lossTrend":1,"profitTrend":1,"positionMode":1}
    result=signed_request("POST","/api/v1/private/order/create",params)
    return {"order":result,"symbol":symbol,"side":side,"volume":vol,"externalOid":oid,
            "warning":"Market emri gonderildi; dolum fiyati giris referansindan farkli olabilir."}

class Handler(BaseHTTPRequestHandler):
    def send_json(self,code,obj):
        raw=json.dumps(obj,ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Cache-Control","no-store"); self.send_header("Access-Control-Allow-Origin","*")
        self.send_header("Access-Control-Allow-Headers","Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods","GET, POST, OPTIONS")
        self.send_header("Content-Length",str(len(raw))); self.end_headers()
        if code!=204: self.wfile.write(raw)
    def authorized(self):
        return bool(LOCAL_TOKEN) and self.headers.get("Authorization")=="Bearer "+LOCAL_TOKEN
    def do_OPTIONS(self): self.send_json(204,{})
    def do_GET(self):
        if self.path=="/health":
            return self.send_json(200,{"ok":True,"service":"XTRA TRADE PRO MEXC bridge",
                "live_orders":LIVE_ENABLED,"max_positions":MAX_POSITIONS})
        if not self.authorized(): return self.send_json(401,{"ok":False,"error":"Local token invalid"})
        try:
            if self.path=="/account": return self.send_json(200,{"ok":True,"data":account_snapshot()})
            if self.path=="/positions": return self.send_json(200,{"ok":True,"data":positions_snapshot()})
            if self.path=="/snapshot": return self.send_json(200,{"ok":True,"account":account_snapshot(),"positions":positions_snapshot(),"live_orders":LIVE_ENABLED})
            if self.path=="/trade-status": return self.send_json(200,{"ok":True,"live_orders":LIVE_ENABLED,"max_positions":MAX_POSITIONS,"max_leverage":MAX_LEVERAGE,"max_margin":MAX_MARGIN_USDT})
            return self.send_json(404,{"ok":False,"error":"Not found"})
        except MexcError as e: return self.send_json(502,{"ok":False,"error":str(e)})
    def do_POST(self):
        if not self.authorized(): return self.send_json(401,{"ok":False,"error":"Local token invalid"})
        if self.path!="/order": return self.send_json(404,{"ok":False,"error":"Not found"})
        try:
            n=int(self.headers.get("Content-Length","0"))
            if n<=0 or n>8192: return self.send_json(400,{"ok":False,"error":"Invalid request size"})
            body=json.loads(self.rfile.read(n).decode("utf-8"))
            result=place_user_order(body)
            return self.send_json(200,{"ok":True,"data":result})
        except (ValueError,TypeError,json.JSONDecodeError) as e: return self.send_json(400,{"ok":False,"error":"Gecersiz emir bilgisi: "+str(e)})
        except MexcError as e: return self.send_json(400,{"ok":False,"error":str(e)})
    def log_message(self,fmt,*args): print("[bridge] "+(fmt%args))

def main():
    if not LOCAL_TOKEN: raise SystemExit("XTRA_LOCAL_TOKEN tanimlayin.")
    if not ACCESS or not SECRET: raise SystemExit("MEXC_ACCESS_KEY ve MEXC_SECRET_KEY tanimlayin.")
    server=ThreadingHTTPServer((HOST,PORT),Handler)
    print("XTRA TRADE PRO bridge: http://%s:%s | live=%s"%(HOST,PORT,LIVE_ENABLED))
    print("Gercek emir kapisi XTRA_LIVE_TRADING ile kontrol edilir; Cross + Hedge; en fazla 5 pozisyon; her emirde TP/SL zorunlu.")
    server.serve_forever()
if __name__=="__main__": main()
