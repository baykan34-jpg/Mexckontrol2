"""Fail-closed orchestration for one already-claimed XTRA trade intent.

The production worker calls this flow only behind independent environment and
database live-order switches plus an explicit authenticated execution request.
Exchange operations remain injectable for deterministic tests.
"""
from typing import Callable, Any


def _handle_unprotected(callback, intent, position, reason):
    """Invoke an injected emergency hook; never pretend an unprotected position is safe."""
    if callback is None:
        return {"triggered": False, "reason": "EMERGENCY_HANDLER_NOT_CONFIGURED"}
    try:
        result = callback(intent=intent, position=position, reason=reason)
        return {"triggered": True, "result": result}
    except Exception as exc:
        return {"triggered": False, "reason": "EMERGENCY_HANDLER_FAILED",
                "error": str(exc)[:120]}


def execute_claimed_intent(
    intent: dict,
    *,
    calculate_volume: Callable[..., dict],
    submit_entry: Callable[..., dict],
    lookup_order: Callable[..., dict | None],
    find_position: Callable[..., dict | None],
    place_tpsl: Callable[..., Any],
    verify_tpsl: Callable[..., dict],
    mark_filled: Callable[..., Any],
    mark_protected: Callable[..., Any],
    cancel_entry: Callable[..., Any] | None = None,
    on_unprotected: Callable[..., Any] | None = None,
    mark_failed: Callable[..., Any] | None = None,
) -> dict:
    """Submit once, reconcile uncertain outcomes, and protect the full live position.

    A missing/ambiguous order outcome is left unresolved (SUBMITTING); the caller
    must not retry. An open but unprotected position is reported explicitly and
    left in FILLED for operator intervention, never falsely marked PROTECTED.
    """
    required = ("id", "symbol", "side", "external_oid", "stop_loss", "take_profit")
    if not isinstance(intent, dict) or any(intent.get(k) in (None, "") for k in required):
        return {"ok": False, "status": "INVALID_INTENT"}
    if intent.get("status") != "SUBMITTING":
        return {"ok": False, "status": "INTENT_NOT_CLAIMED"}

    try:
        # Respect the persisted per-intent margin; never silently size every
        # trade at a hard-coded 25 USDT when preflight approved another cap.
        margin = float(intent.get("margin_usdt", 25))
        leverage = int(intent.get("leverage", 10))
        if not (0 < margin <= 50) or leverage != 10:
            return {"ok": False, "status": "RISK_LIMIT_INVALID", "retry_allowed": False}
        sizing = calculate_volume(intent["symbol"], margin, leverage)
        volume = sizing.get("volume") if isinstance(sizing, dict) else None
        if volume in (None, "", "0", 0):
            return {"ok": False, "status": "CONTRACT_SIZING_FAILED", "retry_allowed": False}
        try:
            submitted = submit_entry(
                symbol=intent["symbol"], side=intent["side"],
                volume=volume, leverage=10, position_mode=intent.get("position_mode", 1),
                external_oid=intent["external_oid"],
            )
            order_id = str(submitted["order_id"])
            order = lookup_order(intent["symbol"], intent["external_oid"])
        except Exception:
            # Never blindly retry a market order after a timeout or ambiguous reply.
            order = lookup_order(intent["symbol"], intent["external_oid"])
            if not isinstance(order, dict):
                return {"ok": False, "status": "SUBMISSION_OUTCOME_UNKNOWN", "retry_allowed": False}
            order_id = str(order.get("orderId") or order.get("id") or "")
        if not isinstance(order, dict):
            return {"ok": False, "status": "ORDER_NOT_RECONCILED", "retry_allowed": False}
        exchange_state = int(order.get("state", 0))
        deal_volume = float(order.get("dealVol") or 0)
        avg_price = float(order.get("dealAvgPrice") or 0)
        if exchange_state not in (2, 3) or deal_volume <= 0 or avg_price <= 0:
            return {"ok": False, "status": "ORDER_NOT_FILLED_OR_FILL_DATA_INVALID",
                    "retry_allowed": False, "order_id": order_id,
                    "exchange_state": exchange_state}
        # Partial fills must be protected at their actual live position size.
        # A zero-fill or cancelled order remains unresolved for operator review.
        position = find_position(intent["symbol"], intent["side"], order)
        if not isinstance(position, dict) or float(position.get("holdVol") or 0) <= 0:
            return {"ok": False, "status": "POSITION_NOT_UNIQUELY_RECONCILED",
                    "order_id": order_id, "retry_allowed": False}
        position_volume = float(position["holdVol"])
        mark_filled(order_id=order_id, position_id=str(position["positionId"]),
                    entry_price=float(position.get("holdAvgPrice") or avg_price))
        if exchange_state == 2:
            # Cancel only this persisted externalOid, then re-query the exchange.
            # A cancel acknowledgement is not proof that the order is terminal.
            if cancel_entry is None:
                emergency = _handle_unprotected(
                    on_unprotected, intent, position, "PARTIAL_ORDER_CANCEL_HANDLER_MISSING"
                )
                return {"ok": False, "status": "PARTIAL_ORDER_CANCEL_HANDLER_MISSING",
                        "order_id": order_id, "position_id": str(position["positionId"]),
                        "volume": position_volume, "emergency_action": emergency,
                        "retry_allowed": False}
            try:
                cancel_entry(intent["symbol"], intent["external_oid"])
                order = lookup_order(intent["symbol"], intent["external_oid"])
                if not isinstance(order, dict) or int(order.get("state", 0)) not in (3, 4):
                    emergency = _handle_unprotected(
                        on_unprotected, intent, position, "PARTIAL_ORDER_CANCEL_NOT_VERIFIED"
                    )
                    return {"ok": False, "status": "PARTIAL_ORDER_CANCEL_NOT_VERIFIED",
                            "order_id": order_id, "position_id": str(position["positionId"]),
                            "volume": position_volume, "emergency_action": emergency,
                            "retry_allowed": False}
                exchange_state = int(order["state"])
                # Re-read the uniquely matched position after terminal order state.
                position = find_position(intent["symbol"], intent["side"], order)
                if not isinstance(position, dict) or float(position.get("holdVol") or 0) <= 0:
                    # Terminal cancellation plus no open position is a resolved no-fill outcome.
                    if exchange_state == 4 and mark_failed is not None:
                        mark_failed(error_code="CANCELLED_WITH_NO_OPEN_POSITION")
                        return {"ok": True, "status": "CANCELLED_NO_POSITION",
                                "order_id": order_id, "retry_allowed": True}
                    return {"ok": False, "status": "POSITION_NOT_UNIQUELY_RECONCILED_AFTER_CANCEL",
                            "retry_allowed": False}
                position_volume = float(position["holdVol"])
                order_id = str(order.get("orderId") or order.get("id") or order_id)
            except Exception as exc:
                emergency = _handle_unprotected(
                    on_unprotected, intent, position, "PARTIAL_ORDER_CANCEL_ERROR"
                )
                return {"ok": False, "status": "PARTIAL_ORDER_CANCEL_ERROR",
                        "error": str(exc)[:120], "emergency_action": emergency,
                        "retry_allowed": False}
        try:
            place_tpsl(position_id=int(position["positionId"]), volume=position_volume,
                       stop_loss=float(intent["stop_loss"]), take_profit=float(intent["take_profit"]))
            verified = verify_tpsl(position, float(intent["stop_loss"]), float(intent["take_profit"]))
        except Exception as exc:
            emergency = _handle_unprotected(on_unprotected, intent, position, str(exc)[:120])
            return {"ok": False, "status": "UNPROTECTED_POSITION",
                    "position_id": str(position["positionId"]), "volume": position_volume,
                    "error": str(exc)[:120], "emergency_action": emergency, "retry_allowed": False}
        if not isinstance(verified, dict) or not verified.get("verified"):
            emergency = _handle_unprotected(on_unprotected, intent, position, "TP_SL_VERIFICATION_FAILED")
            return {"ok": False, "status": "UNPROTECTED_POSITION",
                    "position_id": str(position["positionId"]), "volume": position_volume,
                    "verification": verified, "emergency_action": emergency, "retry_allowed": False}
        mark_protected()
        return {"ok": True, "status": "PROTECTED", "order_id": order_id,
                "position_id": str(position["positionId"]), "volume": position_volume,
                "entry_price": float(position.get("holdAvgPrice") or avg_price)}
    except Exception as exc:
        return {"ok": False, "status": "EXECUTION_FLOW_ERROR",
                "error": str(exc)[:120], "retry_allowed": False}


def reconcile_claimed_intent(
    intent: dict,
    *,
    lookup_order: Callable[..., dict | None],
    find_position: Callable[..., dict | None],
    place_tpsl: Callable[..., Any],
    verify_tpsl: Callable[..., dict],
    mark_filled: Callable[..., Any],
    mark_protected: Callable[..., Any],
    cancel_entry: Callable[..., Any] | None = None,
    on_unprotected: Callable[..., Any] | None = None,
    mark_failed: Callable[..., Any] | None = None,
) -> dict:
    """Recover a previously submitted intent without ever submitting a second order."""
    required = ("id", "symbol", "side", "external_oid", "stop_loss", "take_profit")
    if not isinstance(intent, dict) or any(intent.get(k) in (None, "") for k in required):
        return {"ok": False, "status": "INVALID_INTENT"}
    if intent.get("status") not in ("SUBMITTING", "FILLED"):
        return {"ok": False, "status": "INTENT_NOT_RECOVERABLE"}
    try:
        order = lookup_order(intent["symbol"], intent["external_oid"])
        if not isinstance(order, dict):
            return {"ok": False, "status": "ORDER_NOT_RECONCILED", "retry_allowed": False}
        state = int(order.get("state", 0))
        deal_volume = float(order.get("dealVol") or 0)
        avg_price = float(order.get("dealAvgPrice") or 0)
        order_id = str(order.get("orderId") or order.get("id") or "")
        if state not in (2, 3) or deal_volume <= 0 or avg_price <= 0 or not order_id:
            return {"ok": False, "status": "ORDER_NOT_FILLED_OR_FILL_DATA_INVALID",
                    "exchange_state": state, "retry_allowed": False}
        # For partial fills, locate the actual open position and protect its
        # entire current holdVol; never use the requested order volume.
        position = find_position(intent["symbol"], intent["side"], order)
        if not isinstance(position, dict) or float(position.get("holdVol") or 0) <= 0:
            return {"ok": False, "status": "POSITION_NOT_UNIQUELY_RECONCILED",
                    "retry_allowed": False}
        position_id = str(position["positionId"])
        volume = float(position["holdVol"])
        if intent.get("status") == "SUBMITTING":
            mark_filled(order_id=order_id, position_id=position_id,
                        entry_price=float(position.get("holdAvgPrice") or avg_price))
        if state == 2:
            if cancel_entry is None:
                emergency = _handle_unprotected(
                    on_unprotected, intent, position, "RECOVERY_CANCEL_HANDLER_MISSING"
                )
                return {"ok": False, "status": "RECOVERY_CANCEL_HANDLER_MISSING",
                        "order_id": order_id, "position_id": position_id,
                        "volume": volume, "emergency_action": emergency,
                        "retry_allowed": False}
            try:
                cancel_entry(intent["symbol"], intent["external_oid"])
                order = lookup_order(intent["symbol"], intent["external_oid"])
                if not isinstance(order, dict) or int(order.get("state", 0)) not in (3, 4):
                    emergency = _handle_unprotected(
                        on_unprotected, intent, position, "RECOVERY_CANCEL_NOT_VERIFIED"
                    )
                    return {"ok": False, "status": "RECOVERY_CANCEL_NOT_VERIFIED",
                            "order_id": order_id, "position_id": position_id,
                            "volume": volume, "emergency_action": emergency,
                            "retry_allowed": False}
                state = int(order["state"])
                order_id = str(order.get("orderId") or order.get("id") or order_id)
                position = find_position(intent["symbol"], intent["side"], order)
                if not isinstance(position, dict) or float(position.get("holdVol") or 0) <= 0:
                    # Terminal cancellation plus no open position is a resolved no-fill outcome.
                    if state == 4 and mark_failed is not None:
                        mark_failed(error_code="CANCELLED_WITH_NO_OPEN_POSITION")
                        return {"ok": True, "status": "CANCELLED_NO_POSITION",
                                "order_id": order_id, "retry_allowed": True}
                    return {"ok": False, "status": "POSITION_NOT_RECONCILED_AFTER_RECOVERY_CANCEL",
                            "retry_allowed": False}
                position_id = str(position["positionId"])
                volume = float(position["holdVol"])
            except Exception as exc:
                emergency = _handle_unprotected(
                    on_unprotected, intent, position, "RECOVERY_CANCEL_ERROR"
                )
                return {"ok": False, "status": "RECOVERY_CANCEL_ERROR",
                        "error": str(exc)[:120], "emergency_action": emergency,
                        "retry_allowed": False}
        try:
            place_tpsl(position_id=int(position["positionId"]), volume=volume,
                       stop_loss=float(intent["stop_loss"]),
                       take_profit=float(intent["take_profit"]))
            verified = verify_tpsl(position, float(intent["stop_loss"]),
                                   float(intent["take_profit"]))
        except Exception as exc:
            return {"ok": False, "status": "UNPROTECTED_POSITION",
                    "position_id": position_id, "volume": volume,
                    "error": str(exc)[:120], "retry_allowed": False}
        if not isinstance(verified, dict) or not verified.get("verified"):
            return {"ok": False, "status": "UNPROTECTED_POSITION",
                    "position_id": position_id, "volume": volume,
                    "verification": verified, "retry_allowed": False}
        mark_protected()
        return {"ok": True, "status": "PROTECTED", "order_id": order_id,
                "position_id": position_id, "volume": volume}
    except Exception as exc:
        return {"ok": False, "status": "RECOVERY_ERROR",
                "error": str(exc)[:120], "retry_allowed": False}
