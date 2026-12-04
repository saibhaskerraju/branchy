"""External viewer: python -m branchy.viewer --db PATH [--host H] [--port P] [--refresh S]

Serves the standalone viewer over a SQLite file, read only: useful for viewing
a database on a mounted volume while the app runs elsewhere (e.g. in Docker).
"""

from __future__ import annotations

import argparse
import asyncio

from ..stores import SQLiteStore
from .server import TreeViewer


async def main(args: argparse.Namespace) -> None:
    store = SQLiteStore(args.db)
    viewer = TreeViewer(store.snapshot_all, host=args.host, port=args.port,
                        refresh_seconds=args.refresh,
                        version_provider=store.global_version,
                        thread_provider=store.load)
    try:
        await viewer.start()
        if viewer.url is None:
            return
        print(f"branchy viewer: {viewer.url} (db: {args.db}); Ctrl+C to stop")
        await viewer.serve_forever()
    finally:
        await viewer.stop()
        await store.aclose()


def cli() -> None:
    parser = argparse.ArgumentParser(prog="python -m branchy.viewer")
    parser.add_argument("--db", required=True, help="path to the branchy SQLite file")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--refresh", type=int, default=2)
    args = parser.parse_args()
    try:
        asyncio.run(main(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    cli()
