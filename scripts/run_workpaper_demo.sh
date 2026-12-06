#!/usr/bin/env bash
# End-to-end replay for the external-valuation-workpaper exercise.
#
#   1. the supplied late-old-quote short repro (known_issues/timing.py)
#   2. the full unittest suite (timing guard + desk state machine)
#   3. the normal confirmed-correction scenario
#   4. the close-deadline one-shift scenario (three tracks + negative controls)
#   5. the single-intake change register and key ledger evidence
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== 1. supplied short repro: late old quote must not overwrite 108/4 =="
python3 known_issues/timing.py

echo
echo "== 2. unit tests =="
python3 -m unittest discover -s tests -v 2>&1 | tail -8

echo
echo "== 3. normal confirmed correction (open period) =="
python3 -m asian_fee_audit.cli desk-run \
  --spec scenarios/workpaper_normal.json \
  --state-dir runs/answer/workpaper-normal \
  --reset >/tmp/wp_normal.json
jq '{counts, changed_papers: [.paper_change_register[] | select(.changed) | {paper_id, original_payoff: .original_payoff, latest_payoff: .latest_payoff, slip_ids}], inbox: [.inbox[] | {inbox_id, status, disposition, slip_id}]}' /tmp/wp_normal.json

echo
echo "== 4. close-deadline one-shift scenario =="
python3 -m asian_fee_audit.cli desk-run \
  --spec scenarios/workpaper_close.json \
  --state-dir runs/answer/workpaper-close \
  --reset >/tmp/wp_close.json
jq '{counts, commitment: .answer.this_period_commitment}' /tmp/wp_close.json

echo
echo "== 5. single intake entry: which workpapers were actually changed =="
python3 -m asian_fee_audit.cli desk-status \
  --state-dir runs/answer/workpaper-close \
  --view papers | jq -r '.[] | [.paper_id, .period_id, .domain, (.changed|tostring), (.correction_count|tostring), (.slip_ids|join(",")), ((.original.payoff // "-")|tostring), ((.latest_view.payoff // "-")|tostring)] | @tsv'

echo
echo "== 6. correction slips and append-only simulation ledger =="
python3 -m asian_fee_audit.cli desk-status \
  --state-dir runs/answer/workpaper-close \
  --view slips | jq '{slips: [.correction_slips[] | {slip_id, kind: .slip_kind, paper: .paper_id, before: .value_before.payoff, after: .value_after.payoff, verification: .verification_id}], entries: [.correction_ledger_entries[] | {entry_id, type: .entry_type, paper: .paper_id, delta: .delta_payoff, append_only}]}'

echo
echo "== 7. vouchers, entitlements, handovers and period lock =="
python3 -m asian_fee_audit.cli desk-status \
  --state-dir runs/answer/workpaper-close \
  --view handovers | jq '{entitlements: [.entitlements[] | {id: .entitlement_id, status, voucher: .voucher_id, handover: .handover_id, slip: .slip_id}], handovers: [.handovers[] | {id: .handover_id, source: .source_paper_id, target: .target_paper_id, status, slip: .accepted_slip_id, reason: .route_reason}], locks: [.period_locks[] | {lock_id, period: .period_id, at: .locked_at, by: .locked_by}]}'

echo
echo "Done. Artifacts:"
echo "  runs/answer/workpaper-normal/   (wp_result.json + JSONL logs)"
echo "  runs/answer/workpaper-close/    (wp_result.json + JSONL logs)"
echo "See WORKPAPER_DESK.md for the settled close policy and commands."
