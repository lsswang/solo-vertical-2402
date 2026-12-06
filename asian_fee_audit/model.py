from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Optional


def D(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def parse_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def jsonable(value: Any) -> Any:
    """Convert domain values to JSON-ready Python values."""
    if isinstance(value, Decimal):
        # Keep audit arithmetic exact in the report as strings; numeric consumers
        # can parse them, while jq and JSON readers still see readable values.
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "__dataclass_fields__"):
        return {k: jsonable(getattr(value, k)) for k in value.__dataclass_fields__}
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    return value


@dataclass(frozen=True)
class Segment:
    segment_id: str
    label: str = ""


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    strike: Decimal
    segments: list[Segment]
    discount: Decimal = Decimal("1")
    name: str = ""
    currency: str = "CNY"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Ticket":
        return cls(
            ticket_id=str(data["ticket_id"]),
            strike=D(data["strike"]),
            segments=[
                Segment(segment_id=s["segment_id"], label=s.get("label", ""))
                for s in data.get("segments", [])
            ],
            discount=D(data.get("discount", "1")),
            name=data.get("name", ""),
            currency=data.get("currency", "CNY"),
        )


@dataclass
class MarketEvent:
    event_id: str
    ticket_id: str
    segment_id: str
    source: str  # fixing | forward
    event_type: str  # publish | withdraw | correct
    value: Optional[Decimal]
    source_time: datetime
    received_at: datetime
    sequence: Optional[int] = None
    provisional: bool = False
    replaces_event_id: Optional[str] = None
    publisher: str = ""
    note: str = ""
    # Separate revision/confirmation evidence. A ``correct`` quote is only a
    # confirmed correction once an independent confirmation record exists;
    # the market event itself is never rewritten by that evidence.
    confirmation_status: str = "none"  # none | pending | confirmed | rejected
    confirmation_id: Optional[str] = None
    confirmed_at: Optional[datetime] = None
    confirmer: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MarketEvent":
        source_time = parse_dt(data["source_time"])
        received_at = parse_dt(data.get("received_at")) or source_time
        value = None if data.get("value") is None else D(data["value"])
        return cls(
            event_id=str(data["event_id"]),
            ticket_id=str(data["ticket_id"]),
            segment_id=str(data["segment_id"]),
            source=str(data["source"]),
            event_type=str(data["event_type"]),
            value=value,
            source_time=source_time,  # type: ignore[arg-type]
            received_at=received_at,  # type: ignore[arg-type]
            sequence=data.get("sequence"),
            provisional=bool(data.get("provisional", False)),
            replaces_event_id=data.get("replaces_event_id"),
            publisher=data.get("publisher", ""),
            note=data.get("note", ""),
            confirmation_status=str(data.get("confirmation_status", "none") or "none"),
            confirmation_id=data.get("confirmation_id"),
            confirmed_at=parse_dt(data.get("confirmed_at")),
            confirmer=data.get("confirmer", ""),
        )


@dataclass
class Order:
    order_id: str
    ticket_id: str
    authorized_quantity: Decimal
    window_start: datetime
    window_end: datetime
    status: str = "accepted"
    created_at: Optional[datetime] = None
    authorization_type: str = "ticket_hedge"
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Order":
        return cls(
            order_id=str(data["order_id"]),
            ticket_id=str(data["ticket_id"]),
            authorized_quantity=D(data["authorized_quantity"]),
            window_start=parse_dt(data["window_start"]),  # type: ignore[arg-type]
            window_end=parse_dt(data["window_end"]),  # type: ignore[arg-type]
            status=data.get("status", "accepted"),
            created_at=parse_dt(data.get("created_at")),
            authorization_type=data.get("authorization_type", "ticket_hedge"),
            note=data.get("note", ""),
        )


@dataclass
class Fill:
    fill_id: str
    order_id: str
    quantity: Decimal
    fee_amount: Decimal
    filled_at: datetime
    broker: str = ""
    venue: str = "broker"
    external: bool = False
    external_trade_id: Optional[str] = None
    note: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Fill":
        return cls(
            fill_id=str(data["fill_id"]),
            order_id=str(data["order_id"]),
            quantity=D(data["quantity"]),
            fee_amount=D(data["fee_amount"]),
            filled_at=parse_dt(data["filled_at"]),  # type: ignore[arg-type]
            broker=data.get("broker", ""),
            venue=data.get("venue", "broker"),
            external=bool(data.get("external", data.get("venue") == "external")),
            external_trade_id=data.get("external_trade_id"),
            note=data.get("note", ""),
        )
