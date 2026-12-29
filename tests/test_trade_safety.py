import importlib.util
import os
import tempfile
import unittest
import json
import threading
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen
from unittest import mock

SPEC = importlib.util.spec_from_file_location("xtra_worker", os.path.join(os.path.dirname(__file__), "..", "railway", "worker.py"))
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)

class TradeSafetyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        worker.DATA_DIR = self.tmp.name
        worker.DB_PATH = os.path.join(self.tmp.name, "test.sqlite3")
        worker.init_trade_db()
        worker.disable_live_orders("TEST")

    def tearDown(self):
        self.tmp.cleanup()


    def test_scan_universe_includes_all_usdt_contracts_by_default(self):
        rows=[{"symbol":"BTC_USDT","amount24":10},{"symbol":"ETH_USDT","amount24":30},{"symbol":"ABC_BTC","amount24":100}]
        selected=worker.select_scan_universe(rows,"symbol","amount24",limit=0)
        self.assertEqual([x["symbol"] for x in selected],["ETH_USDT","BTC_USDT"])

    def test_scan_universe_respects_explicit_limit(self):
        rows=[{"symbol":"BTC_USDT","amount24":10},{"symbol":"ETH_USDT","amount24":30}]
        selected=worker.select_scan_universe(rows,"symbol","amount24",limit=1)
        self.assertEqual(len(selected),1)
        self.assertEqual(selected[0]["symbol"],"ETH_USDT")

    def test_scan_pause_does_not_touch_positions_or_tpsl(self):
        result=worker.set_scanning_enabled(False)
        self.assertFalse(result["scanning_enabled"])
        self.assertTrue(result["positions_untouched"])
        self.assertTrue(result["tpsl_untouched"])
        self.assertFalse(worker.STATE["scanning"])

    def test_scan_resume_only_reenables_scanning(self):
        worker.set_scanning_enabled(False)
        result=worker.set_scanning_enabled(True)
        self.assertTrue(result["scanning_enabled"])
        self.assertTrue(result["positions_untouched"])
        self.assertTrue(result["tpsl_untouched"])

    def test_only_active_nonzero_positions_count_toward_limit(self):
        rows=[
            {"symbol":"BTC_USDT","state":1,"holdVol":2},
            {"symbol":"ETH_USDT","state":3,"holdVol":4},
            {"symbol":"XRP_USDT","state":1,"holdVol":0},
        ]
        active=worker.active_open_positions(rows)
        self.assertEqual(len(active),1)
        self.assertEqual(active[0]["symbol"],"BTC_USDT")

    def test_any_same_symbol_position_blocks_opposite_direction(self):
        rows=[{"symbol":"BTC_USDT","state":1,"holdVol":1,"positionType":1}]
        result=worker.validate_new_position_candidate("BTC_USDT",rows)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"],"POSITION_ALREADY_OPEN_FOR_SYMBOL")

    def test_fifth_open_position_blocks_new_trade(self):
        rows=[{"symbol":f"COIN{i}_USDT","state":1,"holdVol":1} for i in range(5)]
        result=worker.validate_new_position_candidate("NEW_USDT",rows)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"],"MAX_5_POSITIONS_REACHED")

    def test_closed_and_zero_volume_positions_do_not_block_candidate(self):
        rows=[{"symbol":"BTC_USDT","state":3,"holdVol":1},
              {"symbol":"ETH_USDT","state":1,"holdVol":0}]
        result=worker.validate_new_position_candidate("BTC_USDT",rows)
        self.assertTrue(result["ok"])
        self.assertEqual(result["open_positions"],0)

    def test_position_mode_must_be_explicit(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "MEXC_POSITION_MODE_NOT_CONFIGURED"):
                worker.configured_position_mode()
        with mock.patch.dict(os.environ, {"MEXC_POSITION_MODE":"1"}):
            self.assertEqual(worker.configured_position_mode(), 1)
        with mock.patch.dict(os.environ, {"MEXC_POSITION_MODE":"2"}):
            self.assertEqual(worker.configured_position_mode(), 2)
        with mock.patch.dict(os.environ, {"MEXC_POSITION_MODE":"3"}):
            with self.assertRaisesRegex(RuntimeError, "MEXC_POSITION_MODE_NOT_CONFIGURED"):
                worker.configured_position_mode()

    def test_unprotected_position_creates_durable_emergency_incident_and_killswitch(self):
        intent={"id":"intent-emergency-1","symbol":"BTC_USDT"}
        position={"positionId":987,"symbol":"BTC_USDT","holdVol":0.25}
        result=worker.trigger_unprotected_position_alert(
            intent=intent, position=position, reason="TP_SL_VERIFICATION_FAILED"
        )
        self.assertTrue(result["new_entries_disabled"])
        self.assertFalse(worker.get_live_order_switch())
        incidents=worker.list_emergency_incidents()
        self.assertEqual(len(incidents),1)
        self.assertEqual(incidents[0]["position_id"],"987")
        self.assertEqual(incidents[0]["volume"],0.25)
        self.assertEqual(incidents[0]["status"],"OPEN")
        self.assertEqual(result["automatic_close"],False)

    def test_emergency_incident_rejects_invalid_position(self):
        with self.assertRaisesRegex(ValueError,"EMERGENCY_POSITION_INVALID"):
            worker.trigger_unprotected_position_alert(
                intent={"id":"bad"}, position={"positionId":0,"symbol":"BTC_USDT","holdVol":0},
                reason="invalid"
            )

    def test_live_switch_fails_closed(self):
        self.assertFalse(worker.get_live_order_switch())

    def test_intent_is_durable_and_idempotent(self):
        first, created = worker.create_trade_intent("BTC_USDT", "LONG", "test-key-00000001")
        again, created_again = worker.create_trade_intent("BTC_USDT", "LONG", "test-key-00000001")
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(first["id"], again["id"])
        self.assertEqual(first["external_oid"], again["external_oid"])
        self.assertEqual(first["status"], "AWAITING_CONFIRMATION")

    def test_idempotency_key_cannot_change_trade(self):
        worker.create_trade_intent("BTC_USDT", "LONG", "test-key-00000002")
        with self.assertRaisesRegex(ValueError, "IDEMPOTENCY_KEY_REUSED"):
            worker.create_trade_intent("ETH_USDT", "SHORT", "test-key-00000002")

    def test_fixed_risk_limits_are_enforced_by_database(self):
        intent, _ = worker.create_trade_intent("ETH_USDT", "SHORT", "test-key-00000003")
        self.assertEqual(intent["margin_usdt"], 25)
        self.assertEqual(intent["leverage"], 10)

    def test_trade_state_machine_rejects_skipped_states(self):
        intent, _ = worker.create_trade_intent("BTC_USDT", "LONG", "test-key-state-0001")
        with self.assertRaisesRegex(ValueError, "INVALID_TRADE_STATE_TRANSITION"):
            worker.transition_trade_intent(intent["id"], "PROTECTED")
        preflighted = worker.transition_trade_intent(intent["id"], "PREFLIGHTED")
        self.assertEqual(preflighted["status"], "PREFLIGHTED")
        awaiting = worker.transition_trade_intent(intent["id"], "AWAITING_CONFIRMATION")
        self.assertEqual(awaiting["status"], "AWAITING_CONFIRMATION")
        cancelled = worker.transition_trade_intent(intent["id"], "CANCELLED")
        self.assertEqual(cancelled["status"], "CANCELLED")
        with self.assertRaisesRegex(ValueError, "INVALID_TRADE_STATE_TRANSITION"):
            worker.transition_trade_intent(intent["id"], "SUBMITTING")

    def test_preflighted_intent_can_be_claimed_only_once(self):
        intent, _ = worker.create_trade_intent(
            "BTC_USDT", "LONG", "test-key-claim-0001"
        )
        worker.transition_trade_intent(intent["id"], "PREFLIGHTED")
        first = worker.claim_trade_intent_for_submission(intent["id"])
        second = worker.claim_trade_intent_for_submission(intent["id"])
        self.assertTrue(first["claimed"])
        self.assertEqual(first["status"], "SUBMITTING")
        self.assertEqual(first["intent"]["external_oid"], intent["external_oid"])
        self.assertFalse(second["claimed"])
        self.assertEqual(second["status"], "SUBMITTING")

    def test_execution_lifecycle_requires_fill_before_protection(self):
        intent, _ = worker.create_trade_intent(
            "ETH_USDT", "SHORT", "test-key-life-0001"
        )
        worker.transition_trade_intent(intent["id"], "PREFLIGHTED")
        worker.claim_trade_intent_for_submission(intent["id"])
        with self.assertRaisesRegex(ValueError, "INVALID_TRADE_STATE_TRANSITION"):
            worker.transition_trade_intent(intent["id"], "PROTECTED")
        filled = worker.transition_trade_intent(
            intent["id"], "FILLED", order_id="order-1",
            position_id="position-1", entry_price=2000
        )
        self.assertEqual(filled["status"], "FILLED")
        protected = worker.transition_trade_intent(intent["id"], "PROTECTED")
        self.assertEqual(protected["status"], "PROTECTED")

    def test_submission_can_fail_without_retrying_same_intent(self):
        intent, _ = worker.create_trade_intent(
            "SOL_USDT", "LONG", "test-key-fail-0001"
        )
        worker.transition_trade_intent(intent["id"], "PREFLIGHTED")
        worker.claim_trade_intent_for_submission(intent["id"])
        failed = worker.transition_trade_intent(
            intent["id"], "FAILED", error_code="UNKNOWN_ORDER_OUTCOME"
        )
        self.assertEqual(failed["status"], "FAILED")
        retry = worker.claim_trade_intent_for_submission(intent["id"])
        self.assertFalse(retry["claimed"])
        self.assertEqual(retry["status"], "FAILED")

    def test_recovery_gate_blocks_new_entries_for_submitting_intent(self):
        intent, _ = worker.create_trade_intent(
            "BTC_USDT", "LONG", "test-key-recovery-0001"
        )
        worker.transition_trade_intent(intent["id"], "PREFLIGHTED")
        worker.claim_trade_intent_for_submission(intent["id"])
        gate = worker.execution_recovery_gate()
        self.assertFalse(gate["ok"])
        self.assertEqual(gate["error"], "EXECUTION_RECOVERY_REQUIRED")
        self.assertIn(intent["id"], gate["unresolved_intent_ids"])

    def test_recovery_gate_blocks_new_entries_for_filled_unprotected_position(self):
        intent, _ = worker.create_trade_intent(
            "ETH_USDT", "SHORT", "test-key-recovery-0002"
        )
        worker.transition_trade_intent(intent["id"], "PREFLIGHTED")
        worker.claim_trade_intent_for_submission(intent["id"])
        worker.transition_trade_intent(
            intent["id"], "FILLED", order_id="order-2",
            position_id="position-2", entry_price=2000
        )
        self.assertFalse(worker.execution_recovery_gate()["ok"])

    def test_recovery_gate_allows_new_entries_when_no_unresolved_intents(self):
        self.assertEqual(worker.execution_recovery_gate(), {"ok": True, "unresolved_count": 0})

    def test_live_order_transport_is_not_an_execution_engine(self):
        # Signed transport exists for isolated contract tests, but no order
        # submission workflow or HTTP route is wired to it.
        self.assertTrue(callable(getattr(worker, "mexc_private_post", None)))
        self.assertFalse(hasattr(worker, "execute_confirmed_trade"))
        self.assertFalse(worker.get_live_order_switch())

    def test_fill_position_match_requires_exact_exchange_position_id(self):
        order={"state":3,"dealVol":1,"dealAvgPrice":100}
        positions=[{"positionId":"manual-1","symbol":"BTC_USDT","positionType":1,
                    "state":1,"holdVol":1}]
        with mock.patch.object(worker,"mexc_private_get",return_value=positions):
            self.assertIsNone(worker.find_position_for_fill("BTC_USDT","LONG",order))
            order["positionId"]="bot-position-2"
            self.assertIsNone(worker.find_position_for_fill("BTC_USDT","LONG",order))
            positions.append({"positionId":"bot-position-2","symbol":"BTC_USDT",
                              "positionType":1,"state":1,"holdVol":1})
            self.assertEqual(worker.find_position_for_fill("BTC_USDT","LONG",order)["positionId"],
                             "bot-position-2")

    def test_tpsl_payload_is_bound_to_position(self):
        p={"positionId":123,"holdVol":2,"holdAvgPrice":100,"positionType":1}
        payload=worker.build_position_tpsl_payload(p,95,110)
        self.assertEqual(payload["positionId"],123)
        self.assertEqual(payload["vol"],2)
        self.assertEqual(payload["takeProfitOrderPrice"],110)
        self.assertEqual(payload["stopLossOrderPrice"],95)
        self.assertEqual(payload["takeProfitType"],0)
        self.assertEqual(payload["stopLossType"],0)
        with self.assertRaisesRegex(ValueError,"LONG_TPSL_DIRECTION_INVALID"):
            worker.build_position_tpsl_payload(p,105,110)

    def test_position_tpsl_requires_active_full_position_order(self):
        position={"positionId":77,"symbol":"BTC_USDT","positionType":2,"holdVol":8}
        good={"id":9,"positionId":77,"symbol":"BTC_USDT","positionType":2,
              "state":1,"volType":2,"errorCode":0,"isFinished":0,
              "stopLossPrice":51000,"takeProfitPrice":46000,"vol":8,"realityVol":8}
        result=worker.assess_position_tpsl(position,[good])
        self.assertTrue(result["verified"])
        self.assertEqual(result["status"],"FULLY_PROTECTED")

    def test_position_tpsl_rejects_partial_volume_and_partial_order(self):
        position={"positionId":78,"symbol":"ETH_USDT","positionType":1,"holdVol":10}
        partial={"id":10,"positionId":78,"symbol":"ETH_USDT","positionType":1,
                 "state":1,"volType":1,"errorCode":0,"isFinished":0,
                 "stopLossPrice":1500,"takeProfitPrice":1700,"vol":5,"realityVol":5}
        result=worker.assess_position_tpsl(position,[partial])
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"],"TP_SL_MISSING_OR_PARTIAL")

    def test_position_tpsl_rejects_zero_actual_volume(self):
        position={"positionId":82,"symbol":"SOL_USDT","positionType":1,"holdVol":4}
        incomplete={"id":14,"positionId":82,"symbol":"SOL_USDT","positionType":1,
                    "state":1,"volType":2,"errorCode":0,"isFinished":0,
                    "stopLossPrice":90,"takeProfitPrice":110,"vol":4,"realityVol":0}
        result=worker.assess_position_tpsl(position,[incomplete])
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"],"TP_SL_MISSING_OR_PARTIAL")

    def test_position_tpsl_rejects_missing_actual_volume(self):
        position={"positionId":81,"symbol":"SOL_USDT","positionType":1,"holdVol":4}
        incomplete={"id":13,"positionId":81,"symbol":"SOL_USDT","positionType":1,
                    "state":1,"volType":2,"errorCode":0,"isFinished":0,
                    "stopLossPrice":90,"takeProfitPrice":110,"vol":4}
        result=worker.assess_position_tpsl(position,[incomplete])
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"],"TP_SL_MISSING_OR_PARTIAL")

    def test_position_tpsl_rejects_split_orders_and_other_position_ids(self):
        position={"positionId":79,"symbol":"ETH_USDT","positionType":1,"holdVol":10}
        sl_only={"id":11,"positionId":79,"symbol":"ETH_USDT","positionType":1,
                 "state":1,"volType":2,"errorCode":0,"isFinished":0,
                 "stopLossPrice":1500,"takeProfitPrice":0,"vol":10,"realityVol":10}
        tp_only={"id":12,"positionId":80,"symbol":"ETH_USDT","positionType":1,
                 "state":1,"volType":2,"errorCode":0,"isFinished":0,
                 "stopLossPrice":0,"takeProfitPrice":1700,"vol":10,"realityVol":10}
        result=worker.assess_position_tpsl(position,[sl_only,tp_only])
        self.assertFalse(result["verified"])


    def test_scan_signal_count_excludes_neutral_results_and_reports_failures(self):
        tickers = {"data": [
            {"symbol": "BTC_USDT", "amount24": 10, "lastPrice": 100, "riseFallRate": 0},
            {"symbol": "ETH_USDT", "amount24": 5, "lastPrice": 50, "riseFallRate": 0},
        ]}
        candles = {"data": {"close": [100.0] * 60}}
        def fake_get_json(url, timeout=12):
            if url.endswith("/ticker"):
                return tickers
            if "BTC_USDT" in url:
                return candles
            raise RuntimeError("simulated candle failure")
        with mock.patch.object(worker, "get_json", side_effect=fake_get_json), \
             mock.patch.object(worker.time, "sleep"):
            result = worker.scan_mexc()
        self.assertEqual(result["contracts_total"], 2)
        self.assertEqual(result["scanned"], 1)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["signals"], 0)
        self.assertEqual(result["longs"], [])
        self.assertEqual(result["shorts"], [])
        self.assertEqual(result["all"][0]["side"], "NEUTRAL")


    def _bot_position(self, pid, symbol="BTC_USDT"):
        row, _ = worker.create_trade_intent(symbol, "LONG", "daily-loss-key-"+str(pid))
        worker.transition_trade_intent(row["id"], "PREFLIGHTED")
        worker.transition_trade_intent(row["id"], "SUBMITTING")
        worker.transition_trade_intent(row["id"], "FILLED", order_id="order-"+str(pid),
                                       position_id=str(pid), entry_price=100)
        return row

    def test_daily_pnl_counts_bot_positions_and_excludes_manual_positions(self):
        self._bot_position("101")
        history={"resultList":[{"positionId":"101","realised":-12.0},
                               {"positionId":"999","realised":-500.0}],
                 "totalPage":1,"currentPage":1}
        opened=[{"positionId":"101","state":1,"holdVol":1,"unrealisedPnl":-18.0},
                {"positionId":"999","state":1,"holdVol":1,"unrealisedPnl":-900.0}]
        with mock.patch.object(worker,"mexc_private_get",side_effect=[history,opened]):
            result=worker.bot_daily_loss_status()
        self.assertEqual(result["realized_pnl_usdt"],-12.0)
        self.assertEqual(result["unrealized_pnl_usdt"],-18.0)
        self.assertEqual(result["total_pnl_usdt"],-30.0)
        self.assertTrue(result["halt_new_entries"])

    def test_daily_pnl_fetches_all_history_pages(self):
        self._bot_position("102")
        self._bot_position("104", "ETH_USDT")
        pages=[
            {"resultList":[{"positionId":"102","realised":-4.0}],"totalPage":2,"currentPage":1},
            {"resultList":[{"positionId":"104","realised":-3.0}],"totalPage":2,"currentPage":2},
        ]
        with mock.patch.object(worker,"mexc_private_get",side_effect=[*pages,[]]) as api:
            result=worker.bot_daily_loss_status()
        self.assertEqual(result["realized_pnl_usdt"],-7.0)
        self.assertEqual(api.call_count,3)

    def test_daily_pnl_reconciliation_failure_halts_new_entries(self):
        self._bot_position("103")
        with mock.patch.object(worker,"mexc_private_get",side_effect=RuntimeError("offline")):
            result=worker.bot_daily_loss_status()
        self.assertFalse(result["ok"])
        self.assertTrue(result["halt_new_entries"])
        self.assertEqual(result["error"],"DAILY_PNL_RECONCILIATION_FAILED")

    def test_daily_pnl_no_bot_positions_does_not_query_exchange(self):
        with mock.patch.object(worker,"mexc_private_get") as api:
            result=worker.bot_daily_loss_status()
        api.assert_not_called()
        self.assertEqual(result["total_pnl_usdt"],0.0)

    def test_manual_positions_are_excluded_from_bot_position_limits(self):
        self._bot_position("501", "BTC_USDT")
        rows=[
            {"positionId":"501","symbol":"BTC_USDT","state":1,"holdVol":1},
            {"positionId":"manual-1","symbol":"ETH_USDT","state":1,"holdVol":1},
            {"positionId":"manual-2","symbol":"SOL_USDT","state":1,"holdVol":1},
            {"positionId":"manual-3","symbol":"XRP_USDT","state":1,"holdVol":1},
            {"positionId":"manual-4","symbol":"ADA_USDT","state":1,"holdVol":1},
        ]
        owned=worker.bot_owned_open_positions(rows)
        self.assertEqual([p["positionId"] for p in owned],["501"])
        result=worker.validate_new_position_candidate("ETH_USDT",owned)
        self.assertTrue(result["ok"])
        self.assertEqual(result["open_positions"],1)

    def test_manual_same_symbol_position_blocks_bot_entry_without_counting_toward_limit(self):
        manual={"positionId":"manual-88","symbol":"BTC_USDT","state":1,"holdVol":1}
        other_manual=[{"positionId":f"m-{i}","symbol":f"MANUAL{i}_USDT","state":1,"holdVol":1}
                      for i in range(8)]
        owned=[{"positionId":"501","symbol":"ETH_USDT","state":1,"holdVol":1}]
        blocked=worker.validate_new_position_candidate("BTC_USDT",owned,
                                                       existing_positions=other_manual+[manual]+owned)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"],"POSITION_ALREADY_OPEN_FOR_SYMBOL")
        allowed=worker.validate_new_position_candidate("SOL_USDT",owned,
                                                        existing_positions=other_manual+owned)
        self.assertTrue(allowed["ok"])
        self.assertEqual(allowed["open_positions"],1)

    def test_unfilled_intent_cannot_claim_matching_manual_position(self):
        row, _ = worker.create_trade_intent("BTC_USDT", "LONG", "stale-intent-key")
        worker.transition_trade_intent(row["id"], "PREFLIGHTED")
        with worker.DB_LOCK, worker.db_connect() as con:
            con.execute("UPDATE trade_intents SET position_id=? WHERE id=?", ("manual-77", row["id"]))
        rows=[{"positionId":"manual-77","symbol":"BTC_USDT","state":1,"holdVol":1}]
        self.assertEqual(worker.bot_owned_open_positions(rows), [])

    def test_reconcile_pending_order_never_retries_and_keeps_submitting(self):
        row,_=worker.create_trade_intent("BTC_USDT","LONG","recovery-pending-001")
        worker.transition_trade_intent(row["id"],"PREFLIGHTED")
        worker.claim_trade_intent_for_submission(row["id"])
        pending={"externalOid":row["external_oid"],"state":1,"symbol":"BTC_USDT"}
        with (mock.patch.object(worker,"mexc_order_by_external_oid",return_value=pending) as lookup,
              mock.patch.object(worker,"mexc_private_post") as post):
            result=worker.reconcile_trade_intent(row["id"])
        self.assertEqual(result["status"],"SUBMITTING")
        self.assertFalse(result["retry_order"])
        lookup.assert_called_once_with("BTC_USDT",row["external_oid"])
        post.assert_not_called()

    def test_reconcile_partial_fill_halts_entries_without_claiming_protection(self):
        row,_=worker.create_trade_intent("ADA_USDT","LONG","recovery-partial-001",
                                         stop_loss=0.9,take_profit=1.1)
        worker.transition_trade_intent(row["id"],"PREFLIGHTED")
        worker.claim_trade_intent_for_submission(row["id"])
        order={"externalOid":row["external_oid"],"state":2,"dealVol":3,
               "dealAvgPrice":1.0,"orderId":"ord-partial","positionId":"pos-partial"}
        position={"positionId":"pos-partial","symbol":"ADA_USDT","positionType":1,
                  "state":1,"holdVol":3,"holdAvgPrice":1.0}
        with (mock.patch.object(worker,"mexc_order_by_external_oid",return_value=order),
              mock.patch.object(worker,"find_position_for_fill",return_value=position) as find,
              mock.patch.object(worker,"verify_position_tpsl") as verify):
            result=worker.reconcile_trade_intent(row["id"])
        self.assertEqual(result["error"],"PARTIAL_ORDER_REMAINDER_STILL_OPEN")
        self.assertFalse(result["retry_order"])
        self.assertFalse(worker.get_live_order_switch())
        self.assertEqual(worker.list_emergency_incidents()[-1]["position_id"],"pos-partial")
        verify.assert_not_called()
        self.assertEqual(worker.unresolved_execution_intents()[0]["status"],"FILLED")

    def test_reconcile_fill_requires_exact_position_and_protection(self):
        row,_=worker.create_trade_intent("ETH_USDT","LONG","recovery-filled-001",
                                         stop_loss=90,take_profit=110)
        worker.transition_trade_intent(row["id"],"PREFLIGHTED")
        worker.claim_trade_intent_for_submission(row["id"])
        order={"externalOid":row["external_oid"],"state":3,"dealVol":2,
               "dealAvgPrice":100,"orderId":"ord-1","positionId":"pos-1"}
        position={"positionId":"pos-1","symbol":"ETH_USDT","positionType":1,
                  "state":1,"holdVol":2,"holdAvgPrice":100}
        with (mock.patch.object(worker,"mexc_order_by_external_oid",return_value=order),
              mock.patch.object(worker,"find_position_for_fill",return_value=position),
              mock.patch.object(worker,"verify_position_tpsl",return_value={"verified":True})):
            result=worker.reconcile_trade_intent(row["id"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"],"PROTECTED")
        self.assertEqual(result["position_id"],"pos-1")

    def test_reconcile_unprotected_fill_persists_incident_and_halts_entries(self):
        row,_=worker.create_trade_intent("SOL_USDT","SHORT","recovery-unprotected-001",
                                         stop_loss=110,take_profit=90)
        worker.transition_trade_intent(row["id"],"PREFLIGHTED")
        worker.claim_trade_intent_for_submission(row["id"])
        order={"externalOid":row["external_oid"],"state":3,"dealVol":1,
               "dealAvgPrice":100,"orderId":"ord-2","positionId":"pos-2"}
        position={"positionId":"pos-2","symbol":"SOL_USDT","positionType":2,
                  "state":1,"holdVol":1,"holdAvgPrice":100}
        with (mock.patch.object(worker,"mexc_order_by_external_oid",return_value=order),
              mock.patch.object(worker,"find_position_for_fill",return_value=position),
              mock.patch.object(worker,"verify_position_tpsl",return_value={"verified":False,"status":"TP_SL_MISSING"})):
            result=worker.reconcile_trade_intent(row["id"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"],"FILLED")
        self.assertTrue(result["incident"]["new_entries_disabled"])
        self.assertFalse(result["incident"]["automatic_close"])
        self.assertEqual(worker.list_emergency_incidents()[-1]["position_id"],"pos-2")
        self.assertFalse(worker.get_live_order_switch())

    def test_tpsl_query_uses_documented_unfinished_order_endpoint(self):
        position={"positionId":501,"symbol":"BTC_USDT","positionType":1,"holdVol":1}
        with mock.patch.object(worker,"mexc_private_get",return_value=[]) as api:
            result=worker.verify_position_tpsl(position,90,110)
        self.assertFalse(result["verified"])
        api.assert_called_once_with("/api/v1/private/stoporder/open_orders",
                                    {"symbol":"BTC_USDT"})


    def test_fake_mexc_http_intent_flow_never_submits_real_order(self):
        # Exercise the production HTTP handler end-to-end against fake exchange
        # account responses. The intent route must remain manual-only.
        env = mock.patch.dict(os.environ, {
            "XTRA_APP_TOKEN": "integration-token",
            "MEXC_ACCESS_KEY": "fake-access",
            "MEXC_SECRET_KEY": "fake-secret",
            "MEXC_POSITION_MODE": "1",
        })
        env.start()
        self.addCleanup(env.stop)

        def fake_get(path, params=None):
            if path == "/api/v1/private/account/assets":
                return [{"currency": "USDT", "availableBalance": 1000}]
            if path == "/api/v1/private/position/open_positions":
                return []
            if path == "/api/v1/private/stoporder/open_orders":
                return []
            raise AssertionError("Unexpected fake MEXC endpoint: " + path)

        api_get = mock.patch.object(worker, "mexc_private_get", side_effect=fake_get)
        api_get.start()
        self.addCleanup(api_get.stop)
        daily = mock.patch.object(worker, "bot_daily_loss_status",
                                  return_value={"ok": True, "total_pnl_usdt": 0,
                                                "halt_new_entries": False})
        daily.start()
        self.addCleanup(daily.stop)
        sizing = mock.patch.object(worker, "mexc_contract_sizing", return_value={
            "price": "61000", "volume": "0.01", "estimated_margin_usdt": 25.0
        })
        sizing.start()
        self.addCleanup(sizing.stop)
        submit = mock.patch.object(worker, "mexc_private_post")
        post_mock = submit.start()
        self.addCleanup(submit.stop)

        server = ThreadingHTTPServer(("127.0.0.1", 0), worker.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(lambda: thread.join(timeout=2))

        payload = {
            "symbol": "BTC_USDT", "side": "LONG", "margin": 25, "leverage": 10,
            "stop_loss": 60000, "take_profit": 62000,
            "idempotency_key": "fake-http-flow-000001",
        }
        request = Request("http://127.0.0.1:%s/api/trade/intent" % server.server_port,
                          data=json.dumps(payload).encode(), method="POST",
                          headers={"Content-Type": "application/json",
                                   "X-XTRA-Token": "integration-token"})
        with urlopen(request, timeout=5) as response:
            result = json.loads(response.read().decode())

        self.assertTrue(result["ok"])
        self.assertEqual(result["intent"]["status"], "PREFLIGHTED")
        self.assertFalse(result["orders_enabled"])
        self.assertFalse(result["order_sent"])
        self.assertIn("Manuel işlem modu", result["message"])
        post_mock.assert_not_called()
        self.assertFalse(worker.get_live_order_switch())


if __name__ == "__main__":
    unittest.main()
    def test_mexc_open_positions_accepts_documented_list_payload(self):
        rows=[{"symbol":"BTC_USDT","state":1,"holdVol":1}]
        with mock.patch.object(worker,"mexc_private_get",return_value=rows):
            self.assertEqual(worker.mexc_open_position_rows(),rows)

    def test_mexc_open_positions_accepts_result_list_wrapper(self):
        rows=[{"symbol":"ETH_USDT","state":1,"holdVol":2}]
        with mock.patch.object(worker,"mexc_private_get",return_value={"resultList":rows,"total":1}):
            self.assertEqual(worker.mexc_open_position_rows(),rows)

    def test_mexc_open_positions_rejects_unknown_response_shape(self):
        with mock.patch.object(worker,"mexc_private_get",return_value={"unexpected":"shape"}):
            with self.assertRaisesRegex(RuntimeError,"MEXC_OPEN_POSITIONS_RESPONSE_FORMAT_INVALID"):
                worker.mexc_open_position_rows()

