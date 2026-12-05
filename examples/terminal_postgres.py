"""Scratch terminal for trying branchy on Postgres.  python examples/terminal_postgres.py
Commands: /tree  /why  /store  /quit

Same as terminal.py, but conversations are stored in Postgres instead of
SQLite, so several processes can share one thread.

Run it inside the dev container. compose.yml starts the `postgres` service
with it, and the script's default URL points at that service:
    postgresql://branchy:branchy@postgres:5432/branchy_test
The service is reachable only inside the compose network, not from the host.
`uv sync` in the dev container already installs the [postgres] extra.

Reads the model from the environment (set in .env.local):
LLM_MODEL, LLM_API_KEY, LLM_API_BASE (optional). BRANCHY_STORE overrides the
Postgres URL, BRANCHY_THREAD the thread (default "postgres-demo"), and
BRANCHY_VIEWER_PORT the viewer port (default 8787)."""

import asyncio
import json
import os
import sys

from branchy import BranchingChat

# the compose service, as seen from inside the compose network
DEFAULT_DSN = "postgresql://branchy:branchy@postgres:5432/branchy_test"


async def main() -> None:
    dsn = os.environ.get("BRANCHY_STORE") or DEFAULT_DSN
    if not dsn.startswith(("postgresql://", "postgres://")):
        raise SystemExit(f"BRANCHY_STORE must be a postgresql:// URL, got {dsn!r}")
    thread_id = os.environ.get("BRANCHY_THREAD") or "postgres-demo"
    # credentials never printed back
    print(f"store: postgres   thread: {thread_id}")

    async with BranchingChat(
        model=os.environ["LLM_MODEL"],
        api_key=os.environ["LLM_API_KEY"],
        api_base=os.environ.get("LLM_API_BASE") or None,
        postgres_url=dsn,          # Postgres instead of .branchy/branchy.sqlite3
        thread_id=thread_id,       # the thread this terminal talks in
        viewer=True,               # HTML viewer on/off
        # on Postgres the viewer must be told which threads to show: it does
        # not list them the way the SQLite store does
        viewer_threads=[thread_id],
        viewer_port=int(os.environ.get("BRANCHY_VIEWER_PORT") or 8787),
    ) as chat:
        turn = None
        while True:
            # read input in a thread, so the viewer keeps serving meanwhile
            line = (await asyncio.to_thread(input, "> ")).strip()
            if line == "/quit":
                break
            if line == "/tree":
                print(await chat.show_tree())
            elif line == "/store":
                print(f"postgres, thread {thread_id}; "
                      "run another copy of this script to share it")
            elif line == "/why":
                print(await chat.explain(turn) if turn else "no routing yet")
            elif line:
                turn = await chat.add_message(line)
                print(turn.answer)
                # the history the model got: the routed branch, oldest first
                print(json.dumps(turn.history, indent=2, ensure_ascii=False))
                print("  ", await chat.describe(turn))


if __name__ == "__main__":
    if sys.platform == "win32":
        # psycopg's async mode cannot use the ProactorEventLoop, which is
        # asyncio's default on Windows, so run on a SelectorEventLoop:
        # https://www.psycopg.org/psycopg3/docs/advanced/async.html
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
