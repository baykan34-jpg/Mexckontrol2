import os
import unittest
from unittest.mock import patch

from railway import live_execution as live


class LiveExecutionTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "MEXC_ACCESS_KEY": "test-key",
            "MEXC_SECRET_KEY": "test-secret",
        }, clear=False)
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_live_switch_defaults_off(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(live.live_trading_enabled())

    def test_entry_refuses_when_switch_off(self):
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "0"}):
            with self.assertRaisesRegex(live.MexcExecutionError, "LIVE_TRADING_DISABLED"):
                live.submit_market_entry("BTC_USDT", "LONG", 10)

    def test_entry_payload_long_and_short(self):
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "1"}), \
             patch.object(live, "_signed_post", return_value={"orderId": "123"}) as post:
            result = live.submit_market_entry("BTC_USDT", "LONG", 12, position_mode=2)
            self.assertEqual(result["order_id"], "123")
            payload = post.call_args.args[1]
            self.assertEqual(payload["side"], 1)
            self.assertEqual(payload["type"], 5)
            self.assertEqual(payload["openType"], 2)
            self.assertEqual(payload["positionMode"], 2)
            self.assertEqual(payload["vol"], "12")
            self.assertTrue(payload["externalOid"].startswith("XTRA"))
            live.submit_market_entry("ETH_USDT", "SHORT", 3, external_oid="XTRA0123456789ABCDEF")
            self.assertEqual(post.call_args.args[1]["side"], 3)
            self.assertEqual(post.call_args.args[1]["externalOid"], "XTRA0123456789ABCDEF")

    def test_external_oid_lookup_is_read_only_and_uses_exact_persisted_id(self):
        with patch.object(live, "_signed_get", return_value={"orderId": "123"}) as get:
            result = live.get_order_by_external_oid("BTC_USDT", "XTRA0123456789ABCDEF")
            self.assertEqual(result["orderId"], "123")
            self.assertEqual(
                get.call_args.args[0],
                "/api/v1/private/order/external/BTC_USDT/XTRA0123456789ABCDEF",
            )
        with patch.object(live, "_signed_get") as get:
            with self.assertRaisesRegex(live.MexcExecutionError, "INVALID_ORDER_LOOKUP"):
                live.get_order_by_external_oid("BTC/USDT", "bad-id")
            get.assert_not_called()

    def test_tpsl_payload_is_position_scoped(self):
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "1"}), \
             patch.object(live, "_signed_post", return_value=[{"id": 7}]) as post:
            live.place_position_tpsl(99, 4, 90, 120)
            path, payload = post.call_args.args
            self.assertEqual(path, "/api/v1/private/stoporder/place")
            self.assertEqual(payload["positionId"], 99)
            self.assertEqual(payload["vol"], "4")
            self.assertEqual(payload["lossTrend"], 2)
            self.assertEqual(payload["profitTrend"], 2)
            self.assertEqual(payload["priceProtect"], 1)
            self.assertEqual(payload["volType"], 2)
            self.assertEqual(payload["takeProfitType"], 0)
            self.assertEqual(payload["takeProfitOrderPrice"], "0")
            self.assertEqual(payload["stopLossType"], 0)
            self.assertEqual(payload["stopLossOrderPrice"], "0")
            self.assertEqual(payload["stopLossPrice"], "90")
            self.assertEqual(payload["takeProfitPrice"], "120")

    def test_unknown_order_response_is_not_auto_retried(self):
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "1"}), \
             patch.object(live, "_signed_post", side_effect=live.MexcExecutionError("MEXC_POST_OUTCOME_UNKNOWN")) as post:
            with self.assertRaisesRegex(live.MexcExecutionError, "OUTCOME_UNKNOWN"):
                live.submit_market_entry("BTC_USDT", "LONG", 1)
            post.assert_called_once()


if __name__ == "__main__":
    unittest.main()
