"""The async TreeStore protocol (design 0005, §8)."""

from __future__ import annotations

from typing import Optional, Protocol, runtime_checkable


class StoreConflict(RuntimeError):
    """The stored thread version differs from what the caller expected."""


@runtime_checkable
class TreeStore(Protocol):
    """Where threads are kept. Every method is a coroutine.

    - load() is one consistent read: it never mixes two versions. Its
      snapshot carries both "tree_id" and "thread_id", with the same value.
    - save_turn() is atomic, and raises StoreConflict when the stored version
      is not expected_version. A saved turn raises the version by 1.
    """

    async def load(self, thread_id: str) -> Optional[dict]: ...
    async def version(self, thread_id: str) -> int: ...
    async def save_turn(
        self,
        thread_id: str,
        tree_meta: dict,
        nodes: list[dict],
        stickers: list[dict],
        *,
        expected_version: int,
    ) -> None: ...
    async def list_threads(self) -> list[str]: ...
    async def snapshot_all(self) -> dict: ...
    async def global_version(self) -> int: ...
    async def fingerprint(self, thread_ids: Optional[list[str]] = None) -> str: ...
    async def aclose(self) -> None: ...


def snapshot(thread_id: str, meta: dict, nodes: list[dict],
             stickers: list[dict]) -> dict:
    """The snapshot dict every store's load() returns."""
    return {
        "schema": 1,
        "tree_id": thread_id,
        "thread_id": thread_id,
        "version": meta["version"],
        "seq": meta["seq"],
        "active_root_id": meta["active_root_id"],
        "nodes": nodes,
        "stickers": stickers,
    }


def open_store(url: str) -> TreeStore:
    """The store for a URL or path, unopened (no I/O):

    - a plain path, or sqlite:///path, gives SQLiteStore;
    - postgresql:// or postgres:// gives PostgresStore (branchy-chat[postgres]).
    """
    text = str(url)
    if text.startswith(("postgresql://", "postgres://")):
        from .postgres import PostgresStore

        return PostgresStore(text)
    if text.startswith("sqlite:///"):
        text = text[len("sqlite:///"):]
    elif "://" in text:
        raise ValueError(f"unsupported store URL: {text!r} "
                         "(use a path, sqlite:///path or postgresql://...)")
    from .sqlite import SQLiteStore

    return SQLiteStore(text)
