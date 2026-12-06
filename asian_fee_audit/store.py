from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Optional


class JsonlStore:
    """Append-only local audit store.

    Market events, broker orders/fills, fee decisions and accounting entries are
    kept as JSONL so every source record remains independently queryable.

    The external-workpaper exercise adds the publication desk's separate
    upstream evidence/effective-chain logs and the receiving desk's inbox,
    vouchers, reverifications, entitlements, correction slips, append-only
    correction ledger, handovers and period-lock logs.
    """

    KINDS = (
        "events", "orders", "fills", "registrations", "ledger",
        # Valuation publication desk (估值发布台)
        "pub_evidence", "pub_chain", "pub_late",
        # Workpaper receiving desk (底稿接收台)
        "wp_inbox", "wp_transitions", "wp_originals", "wp_vouchers",
        "wp_reverifications", "wp_entitlements", "wp_slips",
        "wp_correction_entries", "wp_handovers", "wp_locks",
    )

    def __init__(self, state_dir: str | Path, reset: bool = False):
        self.dir = Path(state_dir)
        if reset and self.dir.exists():
            shutil.rmtree(self.dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, list[dict[str, Any]]] = {k: [] for k in self.KINDS}
        self._load()

    def path(self, name: str) -> Path:
        if name in self.KINDS:
            return self.dir / f"{name}.jsonl"
        return self.dir / f"{name}.json"

    def _load(self) -> None:
        for kind in self.KINDS:
            path = self.path(kind)
            if not path.exists():
                continue
            with path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line:
                        self._cache[kind].append(json.loads(line))

    def write_json(self, name: str, data: dict[str, Any]) -> Path:
        path = self.path(name)
        with path.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        return path

    def append(self, kind: str, record: dict[str, Any]) -> dict[str, Any]:
        if kind not in self.KINDS:
            raise ValueError(f"unknown store kind: {kind}")
        self._cache[kind].append(record)
        with self.path(kind).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        return record

    def all(self, kind: str) -> list[dict[str, Any]]:
        return list(self._cache[kind])

    def find(self, kind: str, **kwargs: Any) -> Optional[dict[str, Any]]:
        for record in self.all(kind):
            if all(record.get(k) == v for k, v in kwargs.items()):
                return record
        return None

    def find_many(self, kind: str, **kwargs: Any) -> list[dict[str, Any]]:
        return [r for r in self.all(kind) if all(r.get(k) == v for k, v in kwargs.items())]

    def registration_by_key(self, key: str) -> Optional[dict[str, Any]]:
        return self.find("registrations", idempotency_key=key)

    def registration_by_fill(self, fill_id: str) -> Optional[dict[str, Any]]:
        return self.find("registrations", fill_id=fill_id)
