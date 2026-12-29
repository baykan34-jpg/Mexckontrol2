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

    def test_signed_get_uses_futures_signature_string_and_sorted_query(self):
        import hashlib
        import hmac
        import json
        from unittest.mock import patch
        class Response:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self): return b'{"success":true,"data":[]}'
        with patch.object(live.time, "time", return_value=1700000000.0), \
             patch.object(live.urllib.request, "urlopen", return_value=Response()) as opened:
            result = live._signed_get("/api/v1/private/position/open_positions",
                                      {"symbol":"BTC_USDT","page_num":1})
        request = opened.call_args.args[0]
        expected = hmac.new(
            b"test-secret",
            b"test-key1700000000000page_num=1&symbol=BTC_USDT",
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(request.get_header("Signature"), expected)
        self.assertEqual(request.get_header("Apikey"), "test-key")
        self.assertEqual(result, [])

    def test_signed_post_signs_exact_compact_json_body(self):
        import hashlib
        import hmac
        class Response:
            def __enter__(self): return self
            def __exit__(self,*args): return False
            def read(self): return b'{"success":true,"data":{"orderId":"1"}}'
        payload = {"symbol":"BTC_USDT","price":"0","vol":"1"}
        with patch.object(live.time, "time", return_value=1700000000.0), \
             patch.object(live.urllib.request, "urlopen", return_value=Response()) as opened:
            result = live._signed_post("/api/v1/private/order/create", payload)
        request = opened.call_args.args[0]
        body = b'{"symbol":"BTC_USDT","price":"0","vol":"1"}'
        expected = hmac.new(
            b"test-secret", b"test-key1700000000000" + body, hashlib.sha256
        ).hexdigest()
        self.assertEqual(request.data, body)
        self.assertEqual(request.get_header("Signature"), expected)
        self.assertEqual(result, {"orderId":"1"})

    def test_unknown_order_response_is_not_auto_retried(self):
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "1"}), \
             patch.object(live, "_signed_post", side_effect=live.MexcExecutionError("MEXC_POST_OUTCOME_UNKNOWN")) as post:
            with self.assertRaisesRegex(live.MexcExecutionError, "OUTCOME_UNKNOWN"):
                live.submit_market_entry("BTC_USDT", "LONG", 1)
            post.assert_called_once()


    def test_cancel_exact_external_oid_requires_live_switch_and_confirms_response(self):
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "0"}), \
             patch.object(live, "_signed_post") as post:
            with self.assertRaisesRegex(live.MexcExecutionError, "LIVE_TRADING_DISABLED"):
                live.cancel_order_by_external_oid("BTC_USDT", "XTRA0123456789ABCDEF")
            post.assert_not_called()
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "1"}), \
             patch.object(live, "_signed_post", return_value=[{"orderId": "123", "errorCode": 0, "errorMsg": "success"}]) as post:
            result = live.cancel_order_by_external_oid("BTC_USDT", "XTRA0123456789ABCDEF")
            self.assertTrue(result["cancel_requested"])
            self.assertEqual(result["order_id"], "123")
            self.assertEqual(post.call_args.args[0], "/api/v1/private/order/cancel_with_external")
            self.assertEqual(post.call_args.args[1], {"symbol": "BTC_USDT", "externalOid": "XTRA0123456789ABCDEF"})

    def test_cancel_rejects_ambiguous_or_failed_exchange_response(self):
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "1"}), \
             patch.object(live, "_signed_post", return_value=[{"orderId": "123", "errorCode": 2041}]):
            with self.assertRaisesRegex(live.MexcExecutionError, "CANCEL_NOT_CONFIRMED"):
                live.cancel_order_by_external_oid("BTC_USDT", "XTRA0123456789ABCDEF")
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "1"}), \
             patch.object(live, "_signed_post", return_value=[]):
            with self.assertRaisesRegex(live.MexcExecutionError, "CANCEL_RESPONSE_AMBIGUOUS"):
                live.cancel_order_by_external_oid("BTC_USDT", "XTRA0123456789ABCDEF")

    def test_cancel_rejects_invalid_identifiers_without_exchange_call(self):
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING": "1"}), \
             patch.object(live, "_signed_post") as post:
            with self.assertRaisesRegex(live.MexcExecutionError, "INVALID_ORDER_CANCEL"):
                live.cancel_order_by_external_oid("BTC/USDT", "bad-id")
            post.assert_not_called()


    def test_close_exact_position_uses_correct_side_and_position_scope(self):
        position = {"symbol":"BTC_USDT","positionId":77,"positionType":1,
                    "state":1,"holdVol":"0.004","openType":2}
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING":"1"}), \\
             patch.object(live, "_signed_post", return_value={"orderId":"900"}) as post:
            result = live.close_exact_position(position, position_mode=1,
                                               external_oid="XTRA0123456789ABCDEF")
        payload = post.call_args.args[1]
        self.assertEqual(payload["side"], 4)
        self.assertEqual(payload["positionId"], 77)
        self.assertEqual(payload["vol"], "0.004")
        self.assertNotIn("reduceOnly", payload)
        self.assertTrue(result["verify_position_closed"])

    def test_close_short_in_one_way_mode_sets_reduce_only(self):
        position = {"symbol":"ETH_USDT","positionId":88,"positionType":2,
                    "state":1,"holdVol":3,"openType":2}
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING":"1"}), \\
             patch.object(live, "_signed_post", return_value={"orderId":"901"}) as post:
            live.close_exact_position(position, position_mode=2)
        payload = post.call_args.args[1]
        self.assertEqual(payload["side"], 2)
        self.assertTrue(payload["reduceOnly"])

    def test_close_refuses_disabled_switch_and_invalid_or_closed_position(self):
        position = {"symbol":"BTC_USDT","positionId":77,"positionType":1,
                    "state":1,"holdVol":1,"openType":2}
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING":"0"}), \\
             patch.object(live, "_signed_post") as post:
            with self.assertRaisesRegex(live.MexcExecutionError, "LIVE_TRADING_DISABLED"):
                live.close_exact_position(position)
            post.assert_not_called()
        with patch.dict(os.environ, {"XTRA_LIVE_TRADING":"1"}), \\
             patch.object(live, "_signed_post") as post:
            bad = dict(position, state=2)
            with self.assertRaisesRegex(live.MexcExecutionError, "INVALID_OR_NOT_OPEN_POSITION"):
                live.close_exact_position(bad)
            post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
