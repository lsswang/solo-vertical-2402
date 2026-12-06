"""底稿接收台 — independent simulation workpaper receiving desk.

The receiving desk independently owns the semester accounting periods, the
domains it is allowed to receive and the permissions attached to each closed /
submitted workpaper. It reads the publication desk's effective chain through
**one intake entry** and then, per item, either:

* creates a 更正联 (correction slip) and posts an append-only correction entry
  in the simulation ledger after an authorized on-duty re-verification
  (``correction_posted``) — the original paper and original entries are never
  mutated and remain as the comparison account;
* reserves a ``pending_verification`` receiving entitlement against a signed
  rights voucher (权利凭条) (``reserved_pending_verification``); the voucher
  reserves the right but never approves the correction — approval still needs
  the completed on-duty re-verification before the period lock;
* rejects items outside the admitted domain / actor permission / locked period;
* or hands un-correctable matters to the next period's controller as a
  ``handover`` (移交), where a carry-forward correction slip can be raised in
  the new period.

Period locking is a separate append-only action: it never rewrites upstream
evidence or the publication chain.
"""

from __future__ import annotations

from typing import Any, Optional

from .model import D, jsonable, parse_dt
from .store import JsonlStore


SETTLED_CLOSE_POLICY = {
    "policy_id": "CLOSE-SHIFT-THREE-TRACK-20261206",
    "title": "闭账前最后一班：本期可承诺办理方式（三轨）",
    "tracks": [
        {
            "track": "A_on_duty_reverified_new_slip",
            "rule": "已确认更正 + 当班有权重核人在班截止前完成重核 → 收件入口建更正联，"
            "控制人批准只追加订正，写入模拟账册；原底稿与原账保留对照。",
            "committable_this_period": True,
        },
        {
            "track": "B_signed_voucher_reserved_entitlement",
            "rule": "持签署权利凭条 → 先预占一张待核接收权益；凭条只占位不批准。"
            "若班截止前完成当班重核，转 A 轨批准更正；否则锁账时随权益一并移交下一期控制人。",
            "committable_this_period": "conditional_on_reverification_before_lock",
        },
        {
            "track": "C_handover_to_next_period_controller",
            "rule": "无凭条且当班重核未在锁账前完成（或领域/权限不符）→ 本期不改已交阅底稿，"
            "生成移交单与全部生效证据，由下一期控制人在新学期账期建立承接更正联；原账仍提供对照。",
            "committable_this_period": False,
        },
    ],
    "who_may_send_correction": (
        "不是估值发布台直接写底稿，也不是晚收普通价可以改数；只有底稿接收台的同一收件入口，"
        "在账期状态、准许领域、每张底稿的角色权限全部通过后，凭『已确认更正生效版本 + "
        "当班重核完成的新联（或有效凭条预占后按期重核）』才能把更正落进外部模拟底稿。"
    ),
}

TERMINAL_INBOX_STATES = {
    "correction_posted",
    "rejected",
    "no_paper_effect",
    "handed_over",
}


def _seq_of_version(version_id: Optional[str]) -> Optional[int]:
    if not version_id:
        return None
    marker = "-S"
    if marker in version_id:
        tail = version_id.split(marker, 1)[1]
        digits = "".join(ch for ch in tail if ch.isdigit())
        return int(digits) if digits else None
    return None


class ReceivingDesk:
    def __init__(self, store: JsonlStore, config: dict[str, Any]):
        self.store = store
        self.config = config
        self.periods: dict[str, dict[str, Any]] = {p["period_id"]: p for p in config.get("periods", [])}
        self.rooms: dict[str, dict[str, Any]] = {r["room_id"]: r for r in config.get("rooms", [])}
        self.papers: dict[str, dict[str, Any]] = {p["paper_id"]: p for p in config.get("papers", [])}
        self.actors: dict[str, dict[str, Any]] = config.get("actors", {})
        self.projection: dict[str, Any] = self._load_projection()
        self.projection.setdefault("papers", {})
        self.projection.setdefault("inbox", {})
        self.projection.setdefault("entitlements", {})
        self.projection.setdefault("handovers", {})
        self.projection.setdefault("periods", {})
        for pid, period in self.periods.items():
            self.projection["periods"].setdefault(
                pid, {"period_id": pid, "status": period.get("status", "open"), "locked_at": None, "lock_id": None}
            )

    # ------------------------------------------------------------------ store
    def _load_projection(self) -> dict[str, Any]:
        path = self.store.path("wp_register")
        if path.exists():
            import json

            return json.loads(path.read_text(encoding="utf-8"))
        return {}

    def _save_projection(self) -> None:
        self.store.write_json("wp_register", jsonable(self.projection))

    def _log(self, kind: str, record: dict[str, Any]) -> dict[str, Any]:
        return self.store.append(kind, jsonable(record))

    def _transition(self, inbox_id: str, at: Any, actor: str, kind: str, **detail: Any) -> dict[str, Any]:
        seq = len(self.store.all("wp_transitions")) + 1
        record = {
            "transition_id": f"TR-{seq:04d}",
            "at": at.isoformat() if hasattr(at, "isoformat") else at,
            "actor": actor,
            "inbox_id": inbox_id,
            "kind": kind,
            "detail": jsonable(detail),
        }
        self._log("wp_transitions", record)
        return record

    def _locks_for(self, period_id: str) -> list[dict[str, Any]]:
        return [r for r in self.store.all("wp_locks") if r.get("period_id") == period_id]

    def _locked_at(self, period_id: str, when: Any) -> Optional[dict[str, Any]]:
        when_dt = parse_dt(when)
        for lock in self._locks_for(period_id):
            locked_at = parse_dt(lock.get("locked_at"))
            if locked_at and when_dt and locked_at <= when_dt:
                return lock
        return None

    # ------------------------------------------------------------- setup data
    def initialize_papers(self, manifests: list[dict[str, Any]], at: Any) -> None:
        """Freeze each registered paper's original submitted/baseline valuation."""
        nodes_by_version: dict[str, dict[str, Any]] = {}
        for manifest in manifests:
            for node in manifest.get("chain_nodes", []):
                nodes_by_version[node["version_id"]] = node

        existing = {r["paper_id"] for r in self.store.all("wp_originals")}
        for paper_id, paper in self.papers.items():
            if paper_id in existing:
                continue
            base_vid = paper.get("submitted_version_id") or paper.get("baseline_version_id")
            node = nodes_by_version.get(base_vid) if base_vid else None
            original_snapshot = None
            if node is not None:
                original_snapshot = {
                    "version_id": node["version_id"],
                    "ticket_id": node["ticket_id"],
                    "prices": node.get("prices"),
                    "average": node.get("average"),
                    "payoff": node.get("payoff"),
                    "published_at": node.get("published_at"),
                }
            elif paper.get("baseline_snapshot"):
                original_snapshot = paper["baseline_snapshot"]
            record = {
                "paper_id": paper_id,
                "room_id": paper.get("room_id"),
                "period_id": paper.get("period_id"),
                "domain": paper.get("domain"),
                "ticket_id": paper.get("ticket_id"),
                "title": paper.get("title", ""),
                "paper_status": paper.get("status", "registered"),
                "submitted_at": paper.get("submitted_at"),
                "submitted_version_id": paper.get("submitted_version_id"),
                "baseline_version_id": paper.get("baseline_version_id"),
                "carry_for_paper_id": paper.get("carry_for_paper_id"),
                "original_snapshot": jsonable(original_snapshot),
                "frozen_at": at.isoformat() if hasattr(at, "isoformat") else at,
                "immutable": True,
                "note": "底稿原件/交阅基线冻结；后续只允许追加更正联，不修改本记录。",
            }
            self._log("wp_originals", record)
            self.projection["papers"][paper_id] = {
                "paper_id": paper_id,
                "room_id": paper.get("room_id"),
                "period_id": paper.get("period_id"),
                "domain": paper.get("domain"),
                "ticket_id": paper.get("ticket_id"),
                "title": paper.get("title", ""),
                "status": paper.get("status", "registered"),
                "submitted_at": paper.get("submitted_at"),
                "submitted_version_id": paper.get("submitted_version_id"),
                "baseline_version_id": paper.get("baseline_version_id"),
                "carry_for_paper_id": paper.get("carry_for_paper_id"),
                "original": jsonable(original_snapshot),
                "changed": False,
                "correction_count": 0,
                "slip_ids": [],
                "latest": jsonable(original_snapshot),
            }
        self._save_projection()

    def register_vouchers(self) -> None:
        existing = {r["voucher_id"] for r in self.store.all("wp_vouchers")}
        for voucher in self.config.get("vouchers", []):
            if voucher["voucher_id"] in existing:
                continue
            record = dict(voucher)
            record.setdefault("status", "signed")
            self._log("wp_vouchers", record)

    # --------------------------------------------------------------- intake
    def _routable_paper_for_ticket(self, ticket_id: str) -> Optional[dict[str, Any]]:
        # Only papers that already carry a submitted/baseline version are fed by
        # the publication chain; next-period carry papers receive handovers.
        matches = [
            p
            for p in self.papers.values()
            if p.get("ticket_id") == ticket_id and (p.get("submitted_version_id") or p.get("baseline_version_id"))
        ]
        submitted = [p for p in matches if p.get("submitted_version_id")]
        return (submitted or matches)[0] if matches else None

    def _find_voucher(self, paper_id: str, node: dict[str, Any], when: Any) -> Optional[dict[str, Any]]:
        when_dt = parse_dt(when)
        correction_event_id = node.get("correction_event_id") or node.get("trigger_event_id")
        for voucher in self.store.all("wp_vouchers"):
            if voucher.get("paper_id") != paper_id or voucher.get("status") != "signed":
                continue
            if voucher.get("correction_event_id") and correction_event_id and (
                voucher["correction_event_id"] != correction_event_id
            ):
                continue
            signed_at = parse_dt(voucher.get("signed_at"))
            valid_until = parse_dt(voucher.get("valid_until"))
            if signed_at and when_dt and signed_at > when_dt:
                continue
            if valid_until and when_dt and valid_until < when_dt:
                continue
            return voucher
        return None

    def _verified_reverification(
        self, paper_id: str, target_ref: str, when: Any
    ) -> Optional[dict[str, Any]]:
        when_dt = parse_dt(when)
        for rev in self.store.all("wp_reverifications"):
            if rev.get("paper_id") != paper_id or not rev.get("accepted", True):
                continue
            if rev.get("target_ref") not in {target_ref, "any"}:
                continue
            completed = parse_dt(rev.get("completed_at") or rev.get("at"))
            if completed and when_dt and completed > when_dt:
                continue
            if rev.get("result") == "verified":
                return rev
        return None

    def _hard_gate_reasons(self, paper: dict[str, Any], node: dict[str, Any], when: Any) -> list[str]:
        reasons: list[str] = []
        room = self.rooms.get(paper.get("room_id", ""))
        if room is None:
            reasons.append(f"receiving_room_not_registered:{paper.get('room_id')}")
        else:
            allowed = room.get("allowed_domains", [])
            if paper.get("domain") not in allowed:
                reasons.append(
                    f"domain_not_allowed_for_room:{room['room_id']}:{paper.get('domain')}"
                )
        if paper.get("period_id") not in self.periods:
            reasons.append(f"period_not_registered:{paper.get('period_id')}")
        lock = self._locked_at(paper.get("period_id", ""), when)
        if lock is not None:
            reasons.append(f"period_locked:{lock.get('lock_id')}")
        return reasons

    def receive_publication(
        self, manifests: list[dict[str, Any]], *, as_of: Any, actor: str = "INTAKE-CLERK-ZHOU"
    ) -> dict[str, Any]:
        """Single intake entry: read the publication chain feed at ``as_of``."""
        from .publication import visible_manifest

        created: list[dict[str, Any]] = []
        replayed = 0
        for manifest in manifests:
            view = visible_manifest(manifest, as_of)
            for node in view["chain_nodes"]:
                outcome = self._receive_chain_node(node, as_of=as_of, actor=actor)
                if outcome.get("replayed"):
                    replayed += 1
                else:
                    created.append(outcome)
            for late in view["late_arrivals"]:
                outcome = self._receive_late_notice(late, as_of=as_of, actor=actor)
                if outcome.get("replayed"):
                    replayed += 1
                else:
                    created.append(outcome)
        self._save_projection()
        return {"as_of": as_of, "actor": actor, "created": created, "replayed_count": replayed}

    def _upsert_inbox(self, item: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        inbox_id = item["inbox_id"]
        if inbox_id in self.projection["inbox"]:
            existing = dict(self.projection["inbox"][inbox_id])
            existing["replayed"] = True
            return existing, True
        self._log("wp_inbox", item)
        self.projection["inbox"][inbox_id] = dict(item)
        return dict(item), False

    def _receive_chain_node(self, node: dict[str, Any], *, as_of: Any, actor: str) -> dict[str, Any]:
        paper = self._routable_paper_for_ticket(node["ticket_id"])
        base_vid = None
        if paper is not None:
            base_vid = paper.get("submitted_version_id") or paper.get("baseline_version_id")
        base_seq = _seq_of_version(base_vid)
        is_basis = base_vid == node["version_id"] or (
            base_seq is not None and node.get("seq") is not None and node["seq"] <= base_seq
        )
        if paper is None or is_basis:
            # Already-adopted basis history (or a feed with no registered paper):
            # it is the published chain but not a new correction intake item.
            return {"inbox_id": None, "replayed": False, "skipped": True, "reason": "basis_or_no_paper"}

        inbox_id = f"INBOX-{paper['paper_id']}-{node['version_id']}"
        existing = self.projection["inbox"].get(inbox_id)
        if existing is not None:
            return {**existing, "replayed": True}

        change = node.get("change") or {}
        item: dict[str, Any] = {
            "inbox_id": inbox_id,
            "kind": "confirmed_correction" if node.get("revision_class") == "confirmed_correction" else "chain_change",
            "received_at": as_of.isoformat() if hasattr(as_of, "isoformat") else as_of,
            "received_by": actor,
            "single_entry": "INTAKE-RCV-ROOM-2",
            "room_id": paper.get("room_id"),
            "paper_id": paper["paper_id"],
            "period_id": paper.get("period_id"),
            "domain": paper.get("domain"),
            "ticket_id": node["ticket_id"],
            "chain_version_id": node["version_id"],
            "correction_event_id": node.get("correction_event_id") or node.get("trigger_event_id"),
            "revision_class": node.get("revision_class"),
            "correction": node.get("correction"),
            "old_prices": change.get("old_prices") if change else None,
            "new_prices": node.get("prices"),
            "old_average": change.get("old_average") if change else None,
            "new_average": node.get("average"),
            "old_payoff": change.get("old_payoff") if change else None,
            "new_payoff": node.get("payoff"),
            "delta_payoff": change.get("delta_payoff") if change else None,
            "prev_version_id": change.get("prev_version_id") if change else None,
            "verification_ids": [],
            "voucher_id": None,
            "entitlement_id": None,
            "slip_id": None,
            "handover_id": None,
            "replayed": False,
        }

        gate_reasons = self._hard_gate_reasons(paper, node, as_of)
        if gate_reasons:
            item["status"] = "rejected"
            item["disposition"] = "rejected_at_intake"
            item["reasons"] = gate_reasons
            item["note"] = "未通过账期/领域/权限/锁账校验，不建立更正联。"
            stored, _ = self._upsert_inbox(item)
            self._transition(inbox_id, as_of, actor, "intake_rejected", reasons=gate_reasons)
            return stored

        ready_rev = self._verified_reverification(paper["paper_id"], item["correction_event_id"], as_of)
        if ready_rev is not None:
            item["verification_ids"].append(ready_rev["verification_id"])
            item["status"] = "ready_to_commit"
            item["disposition"] = "on_duty_reverification_completed_ready_for_approval"
            stored, _ = self._upsert_inbox(item)
            self._transition(inbox_id, as_of, actor, "intake_ready_with_reverification",
                             verification_id=ready_rev["verification_id"])
            return stored

        voucher = self._find_voucher(paper["paper_id"], node, as_of)
        if voucher is not None:
            ent_seq = len(self.store.all("wp_entitlements")) + 1
            entitlement_id = f"ENT-{paper['paper_id']}-{ent_seq:02d}"
            entitlement = {
                "entitlement_id": entitlement_id,
                "entitlement_type": "pending_verification_receiving_right",
                "paper_id": paper["paper_id"],
                "period_id": paper.get("period_id"),
                "ticket_id": node["ticket_id"],
                "chain_version_id": node["version_id"],
                "correction_event_id": item["correction_event_id"],
                "voucher_id": voucher["voucher_id"],
                "reserved_at": item["received_at"],
                "reserved_by": actor,
                "status": "reserved_pending_verification",
                "verification_id": None,
                "slip_id": None,
                "handover_id": None,
                "note": "权利凭条预占待核接收权益；凭条不构成批准，仍须当班重核并在锁账前批准。",
            }
            self._log("wp_entitlements", entitlement)
            self.projection["entitlements"][entitlement_id] = dict(entitlement)
            item["voucher_id"] = voucher["voucher_id"]
            item["entitlement_id"] = entitlement_id
            item["status"] = "reserved_pending_verification"
            item["disposition"] = "entitlement_reserved_against_signed_voucher"
            item["reasons"] = []
            stored, _ = self._upsert_inbox(item)
            self._transition(inbox_id, as_of, actor, "entitlement_reserved",
                             entitlement_id=entitlement_id, voucher_id=voucher["voucher_id"])
            return stored

        item["status"] = "awaiting_reverification"
        item["disposition"] = "awaiting_on_duty_reverification_or_voucher"
        item["reasons"] = ["no_completed_on_duty_reverification", "no_valid_rights_voucher"]
        stored, _ = self._upsert_inbox(item)
        self._transition(inbox_id, as_of, actor, "intake_awaiting_reverification")
        return stored

    def _receive_late_notice(self, late: dict[str, Any], *, as_of: Any, actor: str) -> dict[str, Any]:
        ticket_id = late["ticket_id"]
        paper = self._routable_paper_for_ticket(ticket_id)
        inbox_id = f"INBOX-LATE-{ticket_id}-{late['event_id']}"
        if inbox_id in self.projection["inbox"]:
            return {**self.projection["inbox"][inbox_id], "replayed": True}
        item = {
            "inbox_id": inbox_id,
            "kind": "late_ordinary_quote_notice",
            "received_at": as_of.isoformat() if hasattr(as_of, "isoformat") else as_of,
            "received_by": actor,
            "single_entry": "INTAKE-RCV-ROOM-2",
            "room_id": paper.get("room_id") if paper else None,
            "paper_id": paper["paper_id"] if paper else None,
            "period_id": paper.get("period_id") if paper else None,
            "domain": late.get("domain"),
            "ticket_id": ticket_id,
            "chain_version_id": None,
            "correction_event_id": None,
            "late_event_id": late["event_id"],
            "late_value": late.get("value"),
            "late_source_time": late.get("source_time"),
            "late_received_at": late.get("received_at"),
            "naive_payoff": (late.get("naive_counterfactual") or {}).get("payoff"),
            "adopted_payoff": late.get("adopted_payoff"),
            "status": "no_paper_effect",
            "disposition": "publisher_suppressed_late_ordinary_quote_trajectory_not_regressed",
            "reasons": [],
            "verification_ids": [],
            "voucher_id": None,
            "entitlement_id": None,
            "slip_id": None,
            "handover_id": None,
            "replayed": False,
            "note": late.get("note"),
        }
        self._upsert_inbox(item)
        self._transition(inbox_id, as_of, actor, "late_notice_recorded_no_paper_change")
        return item

    # ---------------------------------------------------------- reverification
    def record_reverification(
        self,
        *,
        verification_id: str,
        paper_id: str,
        target_ref: str,
        verifier: str,
        at: Any,
        completed_at: Any = None,
        result: str = "verified",
        recomputed: Optional[dict[str, Any]] = None,
        note: str = "",
    ) -> dict[str, Any]:
        paper = self.papers.get(paper_id)
        reasons: list[str] = []
        if paper is None:
            reasons.append(f"paper_not_registered:{paper_id}")
            authorized = False
        else:
            room = self.rooms.get(paper.get("room_id", ""), {})
            authorized = verifier in paper.get("permissions", {}).get("reverifiers", []) or verifier in room.get(
                "duty_reverifiers", []
            )
            if not authorized:
                reasons.append(f"verifier_not_authorized_for_paper:{verifier}:{paper_id}")
        if result != "verified":
            reasons.append(f"reverification_result_{result}")

        record = {
            "verification_id": verification_id,
            "paper_id": paper_id,
            "target_ref": target_ref,
            "verifier": verifier,
            "verifier_role": (self.actors.get(verifier) or {}).get("role", ""),
            "recorded_at": at.isoformat() if hasattr(at, "isoformat") else at,
            "completed_at": (completed_at or at).isoformat()
            if hasattr(completed_at or at, "isoformat")
            else (completed_at or at),
            "result": result,
            "recomputed": jsonable(recomputed),
            "accepted": not reasons,
            "reasons": reasons,
            "note": note,
        }
        self._log("wp_reverifications", record)

        if not reasons:
            for inbox_id, item in self.projection["inbox"].items():
                if item.get("paper_id") != paper_id:
                    continue
                refs = {item.get("chain_version_id"), item.get("correction_event_id")}
                if target_ref not in refs:
                    continue
                if verification_id not in item["verification_ids"]:
                    item["verification_ids"].append(verification_id)
                if item["status"] in {"awaiting_reverification", "reserved_pending_verification"}:
                    item["status"] = "ready_to_commit"
                    item["disposition"] = "on_duty_reverification_completed_ready_for_approval"
                ent_id = item.get("entitlement_id")
                if ent_id and ent_id in self.projection["entitlements"]:
                    ent = self.projection["entitlements"][ent_id]
                    # A reverification arriving after lock/handover only adds
                    # evidence; it must not roll the entitlement lifecycle back
                    # from carried_forward / converted_to_slip.
                    if ent.get("status") == "reserved_pending_verification":
                        ent["status"] = "verified_ready"
                        ent["verification_id"] = verification_id
                self._transition(
                    inbox_id,
                    record["completed_at"],
                    verifier,
                    "reverification_completed",
                    verification_id=verification_id,
                    recomputed=jsonable(recomputed),
                )
        self._save_projection()
        return record

    # ----------------------------------------------------------- correction slip
    def _resolve_inbox(self, *, inbox_id: Optional[str], target_ref: Optional[str]) -> Optional[dict[str, Any]]:
        if inbox_id:
            return self.projection["inbox"].get(inbox_id)
        if target_ref:
            for item in self.projection["inbox"].values():
                if item.get("chain_version_id") == target_ref or item.get("correction_event_id") == target_ref:
                    return item
        return None

    def commit_correction(
        self, *, actor: str, at: Any, inbox_id: Optional[str] = None, target_ref: Optional[str] = None
    ) -> dict[str, Any]:
        item = self._resolve_inbox(inbox_id=inbox_id, target_ref=target_ref)
        if item is None:
            return {"ok": False, "replayed": False, "reasons": ["inbox_item_not_found"]}

        iid = item["inbox_id"]
        if item["status"] == "correction_posted" and item.get("slip_id"):
            slip = self.store.find("wp_slips", slip_id=item["slip_id"])
            return {"ok": True, "replayed": True, "inbox_id": iid, "slip": jsonable(slip)}

        paper = self.papers.get(item["paper_id"])
        reasons: list[str] = []
        if paper is None:
            reasons.append(f"paper_not_registered:{item['paper_id']}")
        else:
            approvers = paper.get("permissions", {}).get("approvers", [])
            if actor not in approvers:
                reasons.append(f"actor_not_authorized_to_approve_paper:{actor}:{paper['paper_id']}")
            lock = self._locked_at(paper.get("period_id", ""), at)
            if lock is not None:
                reasons.append(f"period_locked:{lock['lock_id']}")

        if item["status"] in {"rejected", "no_paper_effect", "handed_over"}:
            reasons.append(f"inbox_item_not_committable:{item['status']}")

        rev = None
        if not reasons or all("period_locked" not in r and "actor_not_authorized" not in r for r in reasons):
            rev = self._verified_reverification(
                item["paper_id"], item.get("correction_event_id") or item.get("chain_version_id"), at
            )
            if rev is None:
                reasons.append("on_duty_reverification_not_completed_before_commit")

        if reasons:
            self._transition(iid, at, actor, "commit_denied", reasons=reasons)
            self._save_projection()
            return {"ok": False, "replayed": False, "inbox_id": iid, "reasons": reasons}

        assert paper is not None and rev is not None
        paper_slips = [s for s in self.store.all("wp_slips") if s.get("paper_id") == paper["paper_id"]]
        slip_seq = len(paper_slips) + 1
        slip_id = f"SLIP-{paper['paper_id']}-{slip_seq:03d}"
        entry_id = f"CORR-JE-{slip_id}"

        slip = {
            "slip_id": slip_id,
            "slip_kind": "correction",
            "paper_id": paper["paper_id"],
            "room_id": paper.get("room_id"),
            "period_id": paper.get("period_id"),
            "domain": paper.get("domain"),
            "ticket_id": item["ticket_id"],
            "inbox_id": iid,
            "chain_version_id": item["chain_version_id"],
            "correction_event_id": item.get("correction_event_id"),
            "correction_detail": item.get("correction"),
            "voucher_id": item.get("voucher_id"),
            "entitlement_id": item.get("entitlement_id"),
            "verification_id": rev["verification_id"],
            "created_at": at.isoformat() if hasattr(at, "isoformat") else at,
            "created_by": actor,
            "approved_at": at.isoformat() if hasattr(at, "isoformat") else at,
            "approved_by": actor,
            "status": "approved",
            "append_only": True,
            "value_before": {
                "version_id": item.get("prev_version_id"),
                "prices": item.get("old_prices"),
                "average": item.get("old_average"),
                "payoff": item.get("old_payoff"),
            },
            "value_after": {
                "prices": item.get("new_prices"),
                "average": item.get("new_average"),
                "payoff": item.get("new_payoff"),
                "version_id": item["chain_version_id"],
            },
            "delta_payoff": item.get("delta_payoff"),
            "original_paper_id": paper.get("carry_for_paper_id") or paper["paper_id"],
            "note": "更正联只追加；原交阅底稿与原账分录不修改，继续作为对照。",
        }
        # The before version is the previous chain node captured in old_prices;
        # record its version id when available from the change linkage.
        self._log("wp_slips", slip)

        entry = {
            "entry_id": entry_id,
            "slip_id": slip_id,
            "entry_type": "valuation_correction",
            "paper_id": paper["paper_id"],
            "period_id": paper.get("period_id"),
            "ticket_id": item["ticket_id"],
            "posted_at": slip["approved_at"],
            "posted_by": actor,
            "simulation_ledger": "INDEPENDENT_SIMULATION_WORKPAPER_LEDGER",
            "metric": "asian_option_point_in_time_payoff",
            "original_baseline_paper_id": paper.get("carry_for_paper_id") or paper["paper_id"],
            "old_prices": item.get("old_prices"),
            "new_prices": item.get("new_prices"),
            "old_average": item.get("old_average"),
            "new_average": item.get("new_average"),
            "old_payoff": item.get("old_payoff"),
            "new_payoff": item.get("new_payoff"),
            "delta_payoff": item.get("delta_payoff"),
            "append_only": True,
            "does_not_reverse_original_entry": True,
            "linked_chain_version": item["chain_version_id"],
            "linked_verification": rev["verification_id"],
        }
        self._log("wp_correction_entries", entry)

        item["status"] = "correction_posted"
        item["disposition"] = "approved_append_only_correction_slip"
        item["slip_id"] = slip_id
        paper_view = self.projection["papers"].setdefault(paper["paper_id"], {})
        paper_view.setdefault("slip_ids", []).append(slip_id)
        paper_view["changed"] = True
        paper_view["correction_count"] = paper_view.get("correction_count", 0) + 1
        paper_view["latest"] = {
            "version_id": item["chain_version_id"],
            "prices": item.get("new_prices"),
            "average": item.get("new_average"),
            "payoff": item.get("new_payoff"),
        }
        ent_id = item.get("entitlement_id")
        if ent_id and ent_id in self.projection["entitlements"]:
            ent = self.projection["entitlements"][ent_id]
            ent["status"] = "converted_to_slip"
            ent["slip_id"] = slip_id
        self._transition(iid, at, actor, "correction_slip_approved", slip_id=slip_id, entry_id=entry_id)
        self._save_projection()
        return {"ok": True, "replayed": False, "inbox_id": iid, "slip": jsonable(slip), "entry": jsonable(entry)}

    # ------------------------------------------------- close / lock / handover
    def finalize_period(self, *, period_id: str, at: Any, actor: str) -> dict[str, Any]:
        period = self.periods.get(period_id)
        if period is None:
            return {"ok": False, "replayed": False, "reasons": [f"period_not_registered:{period_id}"]}
        if actor != period.get("controller") and not any(
            actor in p.get("permissions", {}).get("approvers", [])
            for p in self.papers.values()
            if p.get("period_id") == period_id
        ):
            return {"ok": False, "replayed": False, "reasons": [f"actor_not_period_controller:{actor}:{period_id}"]}

        existing = self._locks_for(period_id)
        if existing:
            return {"ok": True, "replayed": True, "lock": jsonable(existing[0]), "handovers": []}

        when_dt = parse_dt(at)
        lock_id = f"LOCK-{period_id}-{when_dt.strftime('%Y%m%dT%H%M') if when_dt else 'close'}"
        lock = {
            "lock_id": lock_id,
            "period_id": period_id,
            "locked_at": at.isoformat() if hasattr(at, "isoformat") else at,
            "locked_by": actor,
            "reason": "semester_close_shift_deadline",
            "scope": "receiving_desk_period_intake_and_approval",
            "separate_from_upstream_evidence": True,
            "note": "账期单独锁定；发布台生效链与上游更正证据不被锁定动作修改。",
        }
        self._log("wp_locks", lock)
        self.projection["periods"].setdefault(period_id, {})
        self.projection["periods"][period_id].update(
            {"status": "locked", "locked_at": lock["locked_at"], "lock_id": lock_id}
        )

        handovers: list[dict[str, Any]] = []
        seq = len(self.store.all("wp_handovers"))
        for inbox_id, item in list(self.projection["inbox"].items()):
            if item.get("period_id") != period_id or item.get("status") in TERMINAL_INBOX_STATES:
                continue
            seq += 1
            handover_id = f"HANDOFF-{period_id}-{seq:03d}"
            target_period_id = period.get("next_period_id")
            target_paper = next(
                (
                    p
                    for p in self.papers.values()
                    if p.get("carry_for_paper_id") == item.get("paper_id")
                    and p.get("period_id") == target_period_id
                ),
                None,
            )
            if item.get("entitlement_id"):
                route_reason = "voucher_reserved_but_on_duty_reverification_not_completed_before_lock"
            elif item.get("status") == "ready_to_commit":
                route_reason = "reverified_but_approval_not_completed_before_lock"
            else:
                route_reason = "no_voucher_and_on_duty_reverification_not_completed_before_deadline"
            original = self.store.find("wp_originals", paper_id=item.get("paper_id"))
            handover = {
                "handover_id": handover_id,
                "kind": "late_correction_carryforward",
                "from_period_id": period_id,
                "to_period_id": target_period_id,
                "next_controller": period.get("next_controller"),
                "source_paper_id": item.get("paper_id"),
                "target_paper_id": target_paper["paper_id"] if target_paper else None,
                "room_id": item.get("room_id"),
                "domain": item.get("domain"),
                "ticket_id": item.get("ticket_id"),
                "inbox_id": inbox_id,
                "chain_version_id": item.get("chain_version_id"),
                "correction_event_id": item.get("correction_event_id"),
                "voucher_id": item.get("voucher_id"),
                "entitlement_id": item.get("entitlement_id"),
                "verification_ids": list(item.get("verification_ids", [])),
                "value_before": {"prices": item.get("old_prices"), "payoff": item.get("old_payoff")},
                "value_after": {"prices": item.get("new_prices"), "payoff": item.get("new_payoff")},
                "delta_payoff": item.get("delta_payoff"),
                "original_baseline": (original or {}).get("original_snapshot"),
                "route_reason": route_reason,
                "created_at": lock["locked_at"],
                "created_by": actor,
                "status": "transferred_to_next_period_controller",
                "accepted_slip_id": None,
                "note": "迟收合法更正移交下一期控制人；本期原账与交阅底稿保留对照，不做改写。",
            }
            self._log("wp_handovers", handover)
            self.projection["handovers"][handover_id] = dict(handover)
            item["status"] = "handed_over"
            item["disposition"] = "transferred_to_next_period_controller"
            item["handover_id"] = handover_id
            ent_id = item.get("entitlement_id")
            if ent_id and ent_id in self.projection["entitlements"]:
                self.projection["entitlements"][ent_id]["status"] = "carried_forward"
                self.projection["entitlements"][ent_id]["handover_id"] = handover_id
            self._transition(inbox_id, at, actor, "handed_over_to_next_period", handover_id=handover_id,
                             route_reason=route_reason)
            handovers.append(jsonable(handover))

        self._save_projection()
        return {"ok": True, "replayed": False, "lock": jsonable(lock), "handovers": handovers}

    def receive_handovers(
        self, *, at: Any, actor: str, handover_ids: Optional[list[str]] = None
    ) -> dict[str, Any]:
        """Next-period controller accepts carried corrections and raises new slips."""
        results: list[dict[str, Any]] = []
        for handover in self.store.all("wp_handovers"):
            hid = handover["handover_id"]
            if handover_ids and hid not in handover_ids:
                continue
            projected = self.projection["handovers"].get(hid, {})
            if projected.get("status") == "accepted_in_next_period":
                results.append({"handover_id": hid, "ok": True, "replayed": True,
                                "slip_id": projected.get("accepted_slip_id")})
                continue

            target_paper = self.papers.get(handover.get("target_paper_id") or "")
            reasons: list[str] = []
            if target_paper is None:
                reasons.append(f"carry_target_paper_not_registered:{handover.get('target_paper_id')}")
            else:
                if actor not in target_paper.get("permissions", {}).get("approvers", []):
                    reasons.append(f"actor_not_authorized_for_carry_paper:{actor}:{target_paper['paper_id']}")
                if self._locked_at(target_paper.get("period_id", ""), at):
                    reasons.append(f"target_period_locked:{target_paper.get('period_id')}")
                rev = self._verified_reverification(
                    target_paper["paper_id"], handover.get("correction_event_id"), at
                )
                # Carried evidence may have been re-verified against the source paper.
                if rev is None:
                    for rev_record in self.store.all("wp_reverifications"):
                        if rev_record.get("target_ref") == handover.get("correction_event_id") and rev_record.get("accepted"):
                            completed = parse_dt(rev_record.get("completed_at") or rev_record.get("at"))
                            when_dt = parse_dt(at)
                            if completed and when_dt and completed <= when_dt:
                                rev = rev_record
                                break
                if rev is None:
                    reasons.append("next_period_reverification_evidence_missing")

            if reasons:
                self._transition(handover["inbox_id"], at, actor, "handover_acceptance_denied", reasons=reasons)
                results.append({"handover_id": hid, "ok": False, "reasons": reasons})
                continue

            assert target_paper is not None and rev is not None
            paper_slips = [s for s in self.store.all("wp_slips") if s.get("paper_id") == target_paper["paper_id"]]
            slip_id = f"SLIP-{target_paper['paper_id']}-{len(paper_slips) + 1:03d}"
            entry_id = f"CORR-JE-{slip_id}"
            slip = {
                "slip_id": slip_id,
                "slip_kind": "carryforward_correction",
                "paper_id": target_paper["paper_id"],
                "room_id": target_paper.get("room_id"),
                "period_id": target_paper.get("period_id"),
                "domain": target_paper.get("domain"),
                "ticket_id": handover.get("ticket_id"),
                "inbox_id": handover["inbox_id"],
                "chain_version_id": handover.get("chain_version_id"),
                "correction_event_id": handover.get("correction_event_id"),
                "source_handover_id": hid,
                "source_paper_id": handover.get("source_paper_id"),
                "voucher_id": handover.get("voucher_id"),
                "entitlement_id": handover.get("entitlement_id"),
                "verification_id": rev["verification_id"],
                "created_at": at.isoformat() if hasattr(at, "isoformat") else at,
                "created_by": actor,
                "approved_at": at.isoformat() if hasattr(at, "isoformat") else at,
                "approved_by": actor,
                "status": "approved",
                "append_only": True,
                "value_before": handover.get("value_before"),
                "value_after": handover.get("value_after"),
                "delta_payoff": handover.get("delta_payoff"),
                "original_paper_id": handover.get("source_paper_id"),
                "note": "下期承接移交更正，建立新的更正联；原期底稿与原账仍提供对照。",
            }
            self._log("wp_slips", slip)
            entry = {
                "entry_id": entry_id,
                "slip_id": slip_id,
                "entry_type": "carryforward_valuation_correction",
                "paper_id": target_paper["paper_id"],
                "period_id": target_paper.get("period_id"),
                "ticket_id": handover.get("ticket_id"),
                "posted_at": slip["approved_at"],
                "posted_by": actor,
                "simulation_ledger": "INDEPENDENT_SIMULATION_WORKPAPER_LEDGER",
                "source_handover_id": hid,
                "source_period_id": handover.get("from_period_id"),
                "source_paper_id": handover.get("source_paper_id"),
                "old_prices": (handover.get("value_before") or {}).get("prices"),
                "new_prices": (handover.get("value_after") or {}).get("prices"),
                "old_payoff": (handover.get("value_before") or {}).get("payoff"),
                "new_payoff": (handover.get("value_after") or {}).get("payoff"),
                "delta_payoff": handover.get("delta_payoff"),
                "append_only": True,
                "does_not_reverse_original_entry": True,
                "linked_chain_version": handover.get("chain_version_id"),
                "linked_verification": rev["verification_id"],
            }
            self._log("wp_correction_entries", entry)

            self.projection["handovers"][hid].update(
                {"status": "accepted_in_next_period", "accepted_slip_id": slip_id, "accepted_at": slip["approved_at"]}
            )
            paper_view = self.projection["papers"].setdefault(target_paper["paper_id"], {})
            paper_view.setdefault("slip_ids", []).append(slip_id)
            paper_view["changed"] = True
            paper_view["correction_count"] = paper_view.get("correction_count", 0) + 1
            paper_view["latest"] = {
                "version_id": handover.get("chain_version_id"),
                "prices": (handover.get("value_after") or {}).get("prices"),
                "payoff": (handover.get("value_after") or {}).get("payoff"),
            }
            source_item = self.projection["inbox"].get(handover["inbox_id"])
            if source_item is not None:
                source_item["carry_slip_id"] = slip_id
            self._transition(handover["inbox_id"], at, actor, "carryforward_slip_approved",
                            handover_id=hid, slip_id=slip_id, entry_id=entry_id,
                            target_paper_id=target_paper["paper_id"])
            results.append({"handover_id": hid, "ok": True, "replayed": False,
                             "slip": jsonable(slip), "entry": jsonable(entry)})
        self._save_projection()
        return {"results": results}

    # ----------------------------------------------------------------- queries
    def inbox_query(self) -> list[dict[str, Any]]:
        return [dict(item) for item in sorted(
            self.projection["inbox"].values(),
            key=lambda i: (str(i.get("received_at")), str(i.get("inbox_id"))),
        )]

    def paper_change_register(self) -> list[dict[str, Any]]:
        rows = []
        for paper_id, view in sorted(self.projection["papers"].items()):
            rows.append(
                {
                    "paper_id": paper_id,
                    "room_id": view.get("room_id"),
                    "period_id": view.get("period_id"),
                    "domain": view.get("domain"),
                    "ticket_id": view.get("ticket_id"),
                    "title": view.get("title"),
                    "paper_status": view.get("status"),
                    "submitted_version_id": view.get("submitted_version_id"),
                    "carry_for_paper_id": view.get("carry_for_paper_id"),
                    "original": view.get("original"),
                    "changed": bool(view.get("changed")),
                    "correction_count": view.get("correction_count", 0),
                    "slip_ids": list(view.get("slip_ids", [])),
                    "latest_view": view.get("latest"),
                }
            )
        return rows

    def counts(self) -> dict[str, int]:
        inbox = self.projection["inbox"]
        return {
            "inbox_items": len(inbox),
            "correction_posted_items": sum(1 for i in inbox.values() if i.get("status") == "correction_posted"),
            "entitlements_reserved": sum(
                1 for e in self.projection["entitlements"].values()
                if e.get("status") in {"reserved_pending_verification", "verified_ready"}
            ),
            "entitlements_converted": sum(
                1 for e in self.projection["entitlements"].values() if e.get("status") == "converted_to_slip"
            ),
            "entitlements_carried": sum(
                1 for e in self.projection["entitlements"].values() if e.get("status") == "carried_forward"
            ),
            "slips": len(self.store.all("wp_slips")),
            "correction_entries": len(self.store.all("wp_correction_entries")),
            "handovers": len(self.store.all("wp_handovers")),
            "handovers_accepted_next_period": sum(
                1 for h in self.projection["handovers"].values()
                if h.get("status") == "accepted_in_next_period"
            ),
            "period_locks": len(self.store.all("wp_locks")),
            "reverifications": len(self.store.all("wp_reverifications")),
            "rejected_items": sum(1 for i in inbox.values() if i.get("status") == "rejected"),
            "late_notices": sum(1 for i in inbox.values() if i.get("kind") == "late_ordinary_quote_notice"),
            "papers_changed": sum(1 for p in self.projection["papers"].values() if p.get("changed")),
        }

    def build_result(self, spec: dict[str, Any], action_results: list[dict[str, Any]], publication: dict[str, Any]) -> dict[str, Any]:
        return {
            "exercise": spec.get("name"),
            "exercise_kind": "external_valuation_workpaper_intake",
            "desk_policy": SETTLED_CLOSE_POLICY,
            "agreement": spec.get("desk", {}).get("agreement"),
            "shift": spec.get("desk", {}).get("shift"),
            "single_intake_entry": "INTAKE-RCV-ROOM-2",
            "publication_summary": publication.get("summary"),
            "counts": self.counts(),
            "paper_change_register": self.paper_change_register(),
            "inbox": self.inbox_query(),
            "correction_slips": self.store.all("wp_slips"),
            "correction_ledger_entries": self.store.all("wp_correction_entries"),
            "entitlements": list(self.projection["entitlements"].values()),
            "handovers": list(self.projection["handovers"].values()),
            "period_locks": self.store.all("wp_locks"),
            "reverifications": self.store.all("wp_reverifications"),
            "vouchers": self.store.all("wp_vouchers"),
            "original_papers": self.store.all("wp_originals"),
            "transitions": self.store.all("wp_transitions"),
            "action_results": action_results,
            "answer": {
                "who_may_send_correction": SETTLED_CLOSE_POLICY["who_may_send_correction"],
                "this_period_commitment": {
                    "committed_corrections": [
                        row["paper_id"]
                        for row in self.paper_change_register()
                        if row.get("period_id") == "SEM-2026-FALL" and row["changed"]
                    ],
                    "not_committed_but_transferred": [
                        h.get("source_paper_id")
                        for h in self.projection["handovers"].values()
                    ],
                    "original_accounts_retained_for_comparison": True,
                },
            },
        }
