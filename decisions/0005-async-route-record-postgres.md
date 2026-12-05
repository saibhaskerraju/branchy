# ADR 0005: Async route/record API and Postgres store

- Status: Proposed
- Scope: `src/branchy/chat.py`, `src/branchy/core.py`, `src/branchy/turn.py`,
  `src/branchy/stores/`, `src/branchy/llm.py`, `src/branchy/tree.py`,
  `src/branchy/display.py`, `src/branchy/__init__.py`, `src/branchy/router/`,
  `src/branchy/viewer/`, `eval/`
- Related: amends [ADR 0001](0001-message-tree-and-placement.md) (vocabulary;
  explicit placement through `route()`); keeps
  [ADR 0004](0004-llm-review-of-tentative-decisions.md) unchanged. The full
  design is in
  [`docs/designs/0005-async-route-record-postgres.md`](../docs/designs/0005-async-route-record-postgres.md).

## Context

branchy 0.4.0 routes, replies and saves in one synchronous call,
`add_message`. That design fails three intended uses:

- **Agent SDKs** (LangGraph, the OpenAI Agents SDK) need the routed history
  *before* their own model runs.
  - Today they can only get it through private methods, or lose the routing
    record by placing the turn with `reply_to=`.
  - SDKs retry steps, and branchy cannot tell that a turn is already stored.
  - The gap between routing and saving becomes a whole agent run. Today's
    conflict handling routes the message again, so the stored placement may
    not match the history the model saw.
- **Async servers** (FastAPI) block on SQLite and on the up-to-10 s LiteLLM
  check.
- **Autoscaled deployments** cannot share a SQLite file across instances.

## Decision

1. **The API is async only** (0.5.0, breaking).
   - `BranchingChat` methods are coroutines.
   - The sync API, the `sqlite3` store, the WSGI viewer and the threaded
     viewer server are removed.
   - A sync program wraps its whole session in one `asyncio.run(main())`.
   - A chat object is bound to one event loop.
2. **The API is split into `route()` and `record()`.**
   - `route(prompt, thread_id=..., message_id=...)` returns a `Turn` with the
     routed history, and writes nothing.
   - The `Turn` can be serialised. It is trusted server-side state, so it must
     not go through clients.
   - `record(turn, final_answer)` saves the turn with its full routing record,
     and returns the `Turn` as stored.
   - `add_message` is `route`, then a reply, then `record`.
3. **Retries use the caller's `message_id`.** It becomes the user node's id on
   the existing `(tree_id, message_id)` primary key.
   - Once a turn is recorded, `route()` and `record()` with the same id return
     the stored turn and write nothing. The first recorded answer wins.
   - Ids must match `^[A-Za-z0-9._:-]{1,128}$`.
   - Ids are unique within a thread. The viewer looks nodes up per thread.
4. **Conflicts are re-applied, never re-routed.** On a version conflict,
   `record()` reloads and keeps the target the history came from.
   - It recomputes only the action (for example `CONTINUE` → `FORK`).
   - It marks the turn `stale` and sets `reclassified_from`.
   - It makes up to 5 attempts.
5. **No conversation state in memory. The store's version check is the only
   concurrency control.**
   - Every call loads the thread and works on a private copy.
   - There is no tree cache and there are no locks.
   - The only memory kept across calls is a bounded memo of per-message
     features (default 10,000 messages). Losing it never changes a result.
   - Step 1 of the design measures the per-call cost. A copy-on-write cache is
     added later if that cost exceeds 50 ms of CPU at 500 messages.
6. **CPU work runs in the executor.** Store I/O and the LiteLLM call are
   awaited. Every call into the I/O-free `core.py` (parsing, routing,
   re-applying) runs through `loop.run_in_executor`.
7. **Stores.**
   - There is one async `TreeStore` protocol, internal to branchy. Its
     `load()` is a single consistent read.
   - Implementations:
     - `SQLiteStore`, the default, on aiosqlite, with one write connection and
       one read connection;
     - an optional `PostgresStore` (psycopg 3, `branchy-chat[postgres]`,
       0.6.0).

   > **Amendment (before release).** SQLite and Postgres are the only
   > databases, and the user does not configure the store beyond one option:
   > `BranchingChat(postgres_url=None)`.
   > - **SQLite.** With no URL, branchy keeps SQLite in
   >   `.branchy/branchy.sqlite3` under the working directory, and logs the
   >   path. There is no path option.
   > - **Postgres.** With a URL, `PostgresStore` always creates its own schema
   >   and tables. There is no `create_schema=False`, no `--create-schema`
   >   command and no pool argument.
   > - **Removed:** `MemoryStore`, `store=None`, `store=<path>` and passing
   >   your own store object. `SQLiteStore`, `PostgresStore`, `TreeStore` and
   >   `open_store` are not public API.
   >
   > The trade-off is that every chat writes to disk, so a read-only
   > filesystem or a "never persist" app is no longer supported, in exchange
   > for one storage path in development and production. The viewer command
   > keeps `--store` (a file or a URL), because it runs outside the app.
   - The schema is unchanged, so no migration is needed.
   - Schema version 1 is recorded in `PRAGMA user_version` on SQLite and in a
     `meta` table on Postgres.
8. **Vocabulary.**
   - `thread_id` is the whole conversation. It was called `tree_id`.
   - `RoutingDecision.topic_id` and `topics` name a topic inside it. They were
     called `thread_id` and `threads`. Stored 0.4.0 records still load.
   - Internal names (`ThreadRouter`, `ThreadScore`, `RouterState`) are not
     renamed in these releases.
   - Where ADRs 0001–0004 say "thread" for a branch, read "topic".
9. **Routing is unchanged.** Rules decide every placement. The LiteLLM check
   still runs only on TENTATIVE placements, with no switch (ADR 0004).

## Consequences

- **Upgrading from 0.4.0 needs code changes.** Calls are awaited,
  `tree_id=` becomes `thread_id=`, and the reply is read from `turn.answer`.
  The CHANGELOG lists every changed and removed name. Database files open
  unchanged.
- **SDK integration.** branchy can sit inside any SDK's loop without
  importing it. Its history is routed before the model runs, and retries are
  harmless once a turn is recorded.
- **Overlapping turns.** Turns on one thread that overlap are recorded, not
  ordered. The later one is marked `stale`.
- **Costs that grow with conversation size.** Every call loads and parses the
  whole thread, and every save rewrites that thread's sticker rows.
- **Dependencies.** `aiosqlite` is required. psycopg is needed only with the
  `[postgres]` extra.
- **Shared deployments.** Several instances can share one Postgres database.
- **Viewer.** The viewer has no authentication, and it escapes every id and
  text it shows. On Postgres it requires a thread filter, both embedded and on
  the CLI.
