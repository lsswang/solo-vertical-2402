from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from itertools import permutations
from typing import Any, Optional

from .model import D, MarketEvent, Ticket


ZERO = Decimal("0")

# Adoption outcomes for the governed version trajectory.
OUTCOME_ADOPTED = "adopted"
OUTCOME_CORRECTION = "correction_adopted"
OUTCOME_WITHDRAWN = "withdrawn"
OUTCOME_LATE_ORDINARY_SUPPRESSED = "suppressed_late_ordinary_quote"


@dataclass
class SegmentState:
    value: Optional[Decimal] = None
    status: str = "missing"  # missing | active | corrected | withdrawn
    provisional: bool = False
    current_event_id: Optional[str] = None
    source_time: Optional[datetime] = None
    last_value: Optional[Decimal] = None
    history: list[str] = field(default_factory=list)


@dataclass
class Valuation:
    average: Decimal
    payoff: Decimal
    moneyness: str


def price_payoff(ticket: Ticket, prices: dict[str, Optional[Decimal]]) -> Optional[Valuation]:
    """Equal-weight Asian payoff: max(mean(segment prices)-strike, 0), discount=1."""
    expected = {s.segment_id for s in ticket.segments}
    if set(prices) != expected or any(prices.get(sid) is None for sid in expected):
        return None
    values = [D(prices[sid]) for sid in expected]  # type: ignore[arg-type]
    average = sum(values, ZERO) / Decimal(len(values))
    intrinsic = max(average - ticket.strike, ZERO)
    payoff = intrinsic * ticket.discount
    if payoff <= ZERO:
        moneyness = "ATM_OR_OTM" if average <= ticket.strike else "ITM"
    else:
        moneyness = "ITM"
    return Valuation(average=average, payoff=payoff, moneyness=moneyness)


def apply_event(current: dict[str, SegmentState], event: MarketEvent) -> None:
    state = current.setdefault(event.segment_id, SegmentState())
    state.history.append(event.event_id)
    if event.event_type == "withdraw":
        state.last_value = state.value
        state.value = None
        state.status = "withdrawn"
        state.provisional = False
        state.current_event_id = event.event_id
        state.source_time = event.source_time
        return

    state.last_value = event.value
    state.value = event.value
    state.status = "corrected" if event.event_type == "correct" else "active"
    state.provisional = bool(event.provisional)
    state.current_event_id = event.event_id
    state.source_time = event.source_time


def adoption_decision(
    current: dict[str, SegmentState], event: MarketEvent
) -> dict[str, Any]:
    """Decide whether an incoming event may advance the adopted version chain.

    The published trajectory is the chain of valuations the desk actually
    adopted in arrival order. An *ordinary* quote that took effect earlier
    (older ``source_time``) but arrives after a newer-source version has already
    been adopted is a late-arriving early-effective quote: it stays as upstream
    evidence but must not roll the same-version trajectory backwards. Explicit
    withdrawals and ``correct`` revision events are revision instruments and
    always open a new version; whether a correction is confirmed well enough to
    amend an external paper is enforced by the publication/receiving desks.
    """
    state = current.get(event.segment_id)
    if (
        event.event_type == "publish"
        and state is not None
        and state.value is not None
        and state.source_time is not None
        and event.source_time is not None
        and event.source_time < state.source_time
    ):
        return {
            "applied": False,
            "outcome": OUTCOME_LATE_ORDINARY_SUPPRESSED,
            "reason": "late_arriving_ordinary_quote_source_time_older_than_adopted_version",
            "rule": (
                "ordinary quotes are adopted in source-time monotonic order; "
                "a late quote with an older effective time is retained as "
                "evidence but never overwrites the adopted version"
            ),
            "adopted_event_id": state.current_event_id,
            "adopted_source_time": state.source_time.isoformat(),
            "incoming_source_time": event.source_time.isoformat(),
            "incoming_received_at": event.received_at.isoformat()
            if event.received_at
            else None,
        }

    outcome = {
        "publish": OUTCOME_ADOPTED,
        "correct": OUTCOME_CORRECTION,
        "withdraw": OUTCOME_WITHDRAWN,
    }.get(event.event_type, OUTCOME_ADOPTED)
    return {
        "applied": True,
        "outcome": outcome,
        "reason": None,
        "rule": "revision/withdrawal opens a new adopted version"
        if event.event_type != "publish"
        else "ordinary quote advances the adopted version chain",
        "adopted_event_id": state.current_event_id if state else None,
        "adopted_source_time": state.source_time.isoformat()
        if state and state.source_time
        else None,
        "incoming_source_time": event.source_time.isoformat()
        if event.source_time
        else None,
        "incoming_received_at": event.received_at.isoformat()
        if event.received_at
        else None,
    }


def _naive_hypothetical(ticket: Ticket, after_prices: dict[str, Any], event: MarketEvent) -> dict[str, Any]:
    """What a naive last-write-wins engine would have computed for an event."""
    prices = dict(after_prices)
    prices[event.segment_id] = event.value
    valuation = price_payoff(ticket, prices)
    return {
        "prices": prices,
        "average": valuation.average if valuation else None,
        "payoff": valuation.payoff if valuation else None,
        "complete": valuation is not None,
    }


def _snapshot(
    ticket: Ticket,
    seq: int,
    phase: str,
    current: dict[str, SegmentState],
    trigger: Optional[MarketEvent] = None,
) -> dict[str, Any]:
    prices: dict[str, Optional[Decimal]] = {
        seg.segment_id: current.get(seg.segment_id, SegmentState()).value
        for seg in ticket.segments
    }
    provisional = {
        seg.segment_id: current.get(seg.segment_id, SegmentState()).provisional
        for seg in ticket.segments
    }
    statuses = {
        seg.segment_id: current.get(seg.segment_id, SegmentState()).status
        for seg in ticket.segments
    }
    current_events = {
        seg.segment_id: current.get(seg.segment_id, SegmentState()).current_event_id
        for seg in ticket.segments
    }
    valuation = price_payoff(ticket, prices)
    return {
        "seq": seq,
        "phase": phase,
        "trigger_event_id": trigger.event_id if trigger else None,
        "trigger_source_time": trigger.source_time if trigger else None,
        "trigger_received_at": trigger.received_at if trigger else None,
        "prices": prices,
        "provisional": provisional,
        "segment_status": statuses,
        "current_event_ids": current_events,
        "complete": valuation is not None,
        "average": valuation.average if valuation else None,
        "payoff": valuation.payoff if valuation else None,
        "moneyness": valuation.moneyness if valuation else "INCOMPLETE",
    }


def _step_attribution(ticket: Ticket, step: dict[str, Any]) -> Optional[dict[str, Any]]:
    event = step["event"]
    before = step["before"]
    after = step["after"]
    old_payoff = before.get("payoff")
    new_payoff = after.get("payoff")
    if old_payoff is None or new_payoff is None or event.get("segment_id") is None:
        return None

    segment_id = event["segment_id"]
    old_price = D(before["prices"][segment_id])
    new_price = D(after["prices"][segment_id])
    other_sum = sum(
        (D(before["prices"][sid]) for sid in before["prices"] if sid != segment_id),
        ZERO,
    )
    segment_count = Decimal(len(ticket.segments))
    # Segment price at which the equal-weight average exactly equals the strike.
    strike_threshold = segment_count * ticket.strike - other_sum
    average_move = (new_price - old_price) / segment_count * ticket.discount
    exact_delta = D(new_payoff) - D(old_payoff)
    floor_interaction = exact_delta - average_move
    boundary_crossed = (
        (old_price - strike_threshold) * (new_price - strike_threshold) < 0
        or old_price == strike_threshold
        or new_price == strike_threshold
    )
    return {
        "segment_id": segment_id,
        "source": event.get("source"),
        "old_price": old_price,
        "new_price": new_price,
        "strike_threshold_price": strike_threshold,
        "average_move": average_move,
        "exact_payoff_delta": exact_delta,
        "direct_input_effect": average_move,
        "payoff_floor_interaction": floor_interaction,
        "crosses_strike_boundary": bool(boundary_crossed),
    }


def build_trace(ticket: Ticket, events: list[MarketEvent]) -> dict[str, Any]:
    """Build before/after snapshots in arrival/log order.

    The trace is the governed adopted chain: late ordinary quotes that would
    roll an already-adopted newer version backwards are recorded as
    ``application.outcome == suppressed_late_ordinary_quote`` steps but do not
    mutate the adopted state. Every raw event still appears as its own step and
    remains in the upstream reference evidence.
    """
    current: dict[str, SegmentState] = {}
    initial = _snapshot(ticket, 0, "initial", current)
    steps: list[dict[str, Any]] = []
    suppressed_ids: list[str] = []

    for seq, event in enumerate(events, start=1):
        before = _snapshot(ticket, seq - 1, "before", current, trigger=event)
        application = adoption_decision(current, event)
        if application["applied"]:
            apply_event(current, event)
        else:
            suppressed_ids.append(event.event_id)
        after = _snapshot(ticket, seq, "after", current, trigger=event)
        delta_payoff = None
        delta_average = None
        if before["payoff"] is not None and after["payoff"] is not None:
            delta_payoff = D(after["payoff"]) - D(before["payoff"])
        if before["average"] is not None and after["average"] is not None:
            delta_average = D(after["average"]) - D(before["average"])

        if not application["applied"]:
            application["naive_counterfactual"] = _naive_hypothetical(
                ticket, after["prices"], event
            )
            application["regression_prevented"] = bool(
                after["payoff"] is not None
                and application["naive_counterfactual"]["payoff"] is not None
                and D(application["naive_counterfactual"]["payoff"]) != D(after["payoff"])
            )

        step = {
            "seq": seq,
            "event": event.__dict__.copy(),
            "application": application,
            "before": before,
            "after": after,
            "delta_average": delta_average,
            "delta_payoff": delta_payoff,
        }
        step["attribution"] = _step_attribution(ticket, step)
        steps.append(step)

    final = steps[-1]["after"] if steps else initial
    return {
        "ticket_id": ticket.ticket_id,
        "initial": initial,
        "steps": steps,
        "final": final,
        "adopted_event_ids": [
            step["event"]["event_id"]
            for step in steps
            if step["application"]["applied"]
        ],
        "late_suppressed_event_ids": suppressed_ids,
    }


def snapshot_at(ticket: Ticket, events: list[MarketEvent], as_of: Any) -> dict[str, Any]:
    """Point-in-time view using events already received by ``as_of``."""
    from .model import parse_dt

    when = parse_dt(as_of)
    visible = [e for e in events if (e.received_at or e.source_time) <= when]  # type: ignore[operator]
    trace = build_trace(ticket, visible)
    return {
        "as_of": when.isoformat() if when else str(as_of),
        "visible_event_ids": [e.event_id for e in visible],
        "snapshot": trace["final"],
        "trace": trace,
    }


def _value_for_prices(ticket: Ticket, prices: dict[str, Decimal]) -> Decimal:
    valuation = price_payoff(ticket, prices)
    if valuation is None:
        raise ValueError("complete prices required for attribution")
    return valuation.payoff


def segment_shapley(
    ticket: Ticket,
    initial_prices: dict[str, Decimal],
    final_prices: dict[str, Decimal],
) -> dict[str, Decimal]:
    """Average marginal contribution of each segment's initial->final move."""
    segment_ids = [s.segment_id for s in ticket.segments]
    totals = {sid: ZERO for sid in segment_ids}
    count = 0
    for perm in permutations(segment_ids):
        moved: set[str] = set()
        for sid in perm:
            before_prices = {
                k: (final_prices[k] if k in moved else initial_prices[k])
                for k in segment_ids
            }
            moved.add(sid)
            after_prices = {
                k: (final_prices[k] if k in moved else initial_prices[k])
                for k in segment_ids
            }
            totals[sid] += _value_for_prices(ticket, after_prices) - _value_for_prices(
                ticket, before_prices
            )
        count += 1
    return {sid: totals[sid] / Decimal(count) for sid in segment_ids}


def total_interaction(ticket: Ticket, trace: dict[str, Any]) -> dict[str, Any]:
    first_complete = None
    if trace["initial"]["complete"]:
        first_complete = trace["initial"]
    else:
        for step in trace["steps"]:
            if step["after"]["complete"]:
                first_complete = step["after"]
                break
    final = trace["final"]
    if first_complete is None or not final["complete"]:
        return {"available": False, "reason": "incomplete_price_state"}

    initial_prices = {k: D(v) for k, v in first_complete["prices"].items()}
    final_prices = {k: D(v) for k, v in final["prices"].items()}
    total_delta = _value_for_prices(ticket, final_prices) - _value_for_prices(
        ticket, initial_prices
    )

    standalone: dict[str, Decimal] = {}
    for sid in initial_prices:
        counterfactual = dict(initial_prices)
        counterfactual[sid] = final_prices[sid]
        standalone[sid] = _value_for_prices(ticket, counterfactual) - _value_for_prices(
            ticket, initial_prices
        )
    standalone_sum = sum(standalone.values(), ZERO)
    shapley = segment_shapley(ticket, initial_prices, final_prices)
    return {
        "available": True,
        "baseline_snapshot_seq": first_complete["seq"],
        "baseline_prices": initial_prices,
        "final_prices": final_prices,
        "total_payoff_delta": total_delta,
        "one_at_a_time_effects": standalone,
        "one_at_a_time_sum": standalone_sum,
        "cross_segment_interaction_residual": total_delta - standalone_sum,
        "shapley_attribution": shapley,
    }
