import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

RAILWAY_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "railway"))
sys.path.insert(0, RAILWAY_DIR)
SPEC = importlib.util.spec_from_file_location(
    "xtra_worker",
    os.path.join(RAILWAY_DIR, "worker.py"),
)
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


class EmergencyCloseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        worker.DATA_DIR = self.tmp.name
        worker.DB_PATH = os.path.join(self.tmp.name, "test.sqlite3")
        worker.init_trade_db()
        worker.disable_live_orders("TEST")
        self.intent = {"id": "intent-1", "symbol": "BTC_USDT"}
        self.position = {
            "positionId": 77, "symbol": "BTC_USDT", "positionType": 1,
            "state": 1, "holdVol": 0.01, "openType": 2, "positionMode": 1,
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_close_is_reported_only_after_filled_order_and_position_absence(self):
        incident = {"incident_id": "inc-1", "automatic_close": False}
        close = {"external_oid": "XTRA0123456789ABCDEF"}
        order = {"externalOid": close["external_oid"], "state": 3, "dealVol": 0.01}
        with (
            mock.patch.object(worker, "trigger_unprotected_position_alert", return_value=incident),
            mock.patch("live_execution.close_exact_position", return_value=close) as submit,
            mock.patch.object(worker, "mexc_order_by_external_oid", return_value=order),
            mock.patch.object(worker, "mexc_open_position_rows", return_value=[]),
        ):
            result = worker.emergency_close_unprotected_position(
                intent=self.intent, position=self.position, reason="TP_SL_FAILED"
            )
        submit.assert_called_once()
        self.assertTrue(result["automatic_close"])
        self.assertEqual(result["close_status"], "POSITION_CLOSED_AND_VERIFIED")

    def test_ambiguous_close_never_claims_success_or_retries(self):
        incident = {"incident_id": "inc-2", "automatic_close": False}
        close = {"external_oid": "XTRA0123456789ABCDEF"}
        order = {"externalOid": close["external_oid"], "state": 1, "dealVol": 0}
        with (
            mock.patch.object(worker, "trigger_unprotected_position_alert", return_value=incident),
            mock.patch("live_execution.close_exact_position", return_value=close) as submit,
            mock.patch.object(worker, "mexc_order_by_external_oid", return_value=order),
            mock.patch.object(worker, "mexc_open_position_rows") as positions,
        ):
            result = worker.emergency_close_unprotected_position(
                intent=self.intent, position=self.position, reason="TP_SL_FAILED"
            )
        submit.assert_called_once()
        positions.assert_not_called()
        self.assertFalse(result["automatic_close"])
        self.assertEqual(result["close_status"], "CLOSE_ORDER_NOT_FILLED_OR_UNCERTAIN")

    def test_remaining_position_prevents_success_claim(self):
        incident = {"incident_id": "inc-3", "automatic_close": False}
        close = {"external_oid": "XTRA0123456789ABCDEF"}
        order = {"externalOid": close["external_oid"], "state": 3, "dealVol": 0.01}
        with (
            mock.patch.object(worker, "trigger_unprotected_position_alert", return_value=incident),
            mock.patch("live_execution.close_exact_position", return_value=close),
            mock.patch.object(worker, "mexc_order_by_external_oid", return_value=order),
            mock.patch.object(worker, "mexc_open_position_rows", return_value=[self.position]),
        ):
            result = worker.emergency_close_unprotected_position(
                intent=self.intent, position=self.position, reason="TP_SL_FAILED"
            )
        self.assertFalse(result["automatic_close"])
        self.assertEqual(result["close_status"], "POSITION_STILL_OPEN")


if __name__ == "__main__":
    unittest.main()
