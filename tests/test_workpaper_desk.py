"""Tests for the late-quote timing fix and the external-workpaper desk flow.

Covers:
* the supplied short repro ``known_issues/timing.py`` (old quote overwrites new);
* the governed valuation chain's late-ordinary-quote suppression and confirmed
  correction classification;
* the publication desk effective chain / separate upstream evidence;
* the receiving desk's period/domain/permission gates, correction slips,
  append-only correction ledger, voucher entitlements, lock sweep and
  next-period handover;
* the two scripted end-to-end scenarios under ``scenarios/``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from asian_fee_audit.desk_scenario import run_desk_exercise
from asian_fee_audit.model import MarketEvent, Ticket
from asian_fee_audit.publication import build_feed_chain
from asian_fee_audit.store import JsonlStore
from asian_fee_audit.workpapers import ReceivingDesk
from asian_fee_audit.valuation import snapshot_at, build_trace

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = ROOT / "scenarios"


def run_desk_named(name: str):
    tmp = tempfile.TemporaryDirectory()
    state_dir = Path(tmp.name) / "desk"
    result = run_desk_exercise(SCENARIOS / name, state_dir, reset=True)
    return tmp, result, state_dir


def synthetic_late_case():
    """Same synthetic late-old-quote case as known_issues/timing.py."""
    base = json.loads((SCENARIOS / "usual_valid.json").read_text(encoding="utf-8"))
    base["events"].append(
        dict(
            base["events"][-1],
            event_id="old-quote-arrives-later",
            value="107",
            source_time="2026-12-04T09:45:00+08:00",
            received_at="2026-12-04T10:01:10+08:00",
            note="Synthetic older quote arrives late",
        )
    )
    ticket = Ticket.from_dict(base["ticket"])
    events = [MarketEvent.from_dict(e) for e in base["events"]]
    return base, ticket, events


class TimingFixTests(unittest.TestCase):
    def test_supplied_known_issue_short_example_passes(self):
        proc = subprocess.run(
            [sys.executable, "-B", "known_issues/timing.py"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("the current synthetic source is 108", proc.stdout)

    def test_late_old_quote_is_suppressed_not_applied(self):
        _, ticket, events = synthetic_late_case()
        trace = build_trace(ticket, events)
        self.assertEqual(trace["late_suppressed_event_ids"], ["old-quote-arrives-later"])
        self.assertIn("USUAL-FWD-108", trace["adopted_event_ids"])

        late_step = trace["steps"][-1]
        application = late_step["application"]
        self.assertFalse(application["applied"])
        self.assertEqual(application["outcome"], "suppressed_late_ordinary_quote")
        self.assertTrue(application["regression_prevented"])
        # Naive last-write-wins would have produced 107 -> payoff 3.5.
        self.assertEqual(application["naive_counterfactual"]["payoff"], Decimal("3.5"))
        # The adopted trajectory stays at 108 -> payoff 4.
        self.assertEqual(late_step["after"]["prices"]["L2"], Decimal("108"))
        self.assertEqual(late_step["after"]["payoff"], Decimal("4"))

    def test_point_in_time_view_after_late_arrival_keeps_new_value(self):
        _, ticket, events = synthetic_late_case()
        view = snapshot_at(ticket, events, "2026-12-04T10:03:00+08:00")
        self.assertEqual(view["snapshot"]["prices"]["L2"], Decimal("108"))
        self.assertEqual(view["snapshot"]["payoff"], Decimal("4"))
        # The late event is still visible evidence in the query window.
        self.assertIn("old-quote-arrives-later", view["visible_event_ids"])

    def test_genuinely_newer_quote_arriving_late_still_advances(self):
        # A late receipt of a quote whose effective time is newer must apply.
        _, ticket, events = synthetic_late_case()
        events.append(
            MarketEvent.from_dict(
                {
                    "event_id": "newer-quote-late-receipt",
                    "ticket_id": "ASIAN-USUAL-001",
                    "segment_id": "L2",
                    "source": "forward",
                    "event_type": "publish",
                    "value": "109",
                    "source_time": "2026-12-04T10:30:00+08:00",
                    "received_at": "2026-12-04T10:05:00+08:00",
                }
            )
        )
        trace = build_trace(ticket, events)
        self.assertEqual(trace["late_suppressed_event_ids"], ["old-quote-arrives-later"])
        final = trace["final"]
        self.assertEqual(final["prices"]["L2"], Decimal("109"))
        self.assertEqual(final["payoff"], Decimal("4.5"))


class PublicationChainTests(unittest.TestCase):
    def test_normal_scenario_chain_classifies_everything(self):
        spec = json.loads((SCENARIOS / "workpaper_normal.json").read_text(encoding="utf-8"))
        manifest = build_feed_chain(spec["valuations"][0])
        classes = [(n["version_id"], n["revision_class"]) for n in manifest["chain_nodes"]]
        correction = [n for n in manifest["chain_nodes"] if n["revision_class"] == "confirmed_correction"]
        self.assertEqual(len(correction), 1)
        node = correction[0]
        self.assertEqual(node["version_id"], "VALV-ASIAN-WP-NORMAL-001-S05")
        self.assertEqual(node["payoff"], Decimal("3"))
        self.assertEqual(node["change"]["old_payoff"], Decimal("4"))
        self.assertEqual(node["correction"]["confirmation_id"], "CONF-N-CORR-98")
        # Confirmation time drives the publication time of the correction version.
        self.assertEqual(node["published_at"], "2026-11-20T10:40:00+08:00")
        self.assertEqual(len(manifest["late_arrivals"]), 1)
        late = manifest["late_arrivals"][0]
        self.assertEqual(late["event_id"], "N-FWD-LATE-107")
        self.assertEqual(late["naive_counterfactual"]["payoff"], Decimal("3.5"))
        self.assertEqual(late["adopted_payoff"], Decimal("4"))
        self.assertTrue(late["regression_prevented"])
        kinds = {e["kind"] for e in manifest["upstream_evidence"]}
        self.assertIn("market_event", kinds)
        self.assertIn("correction_confirmation", kinds)
        self.assertEqual(manifest["pending_corrections"], [])

    def test_unconfirmed_correction_is_held_not_published(self):
        spec = json.loads((SCENARIOS / "workpaper_close.json").read_text(encoding="utf-8"))
        feed = json.loads(json.dumps(spec["valuations"][0]))  # deep copy
        feed["correction_confirmations"] = []  # strip separate confirmation
        manifest = build_feed_chain(feed)
        self.assertFalse(
            any(n["trigger_event_id"] == "C1-FIX-CORR-95" for n in manifest["chain_nodes"])
        )
        pending = manifest["pending_corrections"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["event_id"], "C1-FIX-CORR-95")
        self.assertEqual(pending[0]["confirmation_status"], "pending")


class NormalDeskScenarioTests(unittest.TestCase):
    def setUp(self):
        self.tmp, self.result, self.state = run_desk_named("workpaper_normal.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_routine_correction_creates_one_append_only_slip(self):
        c = self.result["counts"]
        self.assertEqual(c["slips"], 1)
        self.assertEqual(c["correction_entries"], 1)
        self.assertEqual(c["correction_posted_items"], 1)
        self.assertEqual(c["late_notices"], 1)
        self.assertEqual(c["papers_changed"], 1)

        register = {p["paper_id"]: p for p in self.result["paper_change_register"]}
        paper = register["WP-NORMAL-001"]
        self.assertTrue(paper["changed"])
        self.assertEqual(paper["slip_ids"], ["SLIP-WP-NORMAL-001-001"])
        self.assertEqual(paper["original"]["payoff"], "4")
        self.assertEqual(paper["latest_view"]["payoff"], "3")

        slip = self.result["correction_slips"][0]
        self.assertEqual(slip["status"], "approved")
        self.assertEqual(slip["slip_kind"], "correction")
        self.assertTrue(slip["append_only"])
        self.assertEqual(slip["verification_id"], "REV-N-CORR-98")
        self.assertEqual(slip["value_before"]["payoff"], "4")
        self.assertEqual(slip["value_after"]["payoff"], "3")

        entry = self.result["correction_ledger_entries"][0]
        self.assertEqual(entry["entry_id"], "CORR-JE-SLIP-WP-NORMAL-001-001")
        self.assertTrue(entry["append_only"])
        self.assertTrue(entry["does_not_reverse_original_entry"])

        # Duplicate commit was idempotent: only one slip/entry line on disk.
        store = JsonlStore(self.state)
        self.assertEqual(len(store.all("wp_slips")), 1)
        self.assertEqual(len(store.all("wp_correction_entries")), 1)
        self.assertEqual(len(store.all("wp_originals")), 1)
        original = store.all("wp_originals")[0]
        self.assertEqual(original["original_snapshot"]["payoff"], "4")

        last_commit = self.result["action_results"][-1]["result"]
        self.assertTrue(last_commit["replayed"])
        self.assertEqual(last_commit["slip"]["slip_id"], "SLIP-WP-NORMAL-001-001")

    def test_late_quote_reaches_same_intake_as_no_effect_notice(self):
        inbox = {i["inbox_id"]: i for i in self.result["inbox"]}
        notice = inbox["INBOX-LATE-ASIAN-WP-NORMAL-001-N-FWD-LATE-107"]
        self.assertEqual(notice["status"], "no_paper_effect")
        self.assertIsNone(notice["slip_id"])
        self.assertEqual(notice["naive_payoff"], "3.5")
        self.assertEqual(notice["adopted_payoff"], "4")


class CloseDeadlineScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.state = Path(cls.tmp.name) / "desk"
        cls.result = run_desk_exercise(SCENARIOS / "workpaper_close.json", cls.state, reset=True)
        cls.spec = json.loads((SCENARIOS / "workpaper_close.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_overall_counts_and_policy_commitment(self):
        c = self.result["counts"]
        self.assertEqual(
            c,
            {
                "inbox_items": 6,
                "correction_posted_items": 2,
                "entitlements_reserved": 0,
                "entitlements_converted": 1,
                "entitlements_carried": 1,
                "slips": 4,
                "correction_entries": 4,
                "handovers": 2,
                "handovers_accepted_next_period": 2,
                "period_locks": 1,
                "reverifications": 4,
                "rejected_items": 1,
                "late_notices": 1,
                "papers_changed": 4,
            },
        )
        answer = self.result["answer"]
        self.assertEqual(
            answer["this_period_commitment"]["committed_corrections"],
            ["WP-CLOSE-001", "WP-CLOSE-002"],
        )
        self.assertEqual(
            answer["this_period_commitment"]["not_committed_but_transferred"],
            ["WP-CLOSE-003", "WP-CLOSE-004"],
        )
        self.assertTrue(answer["this_period_commitment"]["original_accounts_retained_for_comparison"])

    def test_track_a_on_duty_reverified_slip_changes_wp001(self):
        register = {p["paper_id"]: p for p in self.result["paper_change_register"]}
        p1 = register["WP-CLOSE-001"]
        self.assertEqual(p1["period_id"], "SEM-2026-FALL")
        self.assertTrue(p1["changed"])
        self.assertEqual(p1["slip_ids"], ["SLIP-WP-CLOSE-001-001"])
        self.assertEqual(p1["original"]["payoff"], "1.5")
        self.assertEqual(p1["latest_view"]["payoff"], "0.5")

        inbox = {i["inbox_id"]: i for i in self.result["inbox"]}
        item = inbox["INBOX-WP-CLOSE-001-VALV-ASIAN-CLOSE-001-S05"]
        self.assertEqual(item["status"], "correction_posted")
        self.assertEqual(item["slip_id"], "SLIP-WP-CLOSE-001-001")

    def test_track_b_voucher_reservation_then_reverification_converts_wp002(self):
        register = {p["paper_id"]: p for p in self.result["paper_change_register"]}
        p2 = register["WP-CLOSE-002"]
        self.assertTrue(p2["changed"])
        self.assertEqual(p2["original"]["payoff"], "4")
        self.assertEqual(p2["latest_view"]["payoff"], "2.5")

        entitlements = {e["entitlement_id"]: e for e in self.result["entitlements"]}
        ent = entitlements["ENT-WP-CLOSE-002-01"]
        self.assertEqual(ent["status"], "converted_to_slip")
        self.assertEqual(ent["voucher_id"], "VOUCHER-CLOSE-002")
        self.assertEqual(ent["slip_id"], "SLIP-WP-CLOSE-002-001")

        slip = next(s for s in self.result["correction_slips"] if s["paper_id"] == "WP-CLOSE-002")
        self.assertEqual(slip["entitlement_id"], "ENT-WP-CLOSE-002-01")
        self.assertEqual(slip["verification_id"], "REV-C2-CORR-105")

    def test_track_b_rollover_and_track_c_handover_received_next_period(self):
        register = {p["paper_id"]: p for p in self.result["paper_change_register"]}
        # Source-period papers are NOT changed this period; originals stand.
        for pid, original_payoff in (("WP-CLOSE-003", "2"), ("WP-CLOSE-004", "2.5")):
            p = register[pid]
            self.assertFalse(p["changed"], msg=pid)
            self.assertEqual(p["correction_count"], 0)
            self.assertEqual(p["original"]["payoff"], original_payoff)

        # Carry papers in the next semester ARE changed by new append-only slips.
        c3 = register["WP-SPRING-CARRY-003"]
        c4 = register["WP-SPRING-CARRY-004"]
        self.assertTrue(c3["changed"])
        self.assertEqual(c3["latest_view"]["payoff"], "1")
        self.assertTrue(c4["changed"])
        self.assertEqual(c4["latest_view"]["payoff"], "1.5")

        handovers = {h["handover_id"]: h for h in self.result["handovers"]}
        h1 = handovers["HANDOFF-SEM-2026-FALL-001"]
        h2 = handovers["HANDOFF-SEM-2026-FALL-002"]
        self.assertEqual(h1["source_paper_id"], "WP-CLOSE-003")
        self.assertEqual(h1["target_paper_id"], "WP-SPRING-CARRY-003")
        self.assertEqual(h1["status"], "accepted_in_next_period")
        self.assertEqual(h1["accepted_slip_id"], "SLIP-WP-SPRING-CARRY-003-001")
        self.assertIn("voucher_reserved", h1["route_reason"])
        self.assertEqual(h2["source_paper_id"], "WP-CLOSE-004")
        self.assertEqual(h2["target_paper_id"], "WP-SPRING-CARRY-004")
        self.assertEqual(h2["accepted_slip_id"], "SLIP-WP-SPRING-CARRY-004-001")
        self.assertIn("no_voucher", h2["route_reason"])

        entitlements = {e["entitlement_id"]: e for e in self.result["entitlements"]}
        self.assertEqual(entitlements["ENT-WP-CLOSE-003-02"]["status"], "carried_forward")
        self.assertEqual(
            entitlements["ENT-WP-CLOSE-003-02"]["handover_id"], "HANDOFF-SEM-2026-FALL-001"
        )

        carry_slips = [s for s in self.result["correction_slips"] if s["slip_kind"] == "carryforward_correction"]
        self.assertEqual({s["paper_id"] for s in carry_slips}, {"WP-SPRING-CARRY-003", "WP-SPRING-CARRY-004"})
        for entry in self.result["correction_ledger_entries"]:
            self.assertTrue(entry["append_only"])
            self.assertTrue(entry["does_not_reverse_original_entry"])

    def test_domain_gate_rejects_fx_paper_at_single_intake(self):
        inbox = {i["inbox_id"]: i for i in self.result["inbox"]}
        rejected = inbox["INBOX-WP-FX-009-VALV-FX-TEACH-001-S03"]
        self.assertEqual(rejected["status"], "rejected")
        self.assertIn("domain_not_allowed_for_room:RCV-ROOM-2:fx_spot_book", rejected["reasons"])
        self.assertIsNone(rejected["slip_id"])

    def test_permission_and_reverification_denials_are_recorded(self):
        by_target = {}
        for action in self.result["action_results"]:
            res = action["result"]
            if action["action"] == "commit-slip" and isinstance(res, dict):
                by_target[(action["at"], action["actor"])] = res
        denied_clerk = next(
            r for key, r in by_target.items() if key[1] == "INTAKE-CLERK-ZHOU"
        )
        self.assertFalse(denied_clerk["ok"])
        self.assertTrue(
            any("actor_not_authorized_to_approve_paper" in reason for reason in denied_clerk["reasons"])
        )
        late_commit = next(
            r for key, r in by_target.items() if key[0] == "2026-12-06T17:55:00+08:00"
        )
        self.assertFalse(late_commit["ok"])
        self.assertIn("on_duty_reverification_not_completed_before_commit", late_commit["reasons"])

    def test_period_lock_is_separate_and_blocks_late_commit(self):
        locks = self.result["period_locks"]
        self.assertEqual(len(locks), 1)
        lock = locks[0]
        self.assertEqual(lock["period_id"], "SEM-2026-FALL")
        self.assertEqual(lock["locked_by"], "RCV-CONTROLLER-CHEN")
        self.assertTrue(lock["separate_from_upstream_evidence"])

        store = JsonlStore(self.state)
        desk = ReceivingDesk(store, self.spec)
        # Re-locking is idempotent and adds no second lock record.
        again = desk.finalize_period(period_id="SEM-2026-FALL", at="2026-12-06T19:00:00+08:00",
                                     actor="RCV-CONTROLLER-CHEN")
        self.assertTrue(again["replayed"])
        self.assertEqual(len(store.all("wp_locks")), 1)

        # A late approval attempt on the handed-over C3 item hits the lock gate.
        attempt = desk.commit_correction(
            actor="RCV-CONTROLLER-CHEN", at="2026-12-06T19:00:00+08:00",
            target_ref="C3-FIX-CORR-98",
        )
        self.assertFalse(attempt["ok"])
        self.assertTrue(any("period_locked:LOCK-" in r for r in attempt["reasons"]))

    def test_unauthorized_reverifier_is_rejected(self):
        store = JsonlStore(self.state)
        desk = ReceivingDesk(store, self.spec)
        record = desk.record_reverification(
            verification_id="REV-BAD-ACTOR",
            paper_id="WP-CLOSE-001",
            target_ref="C1-FIX-CORR-95",
            verifier="EXTERNAL-AUDITOR-X",
            at="2026-12-06T19:05:00+08:00",
        )
        self.assertFalse(record["accepted"])
        self.assertTrue(any("verifier_not_authorized" in r for r in record["reasons"]))

    def test_single_intake_query_shows_exactly_which_papers_changed(self):
        store = JsonlStore(self.state)
        desk = ReceivingDesk(store, self.spec)
        register = desk.paper_change_register()
        changed_current = sorted(
            p["paper_id"] for p in register
            if p["period_id"] == "SEM-2026-FALL" and p["changed"]
        )
        self.assertEqual(changed_current, ["WP-CLOSE-001", "WP-CLOSE-002"])
        changed_all = sorted(p["paper_id"] for p in register if p["changed"])
        self.assertEqual(
            changed_all,
            ["WP-CLOSE-001", "WP-CLOSE-002", "WP-SPRING-CARRY-003", "WP-SPRING-CARRY-004"],
        )
        inbox = desk.inbox_query()
        self.assertEqual(len(inbox), 6)
        self.assertTrue(all(i.get("single_entry") == "INTAKE-RCV-ROOM-2" for i in inbox if i.get("single_entry")))

    def test_cli_desk_status_views_work(self):
        proc = subprocess.run(
            [sys.executable, "-m", "asian_fee_audit.cli", "desk-status",
             "--state-dir", str(self.state), "--view", "papers"],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        rows = json.loads(proc.stdout)
        self.assertIn("WP-CLOSE-001", {r["paper_id"] for r in rows})


if __name__ == "__main__":
    unittest.main(verbosity=2)
