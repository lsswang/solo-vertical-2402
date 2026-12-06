# Asian option revaluation & hedge-fee audit

A dependency-free Python CLI for the Chinese operational exercise in
`RUNBOOK.md`. It replays exchange fixings (publish / withdraw / correct / arrival
order), independent forward quote updates, timestamped Asian-option revaluations,
broker fills, order authorization, intraday fee quota and idempotent fee posting.

A second vertical adds the **external valuation workpaper** flow documented in
[`WORKPAPER_DESK.md`](WORKPAPER_DESK.md): a timing-safe valuator (late old
quotes no longer regress the adopted trajectory), a valuation publication desk
that builds the old/new effective chain and separates late ordinary quotes from
confirmed corrections, and an independent workpaper receiving desk that manages
semester periods, allowed domains and per-paper permissions, raises append-only
correction slips in a simulation ledger, reserves voucher-backed pending
entitlements, locks periods separately and hands un-correctable items to the
next period's controller.

## Quick start

```bash
cd /workspace
python3 -m unittest discover -s tests -v   # 26 tests (8 fee-audit + 18 workpaper/timing)
./scripts/run_demo.sh                       # original 5 valuation scenarios + fee audit
./scripts/run_workpaper_demo.sh             # timing repro + workpaper normal/close scenarios
```

The supplied late-old-quote short repro (the G1 timeline guard) is:

```bash
python3 known_issues/timing.py              # must print "source is 108 ... payoff is 4", exit 0
```

The timing fix was first reviewed in a dedicated worktree:

```bash
git worktree list   # /workspace/.worktrees/valuator-timing on fix/late-quote-timing
```

Run one arbitrary scenario:

```bash
python3 -m asian_fee_audit.cli run-spec \
  --spec scenarios/custom_alt_external.json \
  --state-dir runs/answer/custom-alt-external \
  --reset
```

Run the close-deadline workpaper exercise and query the single intake:

```bash
python3 -m asian_fee_audit.cli desk-run \
  --spec scenarios/workpaper_close.json \
  --state-dir runs/answer/workpaper-close \
  --reset
python3 -m asian_fee_audit.cli desk-status \
  --state-dir runs/answer/workpaper-close --view papers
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
command. See [`WORKPAPER_DESK.md`](WORKPAPER_DESK.md) for the settled one-shift
close policy (three tracks), the timing-rule fix, every workpaper's final
disposition and the full acceptance/verification commands.
