"""估值发布台 — valuation publication desk.

The publishing desk turns raw market event streams into the **effective
old/new value chain** that the independent simulation workpaper receiving desk
may read. It enforces three business-timing distinctions:

1. A normal timely quote advances the adopted version chain (``ordinary_update``).
2. A late-arriving ordinary quote whose effective (``source_time``) time is
   older than the version already adopted for the segment is retained as
   upstream evidence but never creates a chain node and never regresses the
   same-version trajectory (``suppressed_late_ordinary_quote``).
3. A ``correct`` revision only becomes a new effective **correction version**
   once separate confirmation evidence (a correction confirmation record or
   confirmed fields on the event) exists. Confirmed corrections carry the
   confirmation linkage that the receiving desk needs to amend a paper;
   unconfirmed corrections are held as ``pending_corrections``.

Upstream evidence (raw events + confirmations) is written to its own append
log, separate from the derived effective chain and from any accounting-period
lock held by the receiving desk.
"""

from __future__ import annotations

from typing import Any, Optional

from .model import D, MarketEvent, Ticket, jsonable, parse_dt
from .store import JsonlStore
from .valuation import build_trace


def _money(value: Any) -> Optional[str]:
    return format(D(value), "f") if value is not None else None


def _confirmation_for(event: dict[str, Any], confirmations: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    for conf in confirmations:
        if conf.get("correction_event_id") == event.get("event_id") or conf.get("event_id") == event.get("event_id"):
            return conf
    status = event.get("confirmation_status", "none")
    if status and status != "none":
        return {
            "confirmation_id": event.get("confirmation_id"),
            "status": status,
            "confirmer": event.get("confirmer", ""),
            "confirmed_at": event.get("confirmed_at"),
            "source": "embedded_on_event",
        }
    return None


def build_feed_chain(feed: dict[str, Any]) -> dict[str, Any]:
    """Build the publication manifest for one ticket/valuation feed.

    Returns JSON-native-ish structures (Decimals/datetimes remain as produced
    by the engine); callers persist through :func:`model.jsonable`.
    """
    ticket_data = feed["ticket"]
    ticket = Ticket.from_dict(ticket_data)
    domain = ticket_data.get("domain", "asian_option_valuation")
    events = [MarketEvent.from_dict(e) for e in feed.get("events", [])]
    confirmations = feed.get("correction_confirmations", [])

    trace = build_trace(ticket, events)
    nodes: list[dict[str, Any]] = []
    late_arrivals: list[dict[str, Any]] = []
    pending_corrections: list[dict[str, Any]] = []
    evidence: list[dict[str, Any]] = []

    for raw in feed.get("events", []):
        evidence.append(
            {
                "evidence_id": f"EVID-EVENT-{raw['event_id']}",
                "kind": "market_event",
                "record": raw,
            }
        )
    for conf in confirmations:
        evidence.append(
            {
                "evidence_id": f"EVID-CONF-{conf.get('confirmation_id', conf.get('correction_event_id'))}",
                "kind": "correction_confirmation",
                "record": conf,
            }
        )

    prev_node: Optional[dict[str, Any]] = None
    node_no = 0
    for step in trace["steps"]:
        event = step["event"]
        application = step["application"]
        after = step["after"]

        if not application["applied"]:
            late_arrivals.append(
                {
                    "late_id": f"LATE-{event['event_id']}",
                    "event_id": event["event_id"],
                    "ticket_id": ticket.ticket_id,
                    "domain": domain,
                    "segment_id": event["segment_id"],
                    "source": event["source"],
                    "value": event["value"],
                    "source_time": event["source_time"],
                    "received_at": event["received_at"],
                    "provisional": event.get("provisional", False),
                    "classification": application["outcome"],
                    "reason": application["reason"],
                    "rule": application["rule"],
                    "adopted_event_id": application.get("adopted_event_id"),
                    "adopted_source_time": application.get("adopted_source_time"),
                    "naive_counterfactual": application.get("naive_counterfactual"),
                    "regression_prevented": application.get("regression_prevented", False),
                    "adopted_prices": dict(after["prices"]),
                    "adopted_average": after.get("average"),
                    "adopted_payoff": after.get("payoff"),
                    "chain_version_id": None,
                    "paper_effect": "none",
                    "note": (
                        "晚收普通价仅作上游证据留存；生效链停在已采用版本，"
                        "同版本轨迹不回退。"
                    ),
                }
            )
            continue

        if event["event_type"] == "correct":
            conf = _confirmation_for(event, confirmations)
            status = (conf or {}).get("status", "none")
            if status != "confirmed":
                pending_corrections.append(
                    {
                        "event_id": event["event_id"],
                        "ticket_id": ticket.ticket_id,
                        "segment_id": event["segment_id"],
                        "value": event["value"],
                        "source_time": event["source_time"],
                        "received_at": event["received_at"],
                        "replaces_event_id": event.get("replaces_event_id"),
                        "confirmation_status": status,
                        "confirmation": conf,
                        "reason": "correction_not_confirmed_yet",
                        "note": "更正指令已到但独立确认未完成，不生成生效更正版本，不得送底稿订正。",
                    }
                )
                continue
            confirmed_at = parse_dt(conf.get("confirmed_at") or event.get("confirmed_at"))
            published_at = confirmed_at or parse_dt(event["received_at"])
            correction = {
                "replaces_event_id": event.get("replaces_event_id"),
                "confirmation_id": conf.get("confirmation_id"),
                "confirmer": conf.get("confirmer", ""),
                "confirmed_at": confirmed_at.isoformat() if confirmed_at else None,
                "confirmation_evidence_id": (
                    f"EVID-CONF-{conf.get('confirmation_id')}" if conf.get("confirmation_id") else None
                ),
                "confirmation_note": conf.get("note", ""),
            }
            revision_class = "confirmed_correction"
        elif event["event_type"] == "withdraw":
            published_at = parse_dt(event["received_at"])
            correction = None
            revision_class = "withdrawal"
        else:
            published_at = parse_dt(event["received_at"])
            correction = None
            revision_class = "initial" if not nodes else "ordinary_update"

        node_no += 1
        change = None
        if prev_node is not None and after.get("payoff") is not None and prev_node.get("payoff") is not None:
            change = {
                "prev_version_id": prev_node["version_id"],
                "old_prices": prev_node["prices"],
                "new_prices": after["prices"],
                "old_average": prev_node.get("average"),
                "new_average": after.get("average"),
                "old_payoff": prev_node["payoff"],
                "new_payoff": after["payoff"],
                "delta_average": (
                    D(after["average"]) - D(prev_node["average"])
                    if after.get("average") is not None and prev_node.get("average") is not None
                    else None
                ),
                "delta_payoff": D(after["payoff"]) - D(prev_node["payoff"]),
            }

        node = {
            "version_id": f"VALV-{ticket.ticket_id}-S{step['seq']:02d}",
            "node_no": node_no,
            "seq": step["seq"],
            "chain_id": f"CHAIN-{ticket.ticket_id}-V{node_no:02d}",
            "ticket_id": ticket.ticket_id,
            "domain": domain,
            "trigger_event_id": event["event_id"],
            "correction_event_id": event["event_id"] if event["event_type"] == "correct" else None,
            "trigger_event_type": event["event_type"],
            "source": event["source"],
            "segment_id": event["segment_id"],
            "revision_class": revision_class,
            "effective_source_time": event["source_time"].isoformat() if hasattr(event["source_time"], "isoformat") else event["source_time"],
            "published_at": published_at.isoformat() if published_at else None,
            "received_at": event["received_at"].isoformat() if hasattr(event["received_at"], "isoformat") else event["received_at"],
            "prices": dict(after["prices"]),
            "average": after.get("average"),
            "payoff": after.get("payoff"),
            "moneyness": after.get("moneyness"),
            "complete": after.get("complete"),
            "provisional": after.get("provisional"),
            "segment_status": after.get("segment_status"),
            "current_event_ids": after.get("current_event_ids"),
            "adoption_outcome": application["outcome"],
            "change": change,
            "correction": correction,
            "attribution": step.get("attribution"),
            "publication_rule": (
                "confirmed correction opens a new append-only effective version; "
                "the replaced version and original reference stay available"
                if revision_class == "confirmed_correction"
                else application["rule"]
            ),
        }
        nodes.append(node)
        prev_node = node

    return {
        "feed_id": feed.get("feed_id", f"FEED-{ticket.ticket_id}"),
        "ticket_id": ticket.ticket_id,
        "domain": domain,
        "ticket": ticket_data,
        "chain_nodes": nodes,
        "late_arrivals": late_arrivals,
        "pending_corrections": pending_corrections,
        "upstream_evidence": evidence,
        "trace_adopted_event_ids": trace["adopted_event_ids"],
        "trace_late_suppressed_event_ids": trace["late_suppressed_event_ids"],
    }


def visible_manifest(manifest: dict[str, Any], as_of: Any) -> dict[str, Any]:
    """Clock-filter a manifest for a single intake presentation.

    Chain correction versions become visible at their publication/confirmation
    time; late quotes become visible at receipt time. The full manifest remains
    the published record; this view only drives scripted intake timing.
    """
    when = parse_dt(as_of)
    nodes = []
    for node in manifest.get("chain_nodes", []):
        published = parse_dt(node.get("published_at"))
        if when is None or published is None or published <= when:
            nodes.append(node)
    late = []
    for item in manifest.get("late_arrivals", []):
        received = parse_dt(item.get("received_at"))
        if when is None or received is None or received <= when:
            late.append(item)
    return {**manifest, "chain_nodes": nodes, "late_arrivals": late, "visible_as_of": when.isoformat() if when else str(as_of)}


def publish_spec(spec: dict[str, Any], store: JsonlStore) -> dict[str, Any]:
    """Publish every valuation feed in a desk exercise spec into the store."""
    manifests: list[dict[str, Any]] = []
    for feed in spec.get("valuations", []):
        manifest = build_feed_chain(feed)
        for evidence in manifest["upstream_evidence"]:
            store.append("pub_evidence", jsonable(evidence))
        for node in manifest["chain_nodes"]:
            store.append("pub_chain", jsonable(node))
        for late in manifest["late_arrivals"]:
            store.append("pub_late", jsonable(late))
        manifests.append(jsonable(manifest))

    summary = {
        "feed_count": len(manifests),
        "chain_node_count": sum(len(m["chain_nodes"]) for m in manifests),
        "confirmed_correction_count": sum(
            sum(1 for n in m["chain_nodes"] if n["revision_class"] == "confirmed_correction")
            for m in manifests
        ),
        "late_ordinary_suppressed_count": sum(len(m["late_arrivals"]) for m in manifests),
        "pending_correction_count": sum(len(m["pending_corrections"]) for m in manifests),
        "evidence_record_count": sum(len(m["upstream_evidence"]) for m in manifests),
    }
    report = {
        "desk": "valuation_publication_desk",
        "spec_name": spec.get("name"),
        "agreement": spec.get("desk", {}).get("agreement"),
        "summary": summary,
        "manifests": manifests,
        "chain_reading_rule": (
            "接收台只读生效链节点；晚收普通价在 late_arrivals 中留证但无 chain_version_id；"
            "未确认更正留在 pending_corrections；上游证据与生效链分日志存放。"
        ),
    }
    store.write_json("pub_report", report)
    return report
