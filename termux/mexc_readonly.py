#!/usr/bin/env python3
"""XTRA TRADE PRO - MEXC Futures read-only bridge.
No order endpoints are implemented in this module.
Run in Termux after setting MEXC_ACCESS_KEY and MEXC_SECRET_KEY.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = "https://api.mexc.com"
HOST = "127.0.0.1"
PORT = int(os.environ.get("XTRA_PORT", "8765"))
LOCAL_TOKEN = os.environ.get("XTRA_LOCAL_TOKEN", "")
ACCESS = os.environ.get("MEXC_ACCESS_KEY", "")
SECRET = os.environ.get("MEXC_SECRET_KEY", "")


class MexcError(Exception):
    pass


def signed_get(path, params=None):
    if not ACCESS or not SECRET:
        raise MexcError("MEXC API anahtarlari Termux ortam degiskenlerinde tanimli degil.")
    params = params or {}
    clean = {k: str(v) for k, v in params.items() if v is not None}
    query = urllib.parse.urlencode(sorted(clean.items()))
    timestamp = str(int(time.time() * 1000))
    target = ACCESS + timestamp + query
    signature = hmac.new(SECRET.encode(), target.encode(), hashlib.sha256).hexdigest()
    url = BASE + path + (("?" + query) if query else "")
    req = urllib.request.Request(url, headers={
        "ApiKey": ACCESS,
        "Request-Time": timestamp,
        "Signature": signature,
        "Recv-Window": "5000",
        "Content-Type": "application/json",
        "Language": "en-US",
        "User-Agent": "XTRA-TRADE-PRO/readonly"
    })
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        raise MexcError("MEXC HTTP %s: %s" % (exc.code, detail))
    except Exception as exc:
        raise MexcError("MEXC baglanti hatasi: " + str(exc))
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise MexcError("MEXC API istegi basarisiz: " + json.dumps(payload, ensure_ascii=False)[:700])
    return payload.get("data")


def account_snapshot():
    # Read-only permission required by MEXC Futures API.
    return signed_get("/api/v1/private/account/assets")


def positions_snapshot():
    # Read-only permission required by MEXC Futures API.
    return signed_get("/api/v1/private/position/open_positions")


class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self):
        self.send_json(204, {})

    def do_GET(self):
        if self.path == "/health":
            return self.send_json(200, {
                "ok": True, "service": "XTRA TRADE PRO MEXC read-only",
                "live_orders": False, "host": HOST, "port": PORT
            })
        if not LOCAL_TOKEN or self.headers.get("Authorization") != "Bearer " + LOCAL_TOKEN:
            return self.send_json(401, {"ok": False, "error": "Local token missing or invalid"})
        try:
            if self.path == "/account":
                return self.send_json(200, {"ok": True, "data": account_snapshot()})
            if self.path == "/positions":
                return self.send_json(200, {"ok": True, "data": positions_snapshot()})
            if self.path == "/snapshot":
                return self.send_json(200, {
                    "ok": True, "account": account_snapshot(),
                    "positions": positions_snapshot(), "live_orders": False
                })
            return self.send_json(404, {"ok": False, "error": "Not found"})
        except MexcError as exc:
            return self.send_json(502, {"ok": False, "error": str(exc)})

    def log_message(self, fmt, *args):
        print("[bridge] " + (fmt % args))


def main():
    if not LOCAL_TOKEN:
        raise SystemExit("Guvenlik icin XTRA_LOCAL_TOKEN tanimlayin.")
    if not ACCESS or not SECRET:
        raise SystemExit("MEXC_ACCESS_KEY ve MEXC_SECRET_KEY tanimlayin.")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("XTRA TRADE PRO read-only bridge: http://%s:%s" % (HOST, PORT))
    print("Gercek emir API'leri bu surumde bulunmaz; yalnizca hesap/pozisyon okur.")
    server.serve_forever()


if __name__ == "__main__":
    main()
