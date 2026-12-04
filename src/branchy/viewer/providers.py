"""The viewer's data sources over a TreeStore, optionally limited to some
threads (design 0005, §12). Used by BranchingChat and the viewer CLI."""

from __future__ import annotations

from typing import Optional


def store_providers(store, threads: Optional[list[str]], *, hint: str):
    """(snapshot, version, load_thread) async callables over store, limited
    to threads when given. A shared database (requires_thread_filter, e.g.
    PostgresStore) needs a filter, so the viewer never loads every
    conversation every few seconds; without one this raises ValueError,
    ending with hint (how to give a filter)."""
    if threads is None and getattr(store, "requires_thread_filter", False):
        raise ValueError(
            f"the viewer on {type(store).__name__} needs a thread filter: {hint}")
    if threads is None:
        return store.snapshot_all, store.global_version, store.load
    allowed = set(threads)

    async def snapshot() -> dict:
        snaps = [await store.load(t) for t in threads]
        return {"schema": 1, "trees": [s for s in snaps if s is not None]}

    async def version() -> int:
        # only the listed threads, so unrelated writes do not refresh the page
        return sum([await store.version(t) for t in threads])

    async def load_thread(thread_id: str) -> Optional[dict]:
        return await store.load(thread_id) if thread_id in allowed else None

    return snapshot, version, load_thread
