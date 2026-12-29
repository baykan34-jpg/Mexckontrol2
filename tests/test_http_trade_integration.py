"""HTTP-level integration tests using a fake MEXC account; no live credentials or orders."""
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "xtra_worker_integration",
    os.path.join(os.path.dirname(__file__), "..", "railway", "worker.py"),
)
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)


class FakeMexcHttpIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        worker.DATA_DIR = self.tmp.name
        worker.DB_PATH = os.path.join(self.tmp.name, "integration.sqlite3")
        worker.init_trade_db()
        worker.disable_live_orders("INTEGRATION_TEST")
        self.env = mock.patch.dict(os.environ, {
            "XTRA_APP_TOKEN": "integration-token",
            "MEXC_ACCESS_KEY": "fake-access",
            "MEXC_SECRET_KEY": "fake-secret",
            "MEXC_POSITION_MODE": "1",
        })
        self.env.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), worker.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%s" % self.server.server_port
        self.fake_get = mock.patch.object(worker, "mexc_private_get", side_effect=self.fake_account_get)
        self.fake_get.start()
        self.fake_daily = mock.patch.object(worker, "bot_daily_loss_status", return_value={
            "ok": True, "total_pnl_usdt": 0, "halt_new_entries": False
        })
        self.fake_daily.start()
        self.fake_size = mock.patch.object(worker, "mexc_contract_sizing", return_value={
            "price": "61000", "volume": "0.01", "estimated_margin_usdt": 25.0
        })
        self.fake_size.start()
        self.order_post = mock.patch.object(worker, "mexc_private_post")
        self.post_mock = self.order_post.start()

    def tearDown(self):
        self.order_post.stop()
        self.fake_size.stop()
        self.fake_daily.stop()
        self.fake_get.stop()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.env.stop()
        self.tmp.cleanup()

    @staticmethod
    def fake_account_get(path, params=None):
        if path == "/api/v1/private/account/assets":
            return [{"currency": "USDT", "availableBalance": 1000}]
        if path == "/api/v1/private/position/open_positions":
            return []
        if path == "/api/v1/private/stoporder/open_orders":
            return []
        raise AssertionError("Unexpected fake exchange endpoint: " + path)

    def post_json(self, path, payload, token="integration-token"):
        body = json.dumps(payload).encode()
        req = Request(self.url + path, data=body, method="POST", headers={
            "Content-Type": "application/json",
            "X-XTRA-Token": token,
        })
        with urlopen(req, timeout=5) as response:
            return json.loads(response.read().decode())

    def test_http_trade_intent_uses_fake_account_and_never_submits_order(self):
        result = self.post_json("/api/trade/intent", {
            "symbol": "BTC_USDT", "side": "LONG", "margin": 25, "leverage": 10,
            "stop_loss": 60000, "take_profit": 62000,
            "idempotency_key": "fake-http-integration-001",
        })
        self.assertTrue(result["ok"])
        self.assertEqual(result["intent"]["status"], "PREFLIGHTED")
        self.assertFalse(result["orders_enabled"])
        self.assertFalse(result["order_sent"])
        self.assertIn("Manuel işlem modu", result["message"])
        self.post_mock.assert_not_called()
        self.assertFalse(worker.get_live_order_switch())

    def test_http_trade_intent_is_idempotent_and_does_not_duplicate(self):
        payload = {
            "symbol": "BTC_USDT", "side": "LONG", "margin": 25, "leverage": 10,
            "stop_loss": 60000, "take_profit": 62000,
            "idempotency_key": "fake-http-integration-002",
        }
        first = self.post_json("/api/trade/intent", payload)
        second = self.post_json("/api/trade/intent", payload)
        self.assertTrue(first["ok"] and second["ok"])
        self.assertTrue(first["created"])
        self.assertFalse(second["created"])
        self.assertEqual(first["intent"]["id"], second["intent"]["id"])
        self.post_mock.assert_not_called()

    def test_http_trade_intent_rejects_missing_app_token(self):
        with self.assertRaises(Exception):
            self.post_json("/api/trade/intent", {
                "symbol": "BTC_USDT", "side": "LONG", "margin": 25, "leverage": 10,
                "stop_loss": 60000, "take_profit": 62000,
                "idempotency_key": "fake-http-integration-003",
            }, token="wrong-token")
        self.post_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
