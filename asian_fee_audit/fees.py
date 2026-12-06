from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Optional

from .model import D, Fill, Order, jsonable, parse_dt
from .store import JsonlStore
from .valuation import build_trace


def _money(value: Any) -> str:
    return format(D(value), "f")


def _visible_steps(trace: dict[str, Any], as_of: datetime) -> list[dict[str, Any]]:
    return [
        step
        for step in trace["steps"]
        if parse_dt(step["event"]["received_at"]) <= as_of
    ]


def _find_timing_match(
    steps: list[dict[str, Any]], order: Optional[Order], fill: Fill
) -> tuple[Optional[dict[str, Any]], list[str]]:
    """Match a positive forward revaluation inside the actual order window."""
    if order is None:
        return None, ["annotated_authorization_order_not_found"]

    timing_reasons: list[str] = []
    if not (order.window_start <= fill.filled_at <= order.window_end):
        timing_reasons.append("broker_fill_outside_order_window")

    candidates: list[tuple[float, dict[str, Any]]] = []
    for step in steps:
        event = step["event"]
        attribution = step.get("attribution") or {}
        if event.get("source") != "forward":
            continue
        if step.get("delta_payoff") is None or D(step["delta_payoff"]) <= 0:
            continue
        event_time = parse_dt(event["source_time"])
        if not (order.window_start <= event_time <= order.window_end):
            continue
        distance = abs((event_time - fill.filled_at).total_seconds())
        candidates.append((distance, step))

    if not candidates:
        timing_reasons.append(
            "no_positive_forward_revaluation_inside_actual_order_window"
        )
        return None, timing_reasons

    candidates.sort(key=lambda item: item[0])
    return candidates[0][1], timing_reasons


def process_fee_request(
    *,
    store: JsonlStore,
    ticket: Any,
    events: list[Any],
    request: dict[str, Any],
    quota_limit: Any,
    quota_date: str,
) -> dict[str, Any]:
    """Validate one broker fee against order allocation, timing and quota.

    A valid request is posted as a real expense. Every failed control becomes a
    pending-review record and never creates an accounting entry.
    """
    key = str(request.get("key") or f"fill:{request['fill_id']}")
    requested_at = parse_dt(request.get("requested_at")) or datetime.now()
    ticket_id = str(request["ticket_id"])
    fill_id = str(request["fill_id"])

    existing = store.registration_by_key(key) or store.registration_by_fill(fill_id)
    if existing is not None:
        replay = dict(existing)
        replay["replayed"] = True
        replay["decision"] = "idempotent_replay"
        return replay

    fill_raw = store.find("fills", fill_id=fill_id)
    if fill_raw is None:
        record = {
            "registration_id": key,
            "idempotency_key": key,
            "fill_id": fill_id,
            "ticket_id": ticket_id,
            "status": "pending_review",
            "replayed": False,
            "reasons": ["broker_fill_not_found"],
            "processed_at": requested_at.isoformat(),
            "quota_date": quota_date,
        }
        store.append("registrations", record)
        return record

    fill = Fill.from_dict(fill_raw)
    order_raw = store.find("orders", order_id=fill.order_id)
    order = Order.from_dict(order_raw) if order_raw else None

    trace = build_trace(ticket, events)
    visible_steps = _visible_steps(trace, requested_at)
    matched_step, timing_reasons = _find_timing_match(visible_steps, order, fill)

    reasons: list[str] = []
    if fill.quantity <= 0:
        reasons.append("broker_fill_quantity_invalid")
    if fill.fee_amount <= 0:
        reasons.append("broker_fee_amount_invalid")
    if order is None:
        reasons.extend(timing_reasons)
    else:
        if order.ticket_id != ticket_id:
            reasons.append(
                f"authorization_order_{order.order_id}_not_allocated_to_ticket_{ticket_id}"
            )
        if order.status in {"cancelled", "recalled", "expired"}:
            reasons.append(f"authorization_order_status_{order.status}")
        if fill.quantity > order.authorized_quantity:
            reasons.append("filled_quantity_exceeds_authorized_quantity")
        reasons.extend(timing_reasons)

    limit = D(quota_limit)
    consumed_before = sum(
        (
            D(r.get("fee_amount", "0"))
            for r in store.all("registrations")
            if r.get("status") == "posted"
            and r.get("ticket_id") == ticket_id
            and r.get("quota_date") == quota_date
        ),
        Decimal("0"),
    )
    remaining_before = limit - consumed_before
    if fill.fee_amount > remaining_before:
        reasons.append(
            f"intraday_quota_exceeded: fee={_money(fill.fee_amount)} "
            f"remaining={_money(remaining_before)}"
        )

    posted = not reasons
    registration_id = f"FEE-REG-{key}"
    matched_event_id = None
    matched_compact = None
    if matched_step is not None:
        matched_event_id = matched_step["event"]["event_id"]
        matched_compact = jsonable(
            {
                "seq": matched_step["seq"],
                "event_id": matched_step["event"]["event_id"],
                "source": matched_step["event"]["source"],
                "segment_id": matched_step["event"]["segment_id"],
                "event_time": matched_step["event"]["source_time"],
                "old_prices": matched_step["before"]["prices"],
                "new_prices": matched_step["after"]["prices"],
                "before_payoff": matched_step["before"]["payoff"],
                "after_payoff": matched_step["after"]["payoff"],
                "delta_payoff": matched_step["delta_payoff"],
                "attribution": matched_step["attribution"],
            }
        )

    record: dict[str, Any] = {
        "registration_id": registration_id,
        "idempotency_key": key,
        "fill_id": fill.fill_id,
        "annotated_order_id": fill.order_id,
        "ticket_id": ticket_id,
        "broker": fill.broker,
        "venue": fill.venue,
        "external": fill.external,
        "quantity": _money(fill.quantity),
        "fee_amount": _money(fill.fee_amount),
        "filled_at": fill.filled_at.isoformat(),
        "order_ticket_id": order.ticket_id if order else None,
        "order_status": order.status if order else None,
        "status": "posted" if posted else "pending_review",
        "replayed": False,
        "reasons": reasons,
        "matched_event_id": matched_event_id,
        "matched_revaluation": matched_compact,
        "quota_date": quota_date,
        "quota_limit": _money(limit),
        "quota_consumed_before": _money(consumed_before),
        "quota_remaining_after": _money(
            remaining_before - fill.fee_amount if posted else remaining_before
        ),
        "processed_at": requested_at.isoformat(),
    }

    store.append("registrations", record)

    if posted:
        entry_id = f"JE-{registration_id}"
        entry = {
            "entry_id": entry_id,
            "registration_id": registration_id,
            "ticket_id": ticket_id,
            "fill_id": fill.fill_id,
            "order_id": fill.order_id,
            "occurred_at": fill.filled_at.isoformat(),
            "posted_at": requested_at.isoformat(),
            "debit_account": "6401.HEDGE_FEE_EXPENSE",
            "credit_account": "2202.BROKER_PAYABLE",
            "amount": _money(fill.fee_amount),
            "currency": ticket.currency,
            "source": "broker_fill_with_timestamped_revaluation_match",
        }
        store.append("ledger", entry)
        record["accounting_entry_id"] = entry_id
        # Persist the final linkage on the registration line as well.
        # JSONL is append-only; the result returned to the caller carries it.
        record["accounting_entry"] = entry

    return record
