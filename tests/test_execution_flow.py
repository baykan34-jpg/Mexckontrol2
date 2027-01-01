import importlib.util
import os
import unittest
from unittest.mock import Mock

SPEC = importlib.util.spec_from_file_location(
    "execution_flow", os.path.join(os.path.dirname(__file__), "..", "railway", "execution_flow.py")
)
flow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(flow)


class ExecutionFlowTests(unittest.TestCase):
    def setUp(self):
        self.intent = {
            "id": "intent-1", "status": "SUBMITTING", "symbol": "BTC_USDT",
            "side": "LONG", "external_oid": "XTRA12345678901234567890123456",
            "stop_loss": 60000, "take_profit": 62000, "volume": "0.01",
            "position_mode": 1, "margin_usdt": 40, "leverage": 10,
        }
        self.order = {"orderId": "order-1", "state": 3, "dealVol": 0.01, "dealAvgPrice": 61000}
        self.position = {
            "positionId": 77, "symbol": "BTC_USDT", "positionType": 1,
            "holdVol": 0.01, "holdAvgPrice": 61000,
        }
        self.sizing = Mock(return_value={"volume": "0.01"})
        self.submit = Mock(return_value={"order_id": "order-1"})
        self.lookup = Mock(return_value=self.order)
        self.find = Mock(return_value=self.position)
        self.place = Mock(return_value={"success": True})
        self.verify = Mock(return_value={"verified": True})
        self.filled = Mock()
        self.protected = Mock()

    def run_flow(self):
        return flow.execute_claimed_intent(
            self.intent, calculate_volume=self.sizing, submit_entry=self.submit, lookup_order=self.lookup,
            find_position=self.find, place_tpsl=self.place, verify_tpsl=self.verify,
            mark_filled=self.filled, mark_protected=self.protected,
        )

    def test_success_protects_exact_live_position_volume(self):
        result = self.run_flow()
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "PROTECTED")
        self.submit.assert_called_once_with(symbol="BTC_USDT", side="LONG", volume="0.01",
                                            leverage=10, position_mode=1,
                                            external_oid=self.intent["external_oid"])
        self.place.assert_called_once_with(
            position_id=77, volume=0.01, stop_loss=60000.0, take_profit=62000.0
        )
        self.verify.assert_called_once()
        self.filled.assert_called_once()
        self.protected.assert_called_once()

    def test_unknown_submit_outcome_is_reconciled_without_resubmit(self):
        self.submit.side_effect = TimeoutError("network timeout")
        self.lookup.return_value = None
        result = self.run_flow()
        self.assertEqual(result["status"], "SUBMISSION_OUTCOME_UNKNOWN")
        self.assertFalse(result["retry_allowed"])
        self.submit.assert_called_once()
        self.lookup.assert_called_once()
        self.place.assert_not_called()

    def test_unverified_protection_never_marks_trade_protected(self):
        self.verify.return_value = {"verified": False, "status": "TP_SL_MISSING_OR_PARTIAL"}
        result = self.run_flow()
        self.assertEqual(result["status"], "UNPROTECTED_POSITION")
        self.assertEqual(result["volume"], 0.01)
        self.protected.assert_not_called()

    def test_partial_or_nonfilled_order_does_not_claim_position_protected(self):
        self.order["state"] = 1
        self.order["dealVol"] = 0
        result = self.run_flow()
        self.assertEqual(result["status"], "ORDER_NOT_FILLED_OR_FILL_DATA_INVALID")
        self.find.assert_not_called()
        self.place.assert_not_called()


    def test_recovery_reconciles_existing_fill_without_submitting(self):
        result = flow.reconcile_claimed_intent(
            self.intent, lookup_order=self.lookup, find_position=self.find,
            place_tpsl=self.place, verify_tpsl=self.verify,
            mark_filled=self.filled, mark_protected=self.protected,
        )
        self.assertEqual(result["status"], "PROTECTED")
        self.submit.assert_not_called()
        self.lookup.assert_called_once_with("BTC_USDT", self.intent["external_oid"])
        self.place.assert_called_once_with(
            position_id=77, volume=0.01, stop_loss=60000.0, take_profit=62000.0
        )
        self.filled.assert_called_once()
        self.protected.assert_called_once()

    def test_recovery_cancels_open_remainder_and_protects_final_volume(self):
        partial = dict(self.order, state=2, dealVol=0.004)
        cancelled = dict(self.order, state=4, dealVol=0.004)
        self.lookup.side_effect = [partial, cancelled]
        self.position["holdVol"] = 0.004
        cancel = Mock(return_value={"cancel_requested": True})
        result = flow.reconcile_claimed_intent(
            self.intent, lookup_order=self.lookup, find_position=self.find,
            place_tpsl=self.place, verify_tpsl=self.verify,
            mark_filled=self.filled, mark_protected=self.protected,
            cancel_entry=cancel,
        )
        self.assertEqual(result["status"], "PROTECTED")
        cancel.assert_called_once_with("BTC_USDT", self.intent["external_oid"])
        self.assertEqual(self.lookup.call_count, 2)
        self.assertEqual(self.find.call_count, 2)
        self.place.assert_called_once_with(
            position_id=77, volume=0.004, stop_loss=60000.0, take_profit=62000.0
        )

    def test_recovery_cancel_ack_without_terminal_state_fails_closed(self):
        partial = dict(self.order, state=2, dealVol=0.004)
        self.lookup.side_effect = [partial, partial]
        cancel = Mock(return_value={"cancel_requested": True})
        result = flow.reconcile_claimed_intent(
            self.intent, lookup_order=self.lookup, find_position=self.find,
            place_tpsl=self.place, verify_tpsl=self.verify,
            mark_filled=self.filled, mark_protected=self.protected,
            cancel_entry=cancel,
        )
        self.assertEqual(result["status"], "RECOVERY_CANCEL_NOT_VERIFIED")
        self.place.assert_not_called()
        self.protected.assert_not_called()

    def test_recovery_does_not_submit_when_order_is_still_unresolved(self):
        self.lookup.return_value = None
        result = flow.reconcile_claimed_intent(
            self.intent, lookup_order=self.lookup, find_position=self.find,
            place_tpsl=self.place, verify_tpsl=self.verify,
            mark_filled=self.filled, mark_protected=self.protected,
        )
        self.assertEqual(result["status"], "ORDER_NOT_RECONCILED")
        self.submit.assert_not_called()
        self.place.assert_not_called()

    def test_only_claimed_intents_can_execute(self):
        self.intent["status"] = "PREFLIGHTED"
        result = self.run_flow()
        self.assertEqual(result["status"], "INTENT_NOT_CLAIMED")
        self.submit.assert_not_called()


    def test_unprotected_position_invokes_emergency_handler(self):
        emergency = Mock(return_value={"new_entries_paused": True, "alerted": True})
        self.verify.return_value = {"verified": False, "status": "TP_SL_MISSING_OR_PARTIAL"}
        result = flow.execute_claimed_intent(
            self.intent, calculate_volume=self.sizing, submit_entry=self.submit,
            lookup_order=self.lookup, find_position=self.find, place_tpsl=self.place,
            verify_tpsl=self.verify, mark_filled=self.filled,
            mark_protected=self.protected, on_unprotected=emergency,
        )
        self.assertEqual(result["status"], "UNPROTECTED_POSITION")
        self.assertTrue(result["emergency_action"]["triggered"])
        emergency.assert_called_once()
        self.protected.assert_not_called()

    def test_partial_fill_with_open_remainder_halts_and_escalates(self):
        self.order["state"] = 2
        self.order["dealVol"] = 0.004
        self.position["holdVol"] = 0.004
        emergency = Mock(return_value={"new_entries_paused": True})
        result = flow.execute_claimed_intent(
            self.intent, calculate_volume=self.sizing, submit_entry=self.submit,
            lookup_order=self.lookup, find_position=self.find, place_tpsl=self.place,
            verify_tpsl=self.verify, mark_filled=self.filled,
            mark_protected=self.protected, on_unprotected=emergency,
        )
        self.assertEqual(result["status"], "PARTIAL_ORDER_CANCEL_HANDLER_MISSING")
        self.assertEqual(result["volume"], 0.004)
        self.assertFalse(result["retry_allowed"])
        emergency.assert_called_once()
        self.assertEqual(emergency.call_args.kwargs["reason"],
                         "PARTIAL_ORDER_CANCEL_HANDLER_MISSING")
        self.place.assert_not_called()
        self.protected.assert_not_called()

    def test_partial_fill_cancels_exact_order_rechecks_terminal_state_and_protects_actual_position(self):
        partial = dict(self.order, state=2, dealVol=0.004)
        cancelled = dict(self.order, state=4, dealVol=0.004)
        self.lookup.side_effect = [partial, cancelled]
        self.position["holdVol"] = 0.004
        cancel = Mock(return_value={"cancel_requested": True})
        result = flow.execute_claimed_intent(
            self.intent, calculate_volume=self.sizing, submit_entry=self.submit,
            lookup_order=self.lookup, find_position=self.find, place_tpsl=self.place,
            verify_tpsl=self.verify, cancel_entry=cancel,
            mark_filled=self.filled, mark_protected=self.protected,
        )
        self.assertEqual(result["status"], "PROTECTED")
        cancel.assert_called_once_with("BTC_USDT", self.intent["external_oid"])
        self.assertEqual(self.lookup.call_count, 2)
        self.assertEqual(self.find.call_count, 2)
        self.place.assert_called_once_with(
            position_id=77, volume=0.004, stop_loss=60000.0, take_profit=62000.0
        )
        self.protected.assert_called_once()

    def test_partial_fill_cancel_ack_without_terminal_requery_fails_closed(self):
        partial = dict(self.order, state=2, dealVol=0.004)
        self.lookup.side_effect = [partial, partial]
        cancel = Mock(return_value={"cancel_requested": True})
        emergency = Mock(return_value={"new_entries_paused": True})
        result = flow.execute_claimed_intent(
            self.intent, calculate_volume=self.sizing, submit_entry=self.submit,
            lookup_order=self.lookup, find_position=self.find, place_tpsl=self.place,
            verify_tpsl=self.verify, cancel_entry=cancel,
            mark_filled=self.filled, mark_protected=self.protected,
            on_unprotected=emergency,
        )
        self.assertEqual(result["status"], "PARTIAL_ORDER_CANCEL_NOT_VERIFIED")
        self.place.assert_not_called()
        self.protected.assert_not_called()
        emergency.assert_called_once()

    def test_recovery_partial_fill_with_open_remainder_is_not_marked_protected(self):
        self.order["state"] = 2
        self.order["dealVol"] = 0.003
        self.position["holdVol"] = 0.003
        result = flow.reconcile_claimed_intent(
            self.intent, lookup_order=self.lookup, find_position=self.find,
            place_tpsl=self.place, verify_tpsl=self.verify,
            mark_filled=self.filled, mark_protected=self.protected,
        )
        self.assertEqual(result["status"], "RECOVERY_CANCEL_HANDLER_MISSING")
        self.assertEqual(result["volume"], 0.003)
        self.submit.assert_not_called()
        self.place.assert_not_called()
        self.protected.assert_not_called()

    def test_sizing_uses_approved_margin_not_hardcoded_default(self):
        result = self.run_flow()
        self.assertEqual(result["status"], "PROTECTED")
        self.sizing.assert_called_once_with("BTC_USDT", 40.0, 10)

    def test_invalid_margin_fails_closed_before_submission(self):
        self.intent["margin_usdt"] = 75
        result = self.run_flow()
        self.assertEqual(result["status"], "RISK_LIMIT_INVALID")
        self.submit.assert_not_called()
        self.sizing.assert_not_called()


    def test_partial_order_cancelled_with_no_position_marks_intent_failed(self):
        partial = dict(self.order, state=2, dealVol=0.004)
        cancelled = dict(self.order, state=4, dealVol=0.004)
        self.lookup.side_effect = [partial, cancelled]
        self.find.side_effect = [self.position, None]
        cancel = Mock(return_value={"cancel_requested": True})
        failed = Mock()
        result = flow.execute_claimed_intent(
            self.intent, calculate_volume=self.sizing, submit_entry=self.submit,
            lookup_order=self.lookup, find_position=self.find, place_tpsl=self.place,
            verify_tpsl=self.verify, cancel_entry=cancel, mark_filled=self.filled,
            mark_protected=self.protected, mark_failed=failed,
        )
        self.assertEqual(result["status"], "CANCELLED_NO_POSITION")
        failed.assert_called_once_with(error_code="CANCELLED_WITH_NO_OPEN_POSITION")
        self.place.assert_not_called()
        self.protected.assert_not_called()

    def test_recovery_cancelled_with_no_position_marks_intent_failed(self):
        partial = dict(self.order, state=2, dealVol=0.004)
        cancelled = dict(self.order, state=4, dealVol=0.004)
        self.lookup.side_effect = [partial, cancelled]
        self.find.side_effect = [self.position, None]
        cancel = Mock(return_value={"cancel_requested": True})
        failed = Mock()
        result = flow.reconcile_claimed_intent(
            self.intent, lookup_order=self.lookup, find_position=self.find,
            place_tpsl=self.place, verify_tpsl=self.verify,
            mark_filled=self.filled, mark_protected=self.protected,
            cancel_entry=cancel, mark_failed=failed,
        )
        self.assertEqual(result["status"], "CANCELLED_NO_POSITION")
        failed.assert_called_once_with(error_code="CANCELLED_WITH_NO_OPEN_POSITION")
        self.place.assert_not_called()
        self.protected.assert_not_called()


if __name__ == "__main__":
    unittest.main()
