"""MemoryStore: threads in a dict, for scripts and tests (design 0005, §8)."""

from __future__ import annotations

import copy
from typing import Optional

from .base import StoreConflict, snapshot


class MemoryStore:
    """An in-process TreeStore. load() returns a deep copy, so callers never
    share state with the store. Grows without bound: use SQLiteStore or
    PostgresStore in servers."""

    def __init__(self) -> None:
        self._threads: dict[str, dict] = {}

    async def load(self, thread_id: str) -> Optional[dict]:
        snap = self._threads.get(thread_id)
        return copy.deepcopy(snap) if snap is not None else None

    async def version(self, thread_id: str) -> int:
        snap = self._threads.get(thread_id)
        return snap["version"] if snap else 0

    async def save_turn(
        self,
        thread_id: str,
        tree_meta: dict,
        nodes: list[dict],
        stickers: list[dict],
        *,
        expected_version: int,
    ) -> None:
        # No await inside: on one event loop this runs as one step.
        old = self._threads.get(thread_id)
        stored = old["version"] if old else 0
        if stored != expected_version:
            raise StoreConflict(
                f"thread {thread_id!r}: stored version {stored} != "
                f"expected {expected_version}"
            )
        snap = copy.deepcopy(old) if old else snapshot(
            thread_id, {"version": 0, "seq": 0, "active_root_id": None}, [], [])
        by_id = {n["message_id"]: n for n in snap["nodes"]}
        for n in nodes:
            if n["message_id"] in by_id:
                raise ValueError(f"message id already stored: {n['message_id']!r}")
            node = {**copy.deepcopy(n), "child_message_ids": []}
            snap["nodes"].append(node)
            by_id[node["message_id"]] = node
            parent = by_id.get(node["parent_message_id"] or "")
            if parent is not None:
                parent["child_message_ids"].append(node["message_id"])
        snap["stickers"] = copy.deepcopy(stickers)
        snap["seq"] = tree_meta.get("seq", 0)
        snap["active_root_id"] = tree_meta.get("active_root_id")
        snap["version"] = expected_version + 1
        self._threads[thread_id] = snap

    async def list_threads(self) -> list[str]:
        return sorted(self._threads)

    async def snapshot_all(self) -> dict:
        return {"schema": 1,
                "trees": [copy.deepcopy(self._threads[t]) for t in sorted(self._threads)]}

    async def global_version(self) -> int:
        return sum(s["version"] for s in self._threads.values())

    async def aclose(self) -> None:
        pass
