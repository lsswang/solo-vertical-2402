from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .model import MarketEvent, Ticket, jsonable
from .scenario import run_spec
from .store import JsonlStore
from .valuation import build_trace, snapshot_at


def print_json(payload: Any) -> None:
    json.dump(jsonable(payload), sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _load_state(state_dir: str) -> tuple[Ticket, list[MarketEvent], JsonlStore]:
    store = JsonlStore(state_dir)
    ticket_path = store.path("ticket")
    if not ticket_path.exists():
        raise SystemExit(f"ticket.json not found in {state_dir}; run run-spec first")
    ticket = Ticket.from_dict(json.loads(ticket_path.read_text(encoding="utf-8")))
    events = [MarketEvent.from_dict(e) for e in store.all("events")]
    return ticket, events, store


def cmd_run_spec(args: argparse.Namespace) -> int:
    result = run_spec(args.spec, args.state_dir, reset=args.reset)
    if args.full:
        print_json(result)
    else:
        compact = {
            "spec_name": result["spec_name"],
            "state_dir": result["state_dir"],
            "result_file": str(Path(result["state_dir"]) / "result.json"),
            "summary": result["summary"],
            "point_in_time": [
                {
                    "name": p["name"],
                    "as_of": p["as_of"],
                    "visible_event_ids": p["visible_event_ids"],
                    "prices": p["snapshot"]["prices"],
                    "average": p["snapshot"]["average"],
                    "payoff": p["snapshot"]["payoff"],
                    "provisional": p["snapshot"]["provisional"],
                }
                for p in result["point_in_time"]
            ],
            "fee_outcomes": [
                {
                    "registration_id": r.get("registration_id"),
                    "fill_id": r.get("fill_id"),
                    "annotated_order_id": r.get("annotated_order_id"),
                    "order_ticket_id": r.get("order_ticket_id"),
                    "fee_amount": r.get("fee_amount"),
                    "status": r.get("status"),
                    "reasons": r.get("reasons", []),
                    "matched_event_id": r.get("matched_event_id"),
                    "replayed": r.get("replayed", False),
                    "accounting_entry_id": r.get("accounting_entry_id"),
                }
                for r in result["fee_outcomes"]
            ],
        }
        print_json(compact)
    return 0


def cmd_trace(args: argparse.Namespace) -> int:
    ticket, events, _ = _load_state(args.state_dir)
    if args.as_of:
        print_json(snapshot_at(ticket, events, args.as_of))
    else:
        print_json(build_trace(ticket, events))
    return 0


def cmd_fees(args: argparse.Namespace) -> int:
    _, _, store = _load_state(args.state_dir)
    registrations = store.all("registrations")
    ledger = store.all("ledger")
    if args.ticket:
        registrations = [r for r in registrations if r.get("ticket_id") == args.ticket]
        ledger = [r for r in ledger if r.get("ticket_id") == args.ticket]
    print_json({"registrations": registrations, "accounting_ledger": ledger})
    return 0


def cmd_hedges(args: argparse.Namespace) -> int:
    _, _, store = _load_state(args.state_dir)
    orders = store.all("orders")
    fills = store.all("fills")
    print_json({"orders": orders, "broker_fills": fills})
    return 0


def cmd_show_result(args: argparse.Namespace) -> int:
    path = Path(args.state_dir) / "result.json"
    if not path.exists():
        raise SystemExit(f"result.json not found in {args.state_dir}")
    print_json(json.loads(path.read_text(encoding="utf-8")))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    state = Path(args.state_dir)
    payload: dict[str, Any] = {}
    roles = ["trader", "fee"] if args.role == "both" else [args.role]
    for role in roles:
        filename = "trader_report.json" if role == "trader" else "fee_report.json"
        path = state / filename
        if not path.exists():
            raise SystemExit(f"{filename} not found in {args.state_dir}")
        key = "trader_report" if role == "trader" else "fee_desk_report"
        payload[key] = json.loads(path.read_text(encoding="utf-8"))
    print_json(payload)
    return 0


def cmd_desk_run(args: argparse.Namespace) -> int:
    from .desk_scenario import run_desk_exercise

    result = run_desk_exercise(args.spec, args.state_dir, reset=args.reset)
    if args.full:
        print_json(result)
        return 0
    print_json(
        {
            "exercise": result["exercise"],
            "state_dir": str(Path(args.state_dir)),
            "publication_summary": result["publication_summary"],
            "counts": result["counts"],
            "paper_change_register": [
                {
                    "paper_id": p["paper_id"],
                    "period_id": p["period_id"],
                    "domain": p["domain"],
                    "changed": p["changed"],
                    "correction_count": p["correction_count"],
                    "slip_ids": p["slip_ids"],
                    "original_payoff": (p.get("original") or {}).get("payoff"),
                    "latest_payoff": (p.get("latest_view") or {}).get("payoff"),
                }
                for p in result["paper_change_register"]
            ],
            "inbox": [
                {
                    "inbox_id": i["inbox_id"],
                    "kind": i["kind"],
                    "paper_id": i.get("paper_id"),
                    "period_id": i.get("period_id"),
                    "chain_version_id": i.get("chain_version_id"),
                    "status": i["status"],
                    "disposition": i["disposition"],
                    "slip_id": i.get("slip_id"),
                    "entitlement_id": i.get("entitlement_id"),
                    "handover_id": i.get("handover_id"),
                    "reasons": i.get("reasons", []),
                }
                for i in result["inbox"]
            ],
            "answer": result["answer"],
        }
    )
    return 0


def cmd_desk_status(args: argparse.Namespace) -> int:
    path = Path(args.state_dir) / "wp_result.json"
    if not path.exists():
        raise SystemExit(f"wp_result.json not found in {args.state_dir}; run desk-run first")
    payload = json.loads(path.read_text(encoding="utf-8"))
    if args.view == "summary":
        print_json({"counts": payload["counts"], "paper_change_register": payload["paper_change_register"],
                    "answer": payload["answer"], "desk_policy": payload["desk_policy"]})
    elif args.view == "inbox":
        print_json(payload["inbox"])
    elif args.view == "papers":
        print_json(payload["paper_change_register"])
    elif args.view == "slips":
        print_json({"correction_slips": payload["correction_slips"],
                    "correction_ledger_entries": payload["correction_ledger_entries"]})
    elif args.view == "handovers":
        print_json({"handovers": payload["handovers"], "entitlements": payload["entitlements"],
                    "period_locks": payload["period_locks"]})
    else:
        print_json(payload)
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    root = Path(__file__).resolve().parent.parent
    scenario_dir = root / "scenarios"
    spec_paths = sorted(
        p for p in scenario_dir.glob("*.json")
        if json.loads(p.read_text(encoding="utf-8")).get("ticket") is not None
    )
    if not spec_paths:
        raise SystemExit(f"no valuation scenario specs found in {scenario_dir}")
    aggregate = []
    for spec_path in spec_paths:
        state_dir = Path(args.root) / spec_path.stem
        result = run_spec(spec_path, state_dir, reset=True)
        aggregate.append(
            {
                "spec": spec_path.name,
                "state_dir": str(state_dir),
                "summary": result["summary"],
                "fee_outcomes": [
                    {
                        "registration_id": r.get("registration_id"),
                        "status": r.get("status"),
                        "reasons": r.get("reasons", []),
                        "matched_event_id": r.get("matched_event_id"),
                    }
                    for r in result["fee_outcomes"]
                ],
            }
        )
    print_json({"demo_root": args.root, "runs": aggregate})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="asian_fee_audit",
        description="Timestamped Asian-option revaluation and hedge-fee write-off audit.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run-spec", help="Run a JSON scenario spec end to end")
    p_run.add_argument("--spec", required=True, help="Path to scenario JSON")
    p_run.add_argument("--state-dir", required=True, help="Append-only state directory")
    p_run.add_argument("--reset", action="store_true", help="Delete and recreate state dir")
    p_run.add_argument("--full", action="store_true", help="Print full result JSON")
    p_run.set_defaults(func=cmd_run_spec)

    p_trace = sub.add_parser("trace", help="Print before/after revaluation chain")
    p_trace.add_argument("--state-dir", required=True)
    p_trace.add_argument("--as-of", help="Optional ISO timestamp for point-in-time view")
    p_trace.set_defaults(func=cmd_trace)

    p_fees = sub.add_parser("fees", help="Print fee registrations and accounting entries")
    p_fees.add_argument("--state-dir", required=True)
    p_fees.add_argument("--ticket", help="Optional ticket filter")
    p_fees.set_defaults(func=cmd_fees)

    p_hedges = sub.add_parser("hedges", help="Print allocated orders and broker fills")
    p_hedges.add_argument("--state-dir", required=True)
    p_hedges.set_defaults(func=cmd_hedges)

    p_result = sub.add_parser("show-result", help="Print stored run result")
    p_result.add_argument("--state-dir", required=True)
    p_result.set_defaults(func=cmd_show_result)

    p_report = sub.add_parser("report", help="Print trader or fee-desk report")
    p_report.add_argument("--state-dir", required=True)
    p_report.add_argument("--role", choices=["trader", "fee", "both"], default="both")
    p_report.set_defaults(func=cmd_report)

    p_desk_run = sub.add_parser("desk-run", help="Run an external-workpaper desk exercise spec")
    p_desk_run.add_argument("--spec", required=True, help="Desk exercise JSON spec")
    p_desk_run.add_argument("--state-dir", required=True, help="Append-only desk state directory")
    p_desk_run.add_argument("--reset", action="store_true", help="Delete and recreate state dir")
    p_desk_run.add_argument("--full", action="store_true", help="Print full desk result JSON")
    p_desk_run.set_defaults(func=cmd_desk_run)

    p_desk_status = sub.add_parser("desk-status", help="Inspect a workpaper desk run")
    p_desk_status.add_argument("--state-dir", required=True)
    p_desk_status.add_argument(
        "--view", choices=["all", "summary", "inbox", "papers", "slips", "handovers"], default="all"
    )
    p_desk_status.set_defaults(func=cmd_desk_status)

    p_demo = sub.add_parser("demo", help="Run every scenario under scenarios/")
    p_demo.add_argument("--root", default="runs/demo", help="Output root")
    p_demo.set_defaults(func=cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
