from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from .fees import process_fee_request
from .model import MarketEvent, Ticket, jsonable
from .store import JsonlStore
from .valuation import build_trace, snapshot_at, total_interaction


def load_spec(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _hedge_evidence(store: JsonlStore, ticket_id: str) -> list[dict[str, Any]]:
    orders = {o["order_id"]: o for o in store.all("orders") if o.get("ticket_id") == ticket_id}
    out: list[dict[str, Any]] = []
    for fill in store.all("fills"):
        order = orders.get(fill.get("order_id"))
        out.append(
            {
                "fill_id": fill.get("fill_id"),
                "broker": fill.get("broker"),
                "venue": fill.get("venue"),
                "external": fill.get("external", fill.get("venue") == "external"),
                "quantity": fill.get("quantity"),
                "fee_amount": fill.get("fee_amount"),
                "filled_at": fill.get("filled_at"),
                "annotated_authorization_order_id": fill.get("order_id"),
                "allocated_order_found": order is not None,
                "allocated_order_ticket_id": order.get("ticket_id") if order else None,
                "order_window_start": order.get("window_start") if order else None,
                "order_window_end": order.get("window_end") if order else None,
                "order_status": order.get("status") if order else None,
            }
        )
    return out


def _original_reference_prices(store: JsonlStore, ticket_id: str) -> list[dict[str, Any]]:
    return [
        {
            "event_id": e.get("event_id"),
            "segment_id": e.get("segment_id"),
            "source": e.get("source"),
            "event_type": e.get("event_type"),
            "value": e.get("value"),
            "source_time": e.get("source_time"),
            "received_at": e.get("received_at"),
            "provisional": e.get("provisional", False),
            "replaces_event_id": e.get("replaces_event_id"),
            "publisher": e.get("publisher"),
            "note": e.get("note"),
        }
        for e in store.all("events")
        if e.get("ticket_id") == ticket_id
    ]


def run_spec(spec: dict[str, Any] | str | Path, state_dir: str | Path, reset: bool = False) -> dict[str, Any]:
    if isinstance(spec, (str, Path)):
        spec = load_spec(spec)

    store = JsonlStore(state_dir, reset=reset)
    ticket_data = spec["ticket"]
    ticket_id = ticket_data["ticket_id"]

    store.write_json("ticket", ticket_data)
    if spec.get("quota"):
        store.write_json("quota", spec["quota"])

    for kind in ("events", "orders", "fills"):
        for record in spec.get(kind, []):
            store.append(kind, record)

    ticket = Ticket.from_dict(ticket_data)
    events = [MarketEvent.from_dict(e) for e in spec.get("events", [])]
    trace = build_trace(ticket, events)
    interaction = total_interaction(ticket, trace)

    point_in_time: list[dict[str, Any]] = []
    for query in spec.get("point_in_time_queries", []):
        view = snapshot_at(ticket, events, query["as_of"])
        point_in_time.append(
            {
                "name": query.get("name", query["as_of"]),
                "as_of": view["as_of"],
                "visible_event_ids": view["visible_event_ids"],
                "snapshot": view["snapshot"],
            }
        )

    quota = spec.get("quota", {})
    quota_limit = quota.get("limit", "0")
    quota_date = quota.get("date", spec.get("date", ""))

    fee_outcomes: list[dict[str, Any]] = []
    for request in spec.get("fee_requests", []):
        outcome = process_fee_request(
            store=store,
            ticket=ticket,
            events=events,
            request=request,
            quota_limit=quota_limit,
            quota_date=quota_date,
        )
        fee_outcomes.append(outcome)

    posted = [r for r in store.all("registrations") if r.get("status") == "posted"]
    pending = [r for r in store.all("registrations") if r.get("status") == "pending_review"]
    ledger = store.all("ledger")

    close_at = spec.get("close_at") or (
        spec.get("events", [{}])[-1].get("received_at") if spec.get("events") else None
    ) or f"{spec.get('date', '1970-01-01')}T15:30:00+08:00"
    close_view = snapshot_at(ticket, events, close_at)
    opening_view = point_in_time[0] if point_in_time else None

    trader_report = {
        "report_role": "trader",
        "ticket_id": ticket_id,
        "report_time": close_at,
        "opening_report": opening_view,
        "closing_report": {
            "as_of": close_view["as_of"],
            "visible_event_ids": close_view["visible_event_ids"],
            "snapshot": close_view["snapshot"],
        },
        "book_value_open": opening_view["snapshot"]["payoff"] if opening_view else None,
        "book_value_close": close_view["snapshot"]["payoff"],
        "event_chain": [
            {
                "seq": step["seq"],
                "event_id": step["event"]["event_id"],
                "source": step["event"]["source"],
                "event_type": step["event"]["event_type"],
                "source_time": step["event"]["source_time"],
                "received_at": step["event"]["received_at"],
                "old_prices": step["before"]["prices"],
                "new_prices": step["after"]["prices"],
                "payoff_before": step["before"]["payoff"],
                "payoff_after": step["after"]["payoff"],
                "delta_payoff": step["delta_payoff"],
                "attribution": step["attribution"],
            }
            for step in trace["steps"]
        ],
        "point_in_time_discipline": (
            "Morning and intraday views are reconstructed only from events received by "
            "the queried time; a later correction is retained as history but never "
            "overwrites the price the trader could have seen earlier."
        ),
    }

    fee_desk_report = {
        "report_role": "fee_desk",
        "ticket_id": ticket_id,
        "report_time": close_at,
        "quota": quota,
        "registrations": fee_outcomes,
        "accounting_ledger": ledger,
        "hedge_evidence": _hedge_evidence(store, ticket_id),
        "posted_total": sum((Decimal(r["fee_amount"]) for r in posted), Decimal("0")),
        "pending_ids": [r.get("registration_id") for r in pending],
        "decision_rule": (
            "Post only when the fill/order allocation, real quantity/fee, order window, "
            "timestamped positive revaluation match and intraday quota all pass; "
            "otherwise create pending_review without an accounting entry."
        ),
    }
    store.write_json("trader_report", jsonable(trader_report))
    store.write_json("fee_report", jsonable(fee_desk_report))

    result = {
        "spec_name": spec.get("name", "inline-spec"),
        "run_mode": spec.get("recognition_mode", "timestamped_event_chain"),
        "state_dir": str(store.dir),
        "ticket": ticket_data,
        "valuation_rule": {
            "average": "equal_weight_mean_of_active_fixings_and_published_forwards",
            "payoff": "max(average-strike, 0)",
            "discount": str(ticket.discount),
        },
        "trace": trace,
        "interaction_attribution": interaction,
        "point_in_time": point_in_time,
        "fee_outcomes": fee_outcomes,
        "fee_ledger": ledger,
        "trader_report": trader_report,
        "fee_desk_report": fee_desk_report,
        "original_reference_prices": _original_reference_prices(store, ticket_id),
        "actual_hedge_evidence": _hedge_evidence(store, ticket_id),
        "summary": {
            "final_payoff": trace["final"].get("payoff"),
            "posted_fee_count": len(posted),
            "posted_fee_amount": sum(
                (Decimal(r["fee_amount"]) for r in posted), Decimal("0")
            ),
            "pending_fee_count": len(pending),
            "pending_registration_ids": [r.get("registration_id") for r in pending],
            "accounting_entry_count": len(ledger),
        },
    }

    result_path = store.dir / "result.json"
    with result_path.open("w", encoding="utf-8") as fh:
        json.dump(jsonable(result), fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return result
