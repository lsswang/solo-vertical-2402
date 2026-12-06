"""End-to-end runner for external-workpaper desk exercise specs.

A desk spec describes the two teaching clearing rooms, semester periods, the
receiving room's domain allowlist, per-paper permissions, signed vouchers, the
valuation feeds (events + separate correction confirmations) and a scripted
agenda of intake / reverification / approval / close / handover actions with
simulated clocks. The runner is deterministic and dependency-free.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .model import jsonable
from .publication import publish_spec
from .store import JsonlStore
from .workpapers import ReceivingDesk
from .scenario import load_spec


def _dispatch(desk: ReceivingDesk, action: dict[str, Any], manifests: list[dict[str, Any]]) -> dict[str, Any]:
    kind = action.get("action")
    at = action.get("at")
    actor = action.get("actor", "")
    if kind == "present-feed":
        return desk.receive_publication(manifests, as_of=at, actor=actor)
    if kind == "reverify":
        return desk.record_reverification(
            verification_id=action["verification_id"],
            paper_id=action["paper_id"],
            target_ref=action["target_ref"],
            verifier=action["verifier"],
            at=at,
            completed_at=action.get("completed_at"),
            result=action.get("result", "verified"),
            recomputed=action.get("recomputed"),
            note=action.get("note", ""),
        )
    if kind == "commit-slip":
        return desk.commit_correction(
            actor=actor,
            at=at,
            inbox_id=action.get("inbox_id"),
            target_ref=action.get("target_ref"),
        )
    if kind == "finalize-close":
        return desk.finalize_period(period_id=action["period_id"], at=at, actor=actor)
    if kind == "receive-handovers":
        return desk.receive_handovers(at=at, actor=actor, handover_ids=action.get("handover_ids"))
    raise ValueError(f"unknown agenda action: {kind!r}")


def run_desk_exercise(spec: dict[str, Any] | str | Path, state_dir: str | Path, reset: bool = False) -> dict[str, Any]:
    if isinstance(spec, (str, Path)):
        spec = load_spec(spec)

    store = JsonlStore(state_dir, reset=reset)
    publication = publish_spec(spec, store)
    manifests = publication["manifests"]

    desk = ReceivingDesk(store, spec)
    desk.initialize_papers(manifests, at=spec.get("desk", {}).get("run_clock"))
    desk.register_vouchers()

    action_results: list[dict[str, Any]] = []
    for action in spec.get("agenda", []):
        result = _dispatch(desk, action, manifests)
        action_results.append(
            {
                "action": action.get("action"),
                "at": action.get("at"),
                "actor": action.get("actor"),
                "target": action.get("target_ref") or action.get("period_id") or action.get("paper_id"),
                "result": jsonable(result),
            }
        )

    result = desk.build_result(spec, action_results, publication)
    store.write_json("wp_result", jsonable(result))
    store.write_json(
        "desk_result",
        jsonable(
            {
                "spec_name": spec.get("name"),
                "state_dir": str(store.dir),
                "publication_summary": publication["summary"],
                "desk_counts": result["counts"],
                "paper_change_register": result["paper_change_register"],
                "action_results": action_results,
            }
        ),
    )
    return result
