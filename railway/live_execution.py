"""MEXC futures live execution primitives for XTRA TRADE PRO.

Live trading is deliberately opt-in via XTRA_LIVE_TRADING=1. This module
contains signed POST support, idempotent market entry, and position TP/SL
placement. Callers must reconcile fills and verify protection before enabling
the next entry. No credentials are stored in source.
"""
import hashlib
import hmac
import json
import os
import time
import urllib.request
import urllib.error
import uuid
from urllib.parse import urlencode, quote

BASE = "https://api.mexc.com"


class MexcExecutionError(RuntimeError):
    pass


def _credentials():
    key = os.environ.get("MEXC_ACCESS_KEY", "").strip()
    secret = os.environ.get("MEXC_SECRET_KEY", "").strip()
    if not key or not secret:
        raise MexcExecutionError("MEXC_API_KEYS_MISSING")
    return key, secret


def _signed_post(path, payload, timeout=12):
    """MEXC POST signature: HMAC_SHA256(secret, key + timestamp + JSON body)."""
    key, secret = _credentials()
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    ts = str(int(time.time() * 1000))
    signature = hmac.new(
        secret.encode(), (key + ts + body).encode(), hashlib.sha256
    ).hexdigest()
    req = urllib.request.Request(
        BASE + path,
        data=body.encode(),
        method="POST",
        headers={
            "ApiKey": key,
            "Request-Time": ts,
            "Signature": signature,
            "Recv-Window": "10000",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "XTRA-TRADE-PRO/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise MexcExecutionError("MEXC_HTTP_" + str(exc.code)) from exc
    except Exception as exc:
        # A timeout is an unknown outcome. The caller MUST reconcile externalOid
        # before any retry; never blindly repeat a market order.
        raise MexcExecutionError("MEXC_POST_OUTCOME_UNKNOWN") from exc
    if not isinstance(result, dict) or not result.get("success"):
        code = result.get("code", "UNKNOWN") if isinstance(result, dict) else "INVALID"
        raise MexcExecutionError("MEXC_ORDER_REJECTED_" + str(code))
    return result.get("data")



def _signed_get(path, params=None, timeout=12):
    """Signed MEXC private GET; query parameters are sorted before signing."""
    key, secret = _credentials()
    query = urlencode(sorted((str(k), str(v)) for k, v in (params or {}).items() if v is not None))
    ts = str(int(time.time() * 1000))
    signature = hmac.new(
        secret.encode(), (key + ts + query).encode(), hashlib.sha256
    ).hexdigest()
    url = BASE + path + (("?" + query) if query else "")
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "ApiKey": key,
            "Request-Time": ts,
            "Signature": signature,
            "Recv-Window": "10000",
            "Accept": "application/json",
            "User-Agent": "XTRA-TRADE-PRO/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raise MexcExecutionError("MEXC_HTTP_" + str(exc.code)) from exc
    except Exception as exc:
        raise MexcExecutionError("MEXC_GET_OUTCOME_UNKNOWN") from exc
    if not isinstance(result, dict) or not result.get("success"):
        code = result.get("code", "UNKNOWN") if isinstance(result, dict) else "INVALID"
        raise MexcExecutionError("MEXC_QUERY_REJECTED_" + str(code))
    return result.get("data")


def get_order_by_external_oid(symbol, external_oid):
    """Read-only order reconciliation lookup; never resubmits an uncertain order."""
    symbol = str(symbol).upper().strip()
    external_oid = str(external_oid).strip()
    if (not symbol.endswith("_USDT") or not symbol.replace("_", "").isalnum()
            or not external_oid.startswith("XTRA") or len(external_oid) > 32
            or not external_oid.isalnum()):
        raise MexcExecutionError("INVALID_ORDER_LOOKUP")
    path = "/api/v1/private/order/external/" + quote(symbol, safe="_") + "/" + quote(external_oid, safe="")
    return _signed_get(path)


def live_trading_enabled():
    return os.environ.get("XTRA_LIVE_TRADING", "").strip() == "1"


def submit_market_entry(symbol, side, volume, leverage=10, position_mode=1, external_oid=None):
    """Submit one market entry using the caller's persisted idempotency ID."""
    if not live_trading_enabled():
        raise MexcExecutionError("LIVE_TRADING_DISABLED")
    symbol = str(symbol).upper()
    side = str(side).upper()
    if not symbol.endswith("_USDT") or side not in ("LONG", "SHORT"):
        raise MexcExecutionError("INVALID_ENTRY")
    if float(volume) <= 0 or int(leverage) != 10 or int(position_mode) not in (1, 2):
        raise MexcExecutionError("INVALID_ORDER_SIZE_OR_MODE")
    external_oid = str(external_oid or ("XTRA" + uuid.uuid4().hex[:28])).strip()
    if not external_oid.startswith("XTRA") or len(external_oid) > 32 or not external_oid.isalnum():
        raise MexcExecutionError("INVALID_EXTERNAL_OID")
    payload = {
        "symbol": symbol,
        "price": "0",
        "vol": str(volume),
        "leverage": 10,
        "side": 1 if side == "LONG" else 3,
        "type": 5,
        "openType": 2,
        "externalOid": external_oid,
        "positionMode": int(position_mode),
    }
    data = _signed_post("/api/v1/private/order/create", payload)
    if not isinstance(data, dict) or not data.get("orderId"):
        raise MexcExecutionError("MEXC_ORDER_ID_MISSING")
    return {"order_id": str(data["orderId"]), "external_oid": external_oid}


def place_position_tpsl(position_id, volume, stop_loss, take_profit):
    """Attach market TP and SL to a specific, already-open position."""
    # Narrow manual-position protection gate; never enables market entries or closes.
    if (os.environ.get("XTRA_MANUAL_TPSL_ENABLED", "").strip() != "1"
            and not live_trading_enabled()):
        raise MexcExecutionError("MANUAL_TPSL_DISABLED")
    if int(position_id) <= 0 or float(volume) <= 0:
        raise MexcExecutionError("INVALID_POSITION")
    if float(stop_loss) <= 0 or float(take_profit) <= 0:
        raise MexcExecutionError("INVALID_TPSL")
    payload = {
        "positionId": int(position_id),
        "vol": str(volume),
        "lossTrend": 2,
        "profitTrend": 2,
        "stopLossPrice": str(stop_loss),
        "takeProfitPrice": str(take_profit),
        "volType": 2,
        "takeProfitType": 0,
        "takeProfitOrderPrice": "0",
        "stopLossType": 0,
        "stopLossOrderPrice": "0",
        "priceProtect": 1,
    }
    data = _signed_post("/api/v1/private/stoporder/place", payload)
    if not data:
        raise MexcExecutionError("MEXC_TPSL_RESPONSE_EMPTY")
    return data


def cancel_order_by_external_oid(symbol, external_oid):
    """Cancel only the exact persisted order; caller must re-query and verify final state."""
    if not live_trading_enabled():
        raise MexcExecutionError("LIVE_TRADING_DISABLED")
    symbol = str(symbol).upper().strip()
    external_oid = str(external_oid).strip()
    if (not symbol.endswith("_USDT") or not symbol.replace("_", "").isalnum()
            or not external_oid.startswith("XTRA") or len(external_oid) > 32
            or not external_oid.isalnum()):
        raise MexcExecutionError("INVALID_ORDER_CANCEL")
    data = _signed_post("/api/v1/private/order/cancel_with_external", {
        "symbol": symbol,
        "externalOid": external_oid,
    })
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
        raise MexcExecutionError("CANCEL_RESPONSE_AMBIGUOUS")
    result = data[0]
    if int(result.get("errorCode", -1)) != 0:
        raise MexcExecutionError("CANCEL_NOT_CONFIRMED")
    return {"order_id": str(result.get("orderId") or ""), "cancel_requested": True,
            "external_oid": external_oid}



def close_exact_position(position, position_mode=1, external_oid=None):
    """Submit a market close scoped to one verified live position.

    Hedge mode uses the positionId and opposite close side; MEXC does not
    accept reduceOnly in hedge mode. One-way mode additionally sets reduceOnly.
    This primitive deliberately does not retry or claim closure: callers must
    reconcile the returned externalOid and verify the position is gone.
    """
    if not live_trading_enabled():
        raise MexcExecutionError("LIVE_TRADING_DISABLED")
    if not isinstance(position, dict):
        raise MexcExecutionError("POSITION_REQUIRED")
    symbol = str(position.get("symbol") or "").upper().strip()
    try:
        position_id = int(position.get("positionId") or 0)
        position_type = int(position.get("positionType") or 0)
        state = int(position.get("state") or 0)
        volume = float(position.get("holdVol") or 0)
        open_type = int(position.get("openType") or 2)
        mode = int(position_mode)
    except (TypeError, ValueError):
        raise MexcExecutionError("INVALID_POSITION_DATA")
    if (not symbol.endswith("_USDT") or not symbol.replace("_", "").isalnum()
            or position_id <= 0 or position_type not in (1, 2)
            or state != 1 or volume <= 0 or open_type not in (1, 2)
            or mode not in (1, 2)):
        raise MexcExecutionError("INVALID_OR_NOT_OPEN_POSITION")
    oid = str(external_oid or ("XTRA" + uuid.uuid4().hex[:28])).strip()
    if not oid.startswith("XTRA") or len(oid) > 32 or not oid.isalnum():
        raise MexcExecutionError("INVALID_EXTERNAL_OID")
    payload = {
        "symbol": symbol,
        "price": "0",
        "vol": str(position.get("holdVol")),
        "side": 4 if position_type == 1 else 2,
        "type": 5,
        "openType": open_type,
        "positionId": position_id,
        "externalOid": oid,
        "positionMode": mode,
    }
    if mode == 2:
        payload["reduceOnly"] = True
    data = _signed_post("/api/v1/private/order/create", payload)
    if not isinstance(data, dict) or not data.get("orderId"):
        raise MexcExecutionError("MEXC_CLOSE_ORDER_ID_MISSING")
    return {"order_id": str(data["orderId"]), "external_oid": oid,
            "position_id": str(position_id), "close_requested": True,
            "verify_position_closed": True}
