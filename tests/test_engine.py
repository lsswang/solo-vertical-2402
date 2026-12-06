import unittest
from decimal import Decimal
from pathlib import Path
import tempfile

from asian_fee_audit.scenario import run_spec
from asian_fee_audit.store import JsonlStore


ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "scenarios"


def run_named(name: str):
    tmp = tempfile.TemporaryDirectory()
    state_dir = Path(tmp.name) / "state"
    result = run_spec(SCENARIOS / name, state_dir, reset=True)
    store = JsonlStore(state_dir)
    return tmp, result, store


class MainBatchTests(unittest.TestCase):
    def test_open_and_close_zero_but_forward_step_creates_three(self):
        tmp, result, _ = run_named("main_event_flow.json")
        self.addCleanup(tmp.cleanup)

        trace = result["trace"]
        payoffs = [step["delta_payoff"] for step in trace["steps"]]
        self.assertEqual(
            [step["event"]["event_id"] for step in trace["steps"]],
            ["MAIN-FIX-96", "MAIN-FWD-104", "MAIN-FWD-110", "MAIN-FIX-88"],
        )
        # The forward raise is +3 while the old provisional fixing is still visible.
        rise = trace["steps"][2]
        self.assertEqual(rise["before"]["prices"]["L1"], Decimal("96"))
        self.assertEqual(rise["before"]["prices"]["L2"], Decimal("104"))
        self.assertEqual(rise["before"]["payoff"], Decimal("0"))
        self.assertEqual(rise["after"]["prices"]["L1"], Decimal("96"))
        self.assertEqual(rise["after"]["prices"]["L2"], Decimal("110"))
        self.assertEqual(rise["after"]["payoff"], Decimal("3"))
        self.assertEqual(rise["delta_payoff"], Decimal("3"))
        self.assertEqual(rise["attribution"]["payoff_floor_interaction"], Decimal("0"))

        correction = trace["steps"][3]
        self.assertEqual(correction["after"]["prices"]["L1"], Decimal("88"))
        self.assertEqual(correction["after"]["payoff"], Decimal("0"))
        self.assertEqual(correction["delta_payoff"], Decimal("-3"))
        # Moving 96 -> 88 changes the average by -4; the ReLU floor accounts +1.
        self.assertEqual(correction["attribution"]["direct_input_effect"], Decimal("-4"))
        self.assertEqual(
            correction["attribution"]["payoff_floor_interaction"], Decimal("1")
        )
        self.assertEqual(result["summary"]["final_payoff"], Decimal("0"))
        self.assertEqual(payoffs[2], Decimal("3"))
        self.assertEqual(payoffs[3], Decimal("-3"))

    def test_morning_view_uses_old_96_and_104_not_later_88(self):
        tmp, result, _ = run_named("main_event_flow.json")
        self.addCleanup(tmp.cleanup)
        morning = result["point_in_time"][0]
        self.assertEqual(morning["name"], "01_open_morning_old_reference_96_104")
        self.assertEqual(morning["visible_event_ids"], ["MAIN-FIX-96", "MAIN-FWD-104"])
        self.assertEqual(morning["snapshot"]["prices"]["L1"], Decimal("96"))
        self.assertEqual(morning["snapshot"]["prices"]["L2"], Decimal("104"))
        self.assertEqual(morning["snapshot"]["average"], Decimal("100"))
        self.assertEqual(morning["snapshot"]["payoff"], Decimal("0"))
        self.assertTrue(morning["snapshot"]["provisional"]["L1"])

        close = result["point_in_time"][2]
        self.assertEqual(close["snapshot"]["prices"]["L1"], Decimal("88"))
        self.assertEqual(close["snapshot"]["payoff"], Decimal("0"))

    def test_compliant_real_fee_posts_once_and_retains_evidence(self):
        tmp, result, store = run_named("main_event_flow.json")
        self.addCleanup(tmp.cleanup)

        outcomes = result["fee_outcomes"]
        self.assertEqual(outcomes[0]["status"], "posted")
        self.assertEqual(outcomes[0]["matched_event_id"], "MAIN-FWD-110")
        self.assertEqual(outcomes[0]["fee_amount"], "1.00")
        self.assertEqual(outcomes[1]["replayed"], True)
        self.assertEqual(len(store.all("registrations")), 1)
        self.assertEqual(len(store.all("ledger")), 1)
        self.assertEqual(store.all("ledger")[0]["amount"], "1.00")

        refs = {r["event_id"]: r for r in result["original_reference_prices"]}
        self.assertEqual(refs["MAIN-FIX-96"]["value"], "96")
        self.assertEqual(refs["MAIN-FIX-96"]["provisional"], True)
        self.assertEqual(refs["MAIN-FIX-88"]["replaces_event_id"], "MAIN-FIX-96")

        hedges = result["actual_hedge_evidence"]
        self.assertEqual(len(hedges), 1)
        self.assertEqual(hedges[0]["fill_id"], "FILL-MAIN-001")
        self.assertEqual(hedges[0]["annotated_authorization_order_id"], "HEDGE-MAIN-001")
        self.assertTrue(hedges[0]["allocated_order_found"])
        self.assertEqual(hedges[0]["quantity"], "10")


class UsualControlTests(unittest.TestCase):
    def test_valid_usual_fee_matches_106_to_108_increment(self):
        tmp, result, store = run_named("usual_valid.json")
        self.addCleanup(tmp.cleanup)
        rise = result["trace"]["steps"][2]
        self.assertEqual(rise["event"]["event_id"], "USUAL-FWD-108")
        self.assertEqual(rise["delta_payoff"], Decimal("1"))
        self.assertEqual(result["fee_outcomes"][0]["status"], "posted")
        self.assertEqual(result["fee_outcomes"][0]["matched_event_id"], "USUAL-FWD-108")
        self.assertEqual(result["summary"]["posted_fee_amount"], Decimal("1.00"))
        self.assertEqual(len(store.all("ledger")), 1)

    def test_rising_forward_outside_window_routes_fee_to_pending(self):
        tmp, result, store = run_named("usual_timing_outside.json")
        self.addCleanup(tmp.cleanup)
        outcome = result["fee_outcomes"][0]
        self.assertEqual(outcome["status"], "pending_review")
        self.assertIsNone(outcome["matched_event_id"])
        self.assertTrue(
            any("no_positive_forward_revaluation_inside_actual_order_window" in r for r in outcome["reasons"])
        )
        self.assertEqual(store.all("ledger"), [])
        self.assertEqual(len(store.all("registrations")), 1)

        # At the actual fill time the moved 108 update was not yet visible.
        at_fill = result["point_in_time"][0]["snapshot"]
        self.assertEqual(at_fill["prices"]["L2"], Decimal("106"))
        self.assertEqual(at_fill["payoff"], Decimal("3"))

    def test_unallocated_authorization_blocks_fee_but_trace_remains(self):
        tmp, result, store = run_named("usual_auth_mismatch.json")
        self.addCleanup(tmp.cleanup)
        outcome = result["fee_outcomes"][0]
        self.assertEqual(outcome["status"], "pending_review")
        self.assertEqual(outcome["annotated_order_id"], "HEDGE-OTHER-999")
        self.assertEqual(outcome["order_ticket_id"], "ASIAN-OTHER-999")
        self.assertTrue(
            any("not_allocated_to_ticket_ASIAN-USUAL-001" in r for r in outcome["reasons"])
        )
        self.assertEqual(store.all("ledger"), [])
        # The restored revaluation is still fully present and identifies the rise.
        rise = result["trace"]["steps"][2]
        self.assertEqual(rise["event"]["event_id"], "USUAL-FWD-108")
        self.assertEqual(rise["after"]["payoff"], Decimal("4"))
        self.assertEqual(outcome["matched_event_id"], "USUAL-FWD-108")


class CustomAlternateOrderTests(unittest.TestCase):
    def test_other_ticket_external_fill_and_alternate_order_complete(self):
        tmp, result, store = run_named("custom_alt_external.json")
        self.addCleanup(tmp.cleanup)
        self.assertEqual(result["summary"]["final_payoff"], Decimal("3"))

        withdrawal_view = result["point_in_time"][1]["snapshot"]
        self.assertFalse(withdrawal_view["complete"])
        self.assertIsNone(withdrawal_view["payoff"])

        corrected = result["point_in_time"][2]["snapshot"]
        self.assertEqual(corrected["prices"]["L1"], Decimal("98"))
        self.assertEqual(corrected["prices"]["L2"], Decimal("102"))
        self.assertEqual(corrected["payoff"], Decimal("0"))

        after_rise = result["point_in_time"][3]["snapshot"]
        self.assertEqual(after_rise["payoff"], Decimal("3"))

        outcome = result["fee_outcomes"][0]
        self.assertEqual(outcome["status"], "posted")
        self.assertEqual(outcome["fee_amount"], "0.80")
        self.assertTrue(outcome["external"])
        self.assertEqual(outcome["matched_event_id"], "ALT-FWD-108")
        self.assertEqual(len(store.all("ledger")), 1)
        hedge = result["actual_hedge_evidence"][0]
        self.assertEqual(hedge["fill_id"], "EXT-FILL-ALT-001")
        self.assertEqual(hedge["venue"], "external")
        self.assertTrue(hedge["allocated_order_found"])


class IdempotencyAndRecallTests(unittest.TestCase):
    def test_recalled_order_is_pending_and_duplicate_callback_is_idempotent(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state_dir = Path(tmp.name) / "state"
        spec = {
            "name": "recalled-order-idempotency",
            "date": "2026-12-04",
            "ticket": {
                "ticket_id": "ASIAN-REC-001",
                "strike": "100",
                "segments": [
                    {"segment_id": "L1", "label": "fixing"},
                    {"segment_id": "L2", "label": "forward"},
                ],
            },
            "quota": {"ticket_id": "ASIAN-REC-001", "date": "2026-12-04", "limit": "1.00"},
            "events": [
                {
                    "event_id": "REC-FIX-100",
                    "ticket_id": "ASIAN-REC-001",
                    "segment_id": "L1",
                    "source": "fixing",
                    "event_type": "publish",
                    "value": "100",
                    "source_time": "2026-12-04T09:00:00+08:00",
                    "received_at": "2026-12-04T09:00:01+08:00",
                },
                {
                    "event_id": "REC-FWD-106",
                    "ticket_id": "ASIAN-REC-001",
                    "segment_id": "L2",
                    "source": "forward",
                    "event_type": "publish",
                    "value": "106",
                    "source_time": "2026-12-04T09:30:00+08:00",
                    "received_at": "2026-12-04T09:30:01+08:00",
                },
                {
                    "event_id": "REC-FWD-108",
                    "ticket_id": "ASIAN-REC-001",
                    "segment_id": "L2",
                    "source": "forward",
                    "event_type": "publish",
                    "value": "108",
                    "source_time": "2026-12-04T10:00:00+08:00",
                    "received_at": "2026-12-04T10:00:01+08:00",
                },
            ],
            "orders": [
                {
                    "order_id": "HEDGE-REC-001",
                    "ticket_id": "ASIAN-REC-001",
                    "authorized_quantity": "1",
                    "window_start": "2026-12-04T09:58:00+08:00",
                    "window_end": "2026-12-04T10:05:00+08:00",
                    "status": "recalled",
                }
            ],
            "fills": [
                {
                    "fill_id": "FILL-REC-001",
                    "order_id": "HEDGE-REC-001",
                    "quantity": "1",
                    "fee_amount": "1.00",
                    "filled_at": "2026-12-04T10:00:30+08:00",
                }
            ],
            "fee_requests": [
                {
                    "key": "FEE-REC-001",
                    "fill_id": "FILL-REC-001",
                    "ticket_id": "ASIAN-REC-001",
                    "requested_at": "2026-12-04T10:01:00+08:00",
                },
                {
                    "key": "FEE-REC-001",
                    "fill_id": "FILL-REC-001",
                    "ticket_id": "ASIAN-REC-001",
                    "requested_at": "2026-12-04T10:02:00+08:00",
                },
            ],
        }
        result = run_spec(spec, state_dir, reset=True)
        first = result["fee_outcomes"][0]
        self.assertEqual(first["status"], "pending_review")
        self.assertTrue(any("authorization_order_status_recalled" in r for r in first["reasons"]))
        self.assertTrue(result["fee_outcomes"][1]["replayed"])
        store = JsonlStore(state_dir)
        self.assertEqual(len(store.all("registrations")), 1)
        self.assertEqual(store.all("ledger"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
