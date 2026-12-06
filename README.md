# Asian option revaluation & hedge-fee audit

A dependency-free Python CLI for the Chinese operational exercise in
`RUNBOOK.md`. It replays exchange fixings (publish / withdraw / correct / arrival
order), independent forward quote updates, timestamped Asian-option revaluations,
broker fills, order authorization, intraday fee quota and idempotent fee posting.

## Quick start

```bash
cd /workspace
python3 -m unittest discover -s tests -v
./scripts/run_demo.sh
```

Run one arbitrary scenario:

```bash
python3 -m asian_fee_audit.cli run-spec \
  --spec scenarios/custom_alt_external.json \
  --state-dir runs/answer/custom-alt-external \
  --reset
```

Inspect the audit chain and fee ledger:

```bash
python3 -m asian_fee_audit.cli trace --state-dir runs/demo/main_event_flow
python3 -m asian_fee_audit.cli trace \
  --state-dir runs/demo/main_event_flow \
  --as-of 2026-12-04T09:06:00+08:00
python3 -m asian_fee_audit.cli fees --state-dir runs/demo/main_event_flow
python3 -m asian_fee_audit.cli hedges --state-dir runs/demo/main_event_flow
```

See [`RUNBOOK.md`](RUNBOOK.md) for the chosen event-by-event recognition flow,
expected conclusions, negative controls and the exact alternate-order/external-fill
command.
