"""External viewer, read only:

    python -m branchy.viewer --store PATH_OR_URL [--thread ID ...]
                             [--host H] [--port P] [--refresh S]

Serves the standalone viewer over a store the app writes elsewhere: a SQLite
file (for example on a mounted volume while the app runs in Docker) or a
Postgres database. The store comes from --store, then --db (an alias), then
the BRANCHY_STORE environment variable, then the app's default SQLite file,
.branchy/branchy.sqlite3 in the current directory. --thread (repeatable)
limits the viewer to those threads; it is required for postgresql:// URLs
(design 0005, §12).
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from ..stores import open_store
from ..turn import check_id
from .providers import store_providers
from .server import TreeViewer

ENV_VAR = "BRANCHY_STORE"
# where BranchingChat keeps SQLite, relative to the directory it runs in
DEFAULT_SQLITE = Path(".branchy") / "branchy.sqlite3"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m branchy.viewer",
        description="Read-only viewer over a branchy store.")
    parser.add_argument("--store", help="SQLite path, sqlite:///path or "
                        f"postgresql:// URL (default: ${ENV_VAR}, then "
                        f"{DEFAULT_SQLITE} here)")
    parser.add_argument("--db", help="alias of --store")
    parser.add_argument("--thread", action="append", dest="threads", metavar="ID",
                        help="show only this thread (repeatable; required for Postgres)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--refresh", type=int, default=2)
    return parser


def resolve_store(args: argparse.Namespace, environ=os.environ) -> Optional[str]:
    """--store, then --db, then BRANCHY_STORE, then the default SQLite file
    in the current directory if it exists; None otherwise."""
    target = args.store or args.db or environ.get(ENV_VAR)
    if target:
        return target
    return str(DEFAULT_SQLITE) if DEFAULT_SQLITE.is_file() else None


def redact(target: str) -> str:
    """target without a password, for printing."""
    if "://" not in target:
        return target
    parts = urlsplit(target)
    if parts.password is None:
        return target
    host = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit(parts._replace(netloc=f"{parts.username}:***@{host}"))


def prepare(argv: Optional[list[str]] = None, environ=os.environ):
    """Parse argv and open the store: (args, store, target, providers).
    Usage errors exit with status 2, as argparse does."""
    parser = build_parser()
    args = parser.parse_args(argv)
    target = resolve_store(args, environ)
    if target is None:
        parser.error(f"no store given and no {DEFAULT_SQLITE} here: pass "
                     f"--store PATH_OR_URL or set {ENV_VAR}")
    try:
        threads = (None if args.threads is None
                   else [check_id(t, "thread_id") for t in args.threads])
        store = open_store(target)
    except (ValueError, ImportError) as exc:
        parser.error(str(exc))
    try:
        providers = store_providers(store, threads, hint="pass --thread ID")
    except ValueError as exc:
        parser.error(str(exc))  # no connection was opened yet
    return args, store, target, providers


async def main(args: argparse.Namespace, store, target: str, providers) -> None:
    snapshot, version, load_thread = providers
    viewer = TreeViewer(snapshot, host=args.host, port=args.port,
                        refresh_seconds=args.refresh,
                        version_provider=version, thread_provider=load_thread)
    try:
        await viewer.start()
        if viewer.url is None:
            return
        print(f"branchy viewer: {viewer.url} (store: {redact(target)}); Ctrl+C to stop")
        await viewer.serve_forever()
    finally:
        await viewer.stop()
        await store.aclose()


def cli(argv: Optional[list[str]] = None) -> None:
    prepared = prepare(argv)
    try:
        asyncio.run(main(*prepared))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
