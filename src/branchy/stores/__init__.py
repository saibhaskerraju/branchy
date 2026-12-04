"""The two stores branchy uses (design 0005, §8): SQLiteStore, and
PostgresStore with branchy-chat[postgres]. BranchingChat picks one from
postgres_url; these classes are internal. PostgresStore is imported on first
use, so psycopg is needed only with the extra."""

from .base import StoreConflict, TreeStore, open_store
from .sqlite import SQLiteStore

__all__ = ["PostgresStore", "SQLiteStore", "StoreConflict", "TreeStore", "open_store"]


def __getattr__(name: str):
    if name == "PostgresStore":
        from .postgres import PostgresStore

        return PostgresStore
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
