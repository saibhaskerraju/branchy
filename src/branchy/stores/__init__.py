"""Async stores for threads (design 0005, §8). PostgresStore is imported on
first use, so psycopg is needed only with branchy-chat[postgres]."""

from .base import StoreConflict, TreeStore, open_store
from .memory import MemoryStore
from .sqlite import SQLiteStore

__all__ = ["MemoryStore", "PostgresStore", "SQLiteStore", "StoreConflict",
           "TreeStore", "open_store"]


def __getattr__(name: str):
    if name == "PostgresStore":
        from .postgres import PostgresStore

        return PostgresStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
