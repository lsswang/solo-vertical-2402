#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "== unit tests =="
python3 -m unittest discover -s tests -v

echo
echo "== run every valuation scenario =="
for name in main_event_flow usual_valid usual_timing_outside usual_auth_mismatch custom_alt_external; do
  spec="scenarios/${name}.json"
  echo "-- $name"
  python3 -m asian_fee_audit.cli run-spec \
    --spec "$spec" \
    --state-dir "runs/demo/$name" \
    --reset
done
# The external-workpaper desk specs (workpaper_*.json) are driven by
# scripts/run_workpaper_demo.sh via the desk-run command.

echo
echo "== main trace: event deltas and interaction =="
python3 -m asian_fee_audit.cli trace \
  --state-dir runs/demo/main_event_flow \
  | jq '{
      events: [.steps[] | {
        seq,
        event_id: .event.event_id,
        source: .event.source,
        type: .event.event_type,
        old: .before.prices,
        new: .after.prices,
        before_payoff: .before.payoff,
        after_payoff: .after.payoff,
        delta: .delta_payoff,
        attribution: .attribution
      }],
      final_payoff: .final.payoff
    }'

echo
echo "== main fee ledger =="
python3 -m asian_fee_audit.cli fees --state-dir runs/demo/main_event_flow | jq '{
  registrations: [.registrations[] | {
    id: .registration_id,
    fill: .fill_id,
    order: .annotated_order_id,
    fee: .fee_amount,
    status: .status,
    reasons: .reasons,
    matched: .matched_event_id,
    replayed: .replayed
  }],
  ledger: .accounting_ledger
}'

echo
echo "== custom alternate-order external fill =="
python3 -m asian_fee_audit.cli run-spec \
  --spec scenarios/custom_alt_external.json \
  --state-dir runs/custom-alt-external \
  --reset | jq '{summary, fee_outcomes}'

echo
echo "Done. Full reports are under runs/demo/<scenario>/result.json and runs/custom-alt-external/result.json"
