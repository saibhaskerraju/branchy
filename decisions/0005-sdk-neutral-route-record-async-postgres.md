# ADR 0005: SDK-neutral route/record API, async API and Postgres store

- Status: Proposed
- Author: Bhasker Raju
- Date: 2026-12-03
- Scope: `src/branchy/chat.py`, `src/branchy/aio.py` (new), `src/branchy/core.py` (new),
  `src/branchy/turn.py` (new), `src/branchy/stores/` (new), `src/branchy/store.py`,
  `src/branchy/router/`, `src/branchy/llm.py`, `src/branchy/tree.py`, `src/branchy/viewer/`
- Related: amends [ADR 0001](0001-message-tree-and-placement.md) (explicit
  placement, naming); keeps [ADR 0004](0004-llm-review-of-tentative-decisions.md)
  unchanged (LLM check only on TENTATIVE, no switch); brainstorm input in
  [`concepts_brief.md`](../concepts_brief.md)
--------------------------------------------------------------------------------

## Overview

branchy (`branchy-chat`, version 0.4.0) stores a chat as a tree of messages.
Before each reply it decides which branch a new user message belongs to, and
sends the model only that branch's history. Today a single call,
`BranchingChat.add_message` (`src/branchy/chat.py`), does three jobs together:
it routes the message, writes a reply with branchy's own LiteLLM model, and
saves both.

This design opens branchy to any agent SDK (LangGraph, the OpenAI Agents SDK,
the Anthropic SDK, a hand-written loop) without branchy importing any of them.
It covers three releases:

*   **0.5.0:** a public route/record API. The caller asks branchy for the
    routed history, runs its own model and tools, and then hands branchy the
    final answer to save.
*   **0.6.0:** an async version of the same API, for async web servers such as
    FastAPI.
*   **0.7.0:** an optional Postgres store, so several server instances (for
    example under autoscaling) share one conversation store. SQLite remains
    the default.

Routing itself does not change. Rules decide every placement. The LiteLLM
check runs only on placements the rules mark TENTATIVE, as ADR 0004 specifies,
and there is no switch to turn it on or off.

## The Problem

**1. An SDK cannot get the routed history before it has a reply.** An agent
SDK needs the history first, then runs its model and tools, then knows the
final answer. branchy offers no public call in that order:

*   `add_message(prompt)` writes the reply itself through LiteLLM. The SDK's
    model, tools and agent loop are bypassed.
*   `add_message(prompt, assistant_message=answer)` stores a reply the caller
    already has. It routes only at save time, after the SDK has already sent
    some history to its model, and that routing may not match what was sent.
*   Placing the turn with `reply_to=` records it as `decided_by="explicit"`,
    and the routing scores, checks and LLM review are lost. The viewer and
    `explain()` then show nothing useful for that turn.
*   Getting the history before the reply needs the private methods `_sync()`
    and `_route()`.

**2. Agent SDKs retry, and branchy would store a turn twice.** An SDK may
re-run a step after a timeout, a crash or a resume. branchy has no way to tell
that a turn was already stored, so a retried save adds a second copy. Later
messages may then be routed under either copy.

**3. The gap between routing and saving becomes long.** Today a turn is routed
and saved within milliseconds. With an SDK in the middle, the gap is the whole
agent run, from seconds to minutes. Another process can write to the same
conversation during that time. Today's conflict handling routes the message
again, which would store a decision that does not match the history the model
actually saw.

**4. A web server process blocks while branchy works.** Routing, SQLite access
and the LiteLLM check are all synchronous. Async servers such as FastAPI share
one event loop across requests. A blocking call holds up every other request
in that process for its full duration, up to about 1 s when the LiteLLM check
runs.

**5. Several server instances cannot share a SQLite file.** Under autoscaling
each instance runs in its own container with its own disk. Each instance would
keep its own `branchy.sqlite3`, and the load balancer sends one user's
messages to different instances. One conversation then ends up split across
several files, and each instance routes against an incomplete tree. Putting
the SQLite file on a network filesystem is not a fix: SQLite's locking is
unreliable there and can corrupt the database.

**The proposed solution**, in one line per problem:

1.  Split `add_message` into `route()` and `record()`, with a serialisable
    `Turn` passed between them.
2.  Let the caller supply the user message id. Recording the same id twice
    stores it once.
3.  On a conflict, keep the chosen target, recompute only the action label,
    and retry. Never route again.
4.  Add `AsyncBranchingChat` with the same methods, awaited.
5.  Add an optional `PostgresStore`, installed with `branchy-chat[postgres]`.

## Goals

*   **G1. Route before the reply.** A caller can get the routed history for a
    prompt without branchy calling any model for a reply, and without using
    private methods.
*   **G2. Full routing record for SDK turns.** A turn saved through `record()`
    keeps its routing decision: action, scores, checks and LLM review, with
    `decided_by` set to `"rules"` or `"llm"`, never `"explicit"` unless the
    caller placed it explicitly.
*   **G3. Retries are harmless.** Calling `route()` or `record()` again with
    the same message id returns the stored result. It does not add a second
    turn and does not route again.
*   **G4. The stored decision matches what the model saw.** A conflict at save
    time never changes the parent the history was built from. The stored
    action label is correct for the tree as saved.
*   **G5. No unsaved state in memory.** After any failed save, the in-memory
    tree matches the store. (Done for `add_message` in commit `0e43b7f`;
    `record()` must keep this.)
*   **G6. Existing code keeps working.** `add_message`, its arguments, the
    viewer and existing SQLite files from 0.4.0 work unchanged in 0.5.0. Any
    change in visible behaviour is listed in the CHANGELOG.
*   **G7. Async without blocking.** `AsyncBranchingChat` exposes the same
    methods as `BranchingChat`, awaited. No call blocks the event loop for
    store access, routing CPU work or the LiteLLM check.
*   **G8. Shared store for several instances.** With `PostgresStore`, any
    number of processes on any number of machines can route and record turns
    for the same conversation, and each sees every turn the others saved.
*   **G9. SQLite stays the default.** `pip install branchy-chat` with no
    extras still works offline for routing, with no database server.
*   **G10. Routing accuracy does not drop.** The rules-only results from
    `eval/run.py` on the bundled test sets are identical before and after the
    refactor.

## Non-Goals

*   **No SDK-specific code in the package.** No LangGraph, OpenAI or other
    module, middleware or optional extra. SDK use is shown in README examples
    only.
*   **No storage of tool calls, intermediate model messages or system
    prompts.** branchy stores the user prompt and the final answer of each
    turn, plus the routing decision.
*   **No access to an SDK's state or checkpointer.** branchy never reads or
    writes them.
*   **No change to routing.** No new routing rules, no change to thresholds,
    and no switch that turns the LLM check on or off.
*   **No caller-supplied model for the routing check.** The check keeps using
    LiteLLM. A caller-supplied completion function is a possible later
    addition.
*   **No ordering of overlapping turns on one conversation.** If two prompts
    on the same conversation are in flight at once, each is routed without
    the other. branchy records that this happened; it does not queue or block
    turns.
*   **No delete API, no non-text content, no LiteLLM as an optional extra** in
    these three releases.
*   **No authentication for the viewer.** It stays a development tool.

## Open Questions

*   **Deferred review for TENTATIVE turns**: should `route()` be able to return
    an unresolved TENTATIVE `Turn` that the caller resolves with its own model
    (`turn.resolve(letter)`)? Raised by the inventive lens; not adopted. Kept
    here so it is not re-asked; out of scope unless the author reopens it.
*   **Runner-up context for TENTATIVE turns**: should the `Turn` also expose
    the second-best branch's latest exchange, for the caller to include?
    Aimed at the 48% topic-return accuracy. Not adopted; same status.
*   **Append-only turn-log store before Postgres**: storing one row per turn
    and rebuilding derived data (stickers, active topic) on load would make
    the Postgres store a small port and give concurrency and idempotency from
    unique keys. To be decided in the Technical Plan, because it changes the
    0.7.0 schema. **Resolved by author: keep the current schema (Option A);
    Postgres copies it.**
*   **Naming**: resolved by author. `thread_id` is the whole conversation or
    session, as in LangGraph and OpenAI (today's `tree_id`). `topic_id` and
    `topics` name a topic inside it (today's `RoutingDecision.thread_id` and
    `threads`). Old names stay as deprecated aliases for one release.
*   **Async build**: resolved by author. Native async on a shared core (no
    thread wrapper around the sync class), with `aiosqlite` for async SQLite.
*   **Many conversations per process**: resolved by author. One chat object is
    created at startup and serves every conversation; `thread_id` is passed on
    each call.

## Critical User Journeys (CUJs)

### CUJ 1: Plain OpenAI SDK script uses branchy for history

*   **Given**: a script using the OpenAI Python SDK, and a `BranchingChat`
    with a LiteLLM model string for the routing check and the default SQLite
    store.
*   **When**: for each user message the script calls `route(prompt)`, sends
    `turn.messages` to its own OpenAI client, and calls
    `record(turn, answer)` with the reply.
*   **Then**: the OpenAI client received only the routed branch plus the new
    prompt. The stored turn has `decided_by` of `"rules"` or `"llm"` with its
    full scores. `explain()` and the viewer show why it was placed there.
    branchy made no reply call, and called LiteLLM only if the placement was
    TENTATIVE.

### CUJ 2: Agent SDK retries a step

*   **Given**: an agent built on an SDK that retries a step after a timeout,
    using the SDK's own id for the user message.
*   **When**: the first attempt called `route()` and `record()`, but the SDK
    did not see the result and runs the step again with the same message id.
*   **Then**: the second `route()` returns the stored decision and history
    without routing again. The second `record()` returns the stored message id
    and writes nothing. The tree contains the turn once.

### CUJ 3: A conflicting write during a long agent run

*   **Given**: two processes share one store. Process A has called `route()`
    and its agent run takes 40 seconds.
*   **When**: process B saves a turn under the same parent during that time,
    and then process A calls `record()`.
*   **Then**: A's turn is saved under the parent its history came from. Its
    action label is recomputed for the tree as saved (a `CONTINUE` becomes a
    `FORK` if B's turn took that place), the original label is kept, and the
    turn is marked stale because its starting version was out of date.
    Nothing is routed again.

### CUJ 4: Existing 0.4.0 user upgrades

*   **Given**: an application on 0.4.0 calling `add_message` with an existing
    `.branchy/branchy.sqlite3`.
*   **When**: it upgrades to 0.5.0 and changes no code.
*   **Then**: it starts, loads the existing tree and routes as before. Replies
    are written as before. Any behaviour difference (the conflict policy) is
    listed in the CHANGELOG.

### CUJ 5: Async FastAPI endpoint

*   **Given**: a FastAPI app with `async def` endpoints and an
    `AsyncBranchingChat`.
*   **When**: many requests arrive at once, some of which trigger the LiteLLM
    routing check.
*   **Then**: other requests keep being served while one waits on the store,
    routing or the check. Results match those of `BranchingChat`.

### CUJ 6: Autoscaled deployment on Postgres

*   **Given**: a FastAPI app running as three instances behind a load
    balancer, all configured with the same `PostgresStore` connection string.
*   **When**: one user's consecutive messages are served by different
    instances.
*   **Then**: every instance routes against the full conversation, including
    turns saved by the other instances. No turn is lost or duplicated, and a
    developer can open the same database in the viewer to see the whole
    conversation.

## Technical Plan (Architecture)

### 1. Vocabulary

| Thing | New public name | Old public name (deprecated alias for one release) | Stored as |
|---|---|---|---|
| A whole conversation or session | `thread_id` | `tree_id` | column `tree_id` (unchanged) |
| A topic inside a conversation (the id of its first user message) | `topic_id` | `RoutingDecision.thread_id` | key in the stored routing JSON |
| The scored topics of one decision | `topics` | `RoutingDecision.threads` | key in the stored routing JSON |

Database column names are internal and do not change, so no migration is
needed. Routing records written by 0.4.0 still load: `RoutingDecision`
accepts both the old and new keys when it reads stored data, and writes only
the new keys. Reading `decision.thread_id` or `decision.threads`, or passing
`tree_id=`, works for one release and logs a `DeprecationWarning`.

The local variable `topic_ids` in `ConversationTree.refresh_stickers`
(`tree.py:130`) already matches the new vocabulary and stays as it is. This
replaces the earlier plan to rename it.

### 2. Components and where they live

```text
            your app (FastAPI, LangGraph node, OpenAI loop, script)
                 |  route(prompt, thread_id=..., message_id=...) -> Turn
                 |  record(turn, final_answer) -> message_id
                 v
   +--------------------------+        +------------------------------+
   | BranchingChat (sync)     |        | AsyncBranchingChat (async)   |
   | branchy/chat.py          |        | branchy/aio.py               |
   +------------+-------------+        +---------------+--------------+
                |  both call the same I/O-free steps   |
                v                                      v
   +--------------------------------------------------------------+
   | branchy/core.py   pure steps, no I/O, no threads, no asyncio  |
   |   plan_route(tree, prompt, ...) -> RoutingDecision (rules)    |
   |   replay(tree, message_id, prompt) -> Turn | None            |
   |   build_turn(tree, decision, ...) -> Turn                    |
   |   reapply(tree, turn) -> RoutingDecision (action recomputed)  |
   +------+------------------------+------------------------------+
          |                        |
          v                        v
   ThreadRouter (rules)     RoutingJudge: prepare() -> ReviewRequest | None
   branchy/router/          (I/O-free)     conclude(request, answer|error)
                                           review()  = sync: prepare + complete + conclude
                                           areview() = async: prepare + await acomplete + conclude
          |
          v
   stores: TreeStore (sync protocol)        AsyncTreeStore (async protocol)
           SQLiteStore      (sqlite3)       AsyncSQLiteStore   (aiosqlite)
           PostgresStore    (psycopg 3)     AsyncPostgresStore (psycopg 3 async)
```

*   **`branchy/core.py` (new)** holds every step that decides something. The
    sync and async classes only differ in how they load, save and call
    LiteLLM. A behaviour change is made once, in `core.py`.
*   **`RoutingJudge` is split** into `prepare()`, which builds the check's
    prompt and options and returns `None` for FIRM decisions, and
    `conclude()`, which parses the answer, applies it, and records latency or
    the error. The existing `review()` becomes `prepare` + `complete` +
    `conclude`, so the sync behaviour is identical. A new `areview()` awaits an
    async completion function in the middle.
*   **`LiteLLMClient` gains `acomplete()` and `areply()`**, using
    `litellm.acompletion`, with the same 10 s timeout for the check.
*   **Store protocols.** `TreeStore` (PEP 544 `Protocol`, sync) is unchanged
    apart from the parameter name `thread_id` (positional, so existing stores
    still fit). `AsyncTreeStore` is a new `Protocol` with the same methods as
    coroutines, plus `aclose()`. Neither protocol gains new methods, so
    third-party stores keep working.
*   **Store modules** move into a package, `branchy/stores/`: `base.py`
    (protocols, `StoreConflict`, `open_store`), `sqlite.py`, `sqlite_async.py`
    and `postgres.py`. `branchy/store.py` stays as a re-export, so
    `from branchy.store import SQLiteStore` keeps working.

### 3. The `Turn` value

`Turn` is a pydantic model (`branchy/turn.py`). It holds no reference to a
chat object, store or tree, so it can be serialised (`turn.model_dump()`),
passed to another process, and recorded there.

| Field | Meaning |
|---|---|
| `thread_id` | the conversation |
| `message_id` | the user message id; caller-supplied or generated (uuid4) |
| `prompt` | the user message text |
| `decision` | the `RoutingDecision`, after the LLM check if it ran |
| `base_version` | the conversation's stored version when it was routed |
| `history` | the routed branch as `[{"role": "user" \| "assistant", "content": str}]`, oldest first, without the prompt |
| `messages` | `history` plus `{"role": "user", "content": prompt}` |
| `replayed` | `True` if this turn was already stored and `route()` returned the stored result |

There is no system message in `history` or `messages`; the caller adds its
own. Tool calls and tool results from the caller's run are never part of a
`Turn` and are never stored.

### 4. `route(prompt, *, thread_id=None, message_id=None, reply_to=None, new_topic=False) -> Turn`

1.  Resolve `thread_id` (argument, else the constructor's default). Take that
    conversation's in-process lock.
2.  Get the tree: from the cache if its version equals the store's version
    (one `SELECT version`), otherwise load it from the store and replace the
    cached copy.
3.  **Replay check.** If `message_id` is given and the tree already holds a
    user message with that id:
    *   same prompt → return a `Turn` built from the stored routing record and
        the stored parent, with `replayed=True`. Nothing is routed again and
        the LLM check is not called again;
    *   different prompt → raise `ValueError` naming the id.
4.  Run the rules (`ThreadRouter.route`). In the async class this CPU-bound
    step runs in the default executor (`loop.run_in_executor`), per PEP 3156.
5.  Run the LLM check only if `RoutingJudge.prepare()` returns a request,
    which happens only for TENTATIVE decisions, as ADR 0004 says. The sync
    class calls LiteLLM; the async class awaits `litellm.acompletion`. A
    timeout or error keeps the rules' placement and is stored in
    `decision.llm.error`, as today.
6.  Build the `Turn` with `base_version` = the tree's current version. Release
    the lock. **Nothing is written.**

### 5. `record(turn, final_answer) -> message_id`

1.  Take the conversation's in-process lock and refresh the tree from the
    store if its version moved.
2.  **Duplicate check.** If the tree already holds `turn.message_id`: same
    prompt → return the id and write nothing; different prompt → raise
    `ValueError`.
3.  **Re-apply.** If the tree's version differs from `turn.base_version`, the
    turn is stale. The target is kept. `core.reapply()` recomputes `action`
    and `topic_id` with `ThreadRouter._classify` on the current tree. If the
    action changed (for example `CONTINUE` → `FORK`), the old one is kept in
    `reclassified_from`.
4.  Write the turn into the decision's stored record: `base_version`,
    `saved_version` and `stale`. Apply it to the in-memory tree with the
    caller's `message_id` for the user node, then save with the version check.
5.  **On `StoreConflict`:** reload and repeat from step 2, up to 5 attempts.
    Nothing is routed again. After 5 conflicts, raise `StoreConflict` with a
    message saying the turn was not saved and that calling `record()` again
    with the same `Turn` is safe.
6.  **On any failure:** reload the stored tree before raising, so no unsaved
    turn stays in memory (goal G5, extending commit `0e43b7f`).
7.  If two processes record the same `message_id` at the same time, the
    second one fails the version check, reloads, finds the id in step 2 and
    returns it. If a store reports a primary-key violation instead, `record()`
    treats it the same way.

`add_message(prompt, assistant_message=None, *, thread_id=None, message_id=None, reply_to=None, new_topic=False)`
becomes `route()`, then the LiteLLM reply if no `assistant_message` was given,
then `record()`. **Behaviour change:** after a conflict, `add_message` now
re-applies the decision instead of routing again. The CHANGELOG and ADR 0005
say so.

### 6. New fields on `RoutingDecision`

All optional with defaults, so routing records from 0.4.0 still load:

*   `topic_id`, `topics`: the renamed `thread_id` and `threads`.
*   `base_version`, `saved_version`: the conversation's version when routed
    and when saved.
*   `stale`: `True` if another turn was saved between routing and saving.
*   `reclassified_from`: the action at routing time, set only when re-applying
    changed it.

The viewer shows `stale` and `reclassified_from` in the message detail
panel, and `explain()` prints them.

### 7. One chat object for many conversations

*   `BranchingChat` and `AsyncBranchingChat` are created once at application
    startup and shared. `thread_id` is passed on each call. The constructor's
    `thread_id` (formerly `tree_id`) is only the default for calls that omit it.
*   Each object keeps one router, one LiteLLM client and one store for all
    conversations.
*   Loaded trees are kept in a least-recently-used cache, size set by
    `cache_size` (default 256 conversations). An evicted tree is loaded again
    on its next use.
*   **Locks.** Each cached conversation has its own lock: `threading.Lock` in
    the sync class, `asyncio.Lock` in the async class. A lock is held only
    while a call reads or changes that conversation's in-memory tree. It is
    never held across the gap between `route()` and `record()`. Across
    processes and machines, the store's version check is what protects
    writes.
*   `last_decision` and `last_message_id` remain, documented as "the last
    call made on this object". Under concurrent use, read the `Turn` instead.

### 8. Async class (`AsyncBranchingChat`, 0.6.0)

*   It has the same method names as `BranchingChat`, as coroutines: `route`,
    `record`, `add_message`. It also has `aclose()`, plus `__aenter__` and
    `__aexit__` for `async with` (PEP 492).
*   Store I/O is awaited on an `AsyncTreeStore`.
*   The LLM check and replies are awaited through `litellm.acompletion`.
*   Rules routing runs in the event loop's default executor.
*   If a call is cancelled during the LLM check, the cancellation propagates
    to the caller (standard asyncio behaviour) and nothing is stored, because
    `route()` never writes.
*   The default store is `AsyncSQLiteStore` (`aiosqlite`) at the same default
    path as the sync class.
*   `viewer=True` is not supported on the async class. The viewer is mounted
    with `viewer_app()`, or run as a separate process.

### 9. Postgres store (0.7.0)

*   `PostgresStore` (sync) and `AsyncPostgresStore` (async), built on psycopg 3
    and `psycopg_pool`, installed with `pip install branchy-chat[postgres]`.
*   **Connection.** Each accepts either a connection string or an existing
    pool owned by the application. When branchy creates the pool, it closes
    it on `close()`/`aclose()`; when the app passes a pool, branchy never
    closes it.
*   **Tables.** The same three tables as SQLite (`trees`, `nodes`,
    `stickers`), created in their own Postgres schema, `branchy` by default
    and configurable, so they never mix with the application's tables.
*   **Version check.** In one transaction: `SELECT version ... FOR UPDATE` on
    the conversation's `trees` row (a new conversation's row is created with
    `INSERT ... ON CONFLICT DO NOTHING` first), then insert the nodes,
    rewrite the stickers and bump the version. `READ COMMITTED` isolation is
    enough because the row lock serialises writers on one conversation.
    Different conversations never block each other.
*   **Schema version.** SQLite records it with `PRAGMA user_version = 1`;
    Postgres with a one-row `branchy.meta` table. Both start at 1 for the
    current tables. A store refuses to open a database whose version is newer
    than it knows, with a message naming both versions and telling the user
    to upgrade `branchy-chat`. This is a baseline for future changes, not a
    migration.

### 10. Viewer changes

*   `python -m branchy.viewer --store <path-or-url>` accepts a SQLite path or
    a `postgresql://` URL, read through `open_store()`. `--db` stays as an
    alias.
*   The store can also come from the `BRANCHY_STORE` environment variable, so
    Postgres passwords stay out of the process list.
*   `--thread <id>` (repeatable) limits the viewer to the given conversations.
    Without it, the viewer shows every conversation in the store, as today.
    On a shared Postgres that is everyone's, so the README warns that the
    viewer has no authentication.
*   Labels in the page change from "thread" to "topic" for topics.

### 11. Logging

*   All events go to the `branchy` logger with structured fields
    (`thread_id`, `message_id`, versions, action, confidence, latency). Message
    content is never logged.
*   Events and levels:
    *   `route.decided` (DEBUG)
    *   `route.replayed` (INFO)
    *   `check.called` / `check.failed` (INFO / WARNING)
    *   `record.saved` (DEBUG)
    *   `record.duplicate` (INFO)
    *   `record.stale` (INFO)
    *   `record.reclassified` (INFO)
    *   `record.conflict_retry` (INFO)
    *   `record.gave_up` (WARNING)
    *   `store.reloaded` (DEBUG)

### 12. Release mapping

| Release | Contents |
|---|---|
| Before 0.5.0 | pytest CI workflow; conflict, replay and rules-only accuracy tests (done: the failed-save fix) |
| 0.5.0 | vocabulary change with aliases; `core.py`; `Turn`; `route()`/`record()`; re-apply conflict policy; message-id idempotency; one object for many conversations with cache and locks; new decision fields; logging; ADR 0005; README SDK section and OpenAI SDK example |
| 0.6.0 | judge split (`prepare`/`conclude`/`areview`); `LiteLLMClient.acomplete`; `AsyncTreeStore`; `AsyncSQLiteStore` (aiosqlite); `AsyncBranchingChat`; store contract tests over sync and async |
| 0.7.0 | `PostgresStore` and `AsyncPostgresStore`; `[postgres]` extra; schema-version baseline; `open_store()`; viewer `--store`, `BRANCHY_STORE`, `--thread`; Postgres CI job |

### 13. Known limits kept on purpose

*   **Every save rewrites the conversation's sticker rows, and a reload reads
    the whole tree.** Cost grows with conversation size (store Option A,
    chosen by the author). With several instances, a conversation that moved
    since the last call is reloaded in full.
*   **Overlapping turns on one conversation are recorded, not ordered.** Each
    is routed without the other; the later one is marked `stale`.
*   **The routing step is CPU work.** In the async class it occupies an
    executor thread for 10–25 ms per message.

## Alternatives Considered

### Alternative A: Ship a LangGraph integration module or middleware

*   **Pros**: LangGraph users get a ready middleware (for example a
    `wrap_model_call` hook that replaces past turns with the routed branch).
*   **Cons**: branchy would depend on LangChain's middleware API. Any change
    there would force a branchy release, and each further SDK would add
    another module to maintain.
*   **Reason for Rejection**: Rejected by author: LangGraph API changes would
    force library upgrades, and it adds complexity. The `langgraph` optional
    extra was added and then removed (commit `c3f7f84`). SDK use is shown in
    README examples instead.

### Alternative B: Replace SQLite with Postgres outright

*   **Pros**: One store to maintain; every deployment can scale to several
    instances.
*   **Cons**: Every user would need a database server, even to try the
    library in a script or notebook.
*   **Reason for Rejection**: Rejected by author: it removes the offline,
    zero-setup install (`pip install branchy-chat`). Postgres is an optional
    store instead.

### Alternative C: Document glue code over today's public API only

*   **Pros**: No library change. A caller can route with `chat.router.route()`
    plus `chat.routing_judge.review()`, then save with
    `add_message(..., reply_to=...)`.
*   **Cons**: Turns placed with `reply_to=` are saved as
    `decided_by="explicit"` and lose their scores and LLM review. Reloading
    the tree before routing needs the private `_sync()`. Every user rewrites
    the same code.
*   **Reason for Rejection**: Rejected by author: the routing explanation is
    lost for every SDK turn, and the glue depends on private methods.

### Alternative D: A rules-only switch for the LLM check

*   **Pros**: branchy could run with no model at all.
*   **Cons**: Reverses ADR 0004 ("There is no switch"). Rules alone place
    94.0% correctly on the project set against 98.5% with the check.
*   **Reason for Rejection**: Rejected by author: rules decide first and the
    LLM check runs only when the rules are unsure, with no switch. The
    zoom-out, comprehension and inventive reviewers reached the same view.

### Alternative E: Route again after a write conflict (today's behaviour)

*   **Pros**: The stored decision always reflects the latest tree.
*   **Cons**: With route/record, the model has already answered from the
    first decision's history. Routing again could store a parent the answer
    was not written for.
*   **Reason for Rejection**: Rejected by the design, codebase and
    implementation-readiness reviewers, and adopted by the author in the
    brief: keep the target, recompute only the action label.

### Alternative F: A new `external_id` column for idempotency

*   **Pros**: The caller's id is kept separately from branchy's own ids.
*   **Cons**: Needs a schema change and migration for existing databases.
*   **Reason for Rejection**: Rejected by the zoom-out reviewer and adopted by
    the author: the existing `(tree_id, message_id)` primary key gives the
    same guarantee when the caller supplies the user message id.

### Alternative G: Hold a per-conversation lock from `route()` to `record()`

*   **Pros**: No two turns on one conversation would overlap inside one
    process.
*   **Cons**: Each conversation would serve one agent run at a time, for its
    full length. The lock does nothing across processes or machines.
*   **Reason for Rejection**: Rejected by the design and inventive reviewers:
    the store's version check is the real guard, and overlap is recorded with
    `stale` instead.

### Alternative H: Publish store contract tests only; no bundled Postgres store

*   **Pros**: Less code in branchy; anyone can write a Postgres store against
    the public `TreeStore` protocol.
*   **Cons**: Autoscaled deployments, the main server use case, would have
    no supported shared store.
*   **Reason for Rejection**: Rejected by author: the target is FastAPI on a
    cloud platform with autoscaling, where instances cannot share a SQLite
    file. Recommended by the design, zoom-out and inventive reviewers before
    that use case was stated.

### Alternative I: Same tables, but stop storing derived data (store Option B)

*   **Pros**: A save inserts two rows regardless of conversation size; other
    instances can load only new rows.
*   **Cons**: Needs a schema version and a small migration; stickers are
    rebuilt on every load.
*   **Reason for Rejection**: Rejected by author in favour of keeping the
    current schema (no migration). Listed under Future Improvements.

### Alternative J: Append-only turn log (store Option C)

*   **Pros**: Unique keys replace the version check and give idempotency; the
    store protocol shrinks to `load_since` and `append`; the Postgres port is
    small.
*   **Cons**: A data migration from 0.4.0; 0.4.0 processes cannot share a
    migrated database; third-party stores must be rewritten.
*   **Reason for Rejection**: Rejected by author in favour of keeping the
    current schema. Proposed by the inventive reviewer.

### Alternative K: Async as a thread wrapper around the sync class

*   **Pros**: Least code; one code path; nothing in routing, the judge or the
    stores changes.
*   **Cons**: Every in-flight call holds a thread, for up to about 1 s during
    the LLM check; many concurrent conversations need many threads.
*   **Reason for Rejection**: Rejected by author: a proper async API is
    wanted, not a wrapper.

### Alternative L: branchy's own dedicated-thread adapter for async SQLite

*   **Pros**: No new dependency; full control over the transaction code.
*   **Cons**: branchy maintains its own thread start-up and shutdown,
    cancellation and error passing.
*   **Reason for Rejection**: Rejected by author in favour of `aiosqlite`,
    which does the same job and is widely used.

### Alternative M: One chat object per conversation, cached by the application

*   **Pros**: No change to how `BranchingChat` is created.
*   **Cons**: Every application writes its own cache keyed by conversation
    id; without one, each request reloads the tree and rebuilds the router.
*   **Reason for Rejection**: Rejected by author: one branchy object is
    created at startup and reused, with `thread_id` passed per call.

### Alternative N: Keep `thread_id` meaning a topic and document the mapping

*   **Pros**: No rename, no aliases.
*   **Cons**: `thread_id` would keep the opposite meaning from LangGraph and
    OpenAI, inviting developers to pass a conversation id where a topic id
    belongs.
*   **Reason for Rejection**: Rejected by author: `thread_id` is the session
    and `topic_id` a topic inside it.

### Alternative O: A caller-supplied completion function for the LLM check

*   **Pros**: The check could run on the caller's own model client and show
    up in its tracing.
*   **Cons**: A second way to configure the check, with its own timeout and
    error rules.
*   **Reason for Rejection**: Deferred by author: the check keeps using
    LiteLLM, which already supports any model. It can be added later without
    changing the routing rules.

### Alternative P: Deferred review (`turn.resolve`) and runner-up context

*   **Pros**: A caller without LiteLLM could resolve TENTATIVE turns itself;
    exposing the second-best branch could soften wrong routes.
*   **Cons**: A larger `Turn` API; more tokens per call; needs a new
    evaluation metric.
*   **Reason for Rejection**: Not adopted by author. Proposed by the inventive
    reviewer.

--------------------------------------------------------------------------------

## Non-Functional Requirements

*   **Security & Privacy**
    *   The viewer has no authentication. On a shared Postgres it can show
        every conversation in the store. The README states this, and `--thread`
        limits what it shows.
    *   Postgres connection strings can be read from `BRANCHY_STORE`, so
        passwords stay out of the process list. branchy never logs a
        connection string.
    *   Logs never include message content. The LLM check still sends short
        excerpts (up to 300 characters per reply) to the LiteLLM provider, as
        today.
*   **Performance & Latency**
    *   Rules routing stays at 10–25 ms of CPU per message. In the async class
        it runs in the event loop's default executor.
    *   Each call adds one `SELECT version` per conversation to detect writes
        by other instances. A conversation that moved is reloaded in full
        (store Option A).
    *   The LLM check adds about 1 s on TENTATIVE placements only (about a
        third of messages on the test sets).
    *   The tree cache holds up to `cache_size` conversations (default 256)
        per chat object.
*   **Rollout & Rollback**
    *   No database migration in any of the three releases. 0.7.0 only sets
        `PRAGMA user_version = 1` on SQLite, which 0.4.0–0.6.0 ignore, so an
        older version can still open the file.
    *   Renamed names keep working for one release as deprecated aliases. They
        are removed in a later breaking release, announced in the CHANGELOG.
    *   **Rolling back 0.5.0 → 0.4.0:** stored routing records written by
        0.5.0 use the keys `topic_id`/`topics`. The 0.4.0 viewer shows no
        topic table for those messages; routing is unaffected, because the
        router rebuilds its state from the messages, not from stored decisions.
    *   **Behaviour change:** after a conflict, `add_message` re-applies the
        decision instead of routing again. Listed in the CHANGELOG and ADR 0005.

--------------------------------------------------------------------------------

### Additional Resources

*   `concepts_brief.md`: brainstorm output and Goldfish findings.
*   `decisions/0001`–`0004`: the message tree, routing algorithm, embeddings
    and LLM check this design builds on.
*   LangChain docs, "Context engineering → Messages": `wrap_model_call` makes
    transient message changes without touching agent state. This is the
    pattern the README's LangGraph example uses.
*   PEP 492 (`async`/`await`, async context managers), PEP 544 (`Protocol`),
    PEP 3156 (asyncio executors for CPU-bound work).

### Future Improvements

*   **Stop storing derived data (store Option B):** stickers and the active
    topic rebuilt on load, saves that insert only two rows, and incremental
    loading of new rows. This becomes the main cost on autoscaled Postgres
    deployments with long conversations.
*   **Caller-supplied completion function** for the LLM check, sync and async.
*   **Delete API** for a conversation or a message.
*   **LiteLLM as an optional extra**, once a completion function exists.
*   **Deferred review (`turn.resolve`) and runner-up context** for TENTATIVE
    turns, if wrong routes prove costly in practice.

--------------------------------------------------------------------------------

## Detailed Implementation Plan

Each step lists every file it touches. Steps 0–1 come before 0.5.0;
steps 2–8 make up 0.5.0, steps 10–14 make up 0.6.0, and steps 15–19 make up
0.7.0. No step starts before the previous release's tests pass in CI.

### Target Files to Create/Modify

#### Step 0 — Test CI (before 0.5.0)

##### 0.1 `.github/workflows/tests.yml` (Create)

*   **Type / Scope**: CI workflow.
*   **Proposed Changes**: on every push and pull request, set up Python
    3.12, install with `uv sync`, run `uv run pytest`, then run
    `uv run python eval/run.py` (rules only, no network). The job fails if
    the eval's correct-placement counts differ from the committed baseline
    (step 0.3). A second job, `postgres`, is added in step 19.

##### 0.2 `tests/test_concurrency.py` (Create)

*   **Type / Scope**: Unit tests.
*   **Proposed Changes**: two `BranchingChat` objects on one SQLite file:
    *   interleaved `add_message` calls produce one consistent tree;
    *   a forced `StoreConflict` on the first save is retried and saved;
    *   the existing failed-save test stays in `test_chat_and_viewer.py`.

##### 0.3 `eval/baseline.json` (Create) and `eval/run.py` (Modify)

*   **Type / Scope**: Evaluation baseline.
*   **Proposed Changes**: `eval/run.py` gains `--check-baseline PATH`, which
    compares each bundled scenario set's correct / history-lost / TENTATIVE
    counts with the file and exits non-zero on any difference.
    `eval/baseline.json` holds today's counts (goal G10).

#### Step 1 — ADR 0005 (before 0.5.0 code)

##### 1.1 `decisions/0005-sdk-neutral-route-record-async-postgres.md` (Create)

*   **Type / Scope**: Architecture decision record.
*   **Proposed Changes**: the final text of this design, in the format of
    ADRs 0001–0004, including:
    *   the vocabulary table;
    *   the route/record API and the `Turn` fields;
    *   the conflict policy (re-apply, recompute the action, never route
        again);
    *   idempotency through the message id;
    *   one object for many conversations;
    *   the async design;
    *   the Postgres store;
    *   the behaviour change to `add_message`.

##### 1.2 `decisions/0001-message-tree-and-placement.md` (Modify)

*   **Type / Scope**: ADR status line.
*   **Proposed Changes**: add "Amended by ADR 0005" to the status. The body is
    left as written. ADR 0005 records that "thread" in 0001–0004 now reads as
    "topic".

#### Step 2 — Vocabulary change (0.5.0)

##### 2.1 `src/branchy/router/router.py` (Modify)

*   **Type / Scope**: Routing models and router.
*   **Proposed Changes**:
    *   `ThreadScore` → `TopicScore`.
    *   `RoutingDecision.thread_id` → `topic_id` and `threads` → `topics`.
        Input accepts both names (pydantic `AliasChoices`); output uses only
        the new names. Read-only properties `thread_id` and `threads` return
        the new values and emit `DeprecationWarning`.
    *   `RouterState.active_thread` → `active_topic` and `thread_leaf` →
        `topic_leaf`.
    *   `ThreadRouter` → `TopicRouter`, with `ThreadRouter` kept as an alias
        that warns on construction.
    *   Gate names such as `thread_switch_evidence` keep their stored string
        values, so stored records stay comparable.
    *   New optional fields: `base_version`, `saved_version`, `stale`,
        `reclassified_from`.

##### 2.2 `src/branchy/router/judge.py`, `src/branchy/router/text.py`, `src/branchy/router/__init__.py`, `src/branchy/display.py` (Modify)

*   **Type / Scope**: Internal naming and exports.
*   **Proposed Changes**:
    *   `judge.py`: use `topic_id` when it overrides a decision.
    *   `text.py`: rename the `thread_tokens` / `other_threads_tokens`
        parameters to `topic_tokens` / `other_topics_tokens`.
    *   `router/__init__.py`: export `TopicRouter` and `TopicScore`, and keep
        the old names exported.
    *   `display.py`: `explain()` prints "topics:" and shows `stale` and
        `reclassified_from`.

##### 2.3 `src/branchy/viewer/page.py`, `src/branchy/viewer/core.py` (Modify)

*   **Type / Scope**: Viewer.
*   **Proposed Changes**:
    *   `page.py` reads `r.topics || r.threads`, so records from both versions
        display. Labels change to "Topics" / "topic", and the detail panel
        shows `stale` and `reclassified_from`.
    *   `core.py` labels the conversation `thread_id` in the JSON it serves,
        and changes the `_NEW_CONVERSATION` text to "started a new topic".

#### Step 3 — `Turn` and core steps (0.5.0)

##### 3.1 `src/branchy/turn.py` (Create)

*   **Type / Scope**: Data model.
*   **Proposed Changes**: the pydantic `Turn` model with the fields in
    Technical Plan §3, and `to_history(tree, target)`, which builds the
    role/content list.

##### 3.2 `src/branchy/core.py` (Create)

*   **Type / Scope**: I/O-free logic shared by the sync and async classes.
*   **Proposed Changes**:
    *   `replay(tree, message_id, prompt) -> Turn | None` (Technical Plan §4
        step 3);
    *   `build_turn(tree, thread_id, message_id, prompt, decision) -> Turn`;
    *   `reapply(tree, turn, router) -> RoutingDecision`, which recomputes
        `action` and `topic_id` with `_classify` and sets `stale` and
        `reclassified_from`;
    *   `check_duplicate(tree, turn) -> str | None`.

    No function here does I/O, uses threads or imports asyncio.

##### 3.3 `src/branchy/tree.py` (Modify)

*   **Type / Scope**: Tree model.
*   **Proposed Changes**: `add_message` gains an optional `user_message_id`
    argument. When it is given, it is used for the user node instead of a new
    uuid4, and a `ValueError` is raised if that id already exists. The
    assistant node keeps a generated uuid4.

#### Step 4 — `BranchingChat` route/record and many conversations (0.5.0)

##### 4.1 `src/branchy/chat.py` (Modify)

*   **Type / Scope**: Public sync API.
*   **Proposed Changes**:
    *   **Constructor:** `thread_id="default"` replaces `tree_id`, which is
        still accepted with a warning. New argument `cache_size=256`.
    *   **Shared parts:** one router, one LiteLLM client and one store are
        used for every conversation.
    *   **Tree cache:** an `OrderedDict` LRU of `thread_id` → (tree, lock).
        `_tree_for(thread_id)` returns a tree that is current with the store.
    *   **`route(prompt, *, thread_id=None, message_id=None, reply_to=None, new_topic=False) -> Turn`**,
        as in Technical Plan §4.
    *   **`record(turn, final_answer) -> str`**, as in Technical Plan §5:
        up to 5 attempts, reload on any failure, duplicate handling.
    *   **`add_message`** = `route` + reply + `record`, with a new
        `thread_id=` and `message_id=`.
    *   **`tree`** returns the default conversation's tree.
        `tree_for(thread_id)` is public.
    *   **Views:** `show_tree`, `explain`, `describe` and `message_id`
        accept `thread_id=`.
    *   **Viewer:** the snapshot provider serves every cached conversation;
        `viewer_app()` serves all conversations in the store.
    *   **Logging:** emits the events in Technical Plan §11.

##### 4.2 `src/branchy/__init__.py` (Modify)

*   **Type / Scope**: Package exports.
*   **Proposed Changes**: export `Turn`, `TopicRouter` and `TopicScore`. Keep
    `ThreadRouter` exported as an alias.

#### Step 5 — Store renames without behaviour change (0.5.0)

##### 5.1 `src/branchy/stores/__init__.py`, `src/branchy/stores/base.py`, `src/branchy/stores/sqlite.py` (Create)

*   **Type / Scope**: Store package.
*   **Proposed Changes**:
    *   Move the `TreeStore` protocol and `StoreConflict` into `base.py`, and
        `SQLiteStore` into `sqlite.py`. The SQL is unchanged.
    *   Rename protocol and method parameters from `tree_id` to `thread_id`
        (positional, so existing third-party stores still match).
    *   A primary-key violation on insert raises `StoreConflict` with
        `duplicate=True`.

##### 5.2 `src/branchy/store.py` (Modify)

*   **Type / Scope**: Compatibility module.
*   **Proposed Changes**: replaced by re-exports from `branchy.stores`, so
    existing imports keep working.

#### Step 6 — Tests for 0.5.0

##### 6.1 `tests/test_route_record.py` (Create)

*   **Type / Scope**: Unit tests.
*   **Proposed Changes**:
    *   `route` writes nothing.
    *   `history` and `messages` have the expected content.
    *   `record` keeps `decided_by` as `"rules"` or `"llm"`.
    *   A replayed `route` returns `replayed=True` with no LLM call.
    *   A duplicate `record` returns the same id and writes nothing.
    *   The same id with a different prompt raises.
    *   A conflict during record re-applies the decision: a `CONTINUE`
        target that gained a child becomes `FORK` with
        `reclassified_from="CONTINUE"` and `stale=True`.
    *   Five conflicts raise `StoreConflict` and leave memory equal to the
        store.
    *   A `Turn` survives `model_dump()` and `Turn(**data)` and records from
        a second chat object.

##### 6.2 `tests/test_many_threads.py` (Create)

*   **Type / Scope**: Unit tests.
*   **Proposed Changes**:
    *   One chat object with two `thread_id`s keeps the conversations
        separate.
    *   The LRU evicts at `cache_size` and reloads on next use.
    *   A write from another object is picked up on the next call.

##### 6.3 `tests/test_naming_aliases.py` (Create)

*   **Type / Scope**: Unit tests.
*   **Proposed Changes**:
    *   `tree_id=`, `decision.thread_id`, `decision.threads` and
        `ThreadRouter` still work and emit `DeprecationWarning`.
    *   A 0.4.0-style routing dict containing `thread_id`/`threads` loads
        into `RoutingDecision`.

##### 6.4 `tests/test_chat_and_viewer.py`, `tests/test_router.py`, `tests/test_judge.py`, `tests/conftest.py` (Modify)

*   **Type / Scope**: Existing tests.
*   **Proposed Changes**: use the new names (`thread_id=`, `topic_id`,
    `topics`, `TopicRouter`). The deterministic-decision test in
    `test_router.py` maps `topic_id`/`topics`. Behaviour assertions are not
    changed.

#### Step 7 — Example and README (0.5.0)

##### 7.1 `examples/openai_sdk.py` (Create)

*   **Type / Scope**: Example script.
*   **Proposed Changes**: about 30 lines:
    *   one `BranchingChat` created at startup;
    *   for each input line: `route()`, a call to the OpenAI SDK with
        `turn.messages`, then `record()`.

    It reads `LLM_MODEL` and `OPENAI_API_KEY` from the environment. It isn't
    run in CI.

##### 7.2 `examples/terminal.py` (Modify)

*   **Type / Scope**: Example script.
*   **Proposed Changes**: use `thread_id=` instead of `tree_id=` where it is
    passed.

##### 7.3 `README.md` (Modify)

*   **Type / Scope**: User documentation.
*   **Proposed Changes**:
    *   **New section "Using branchy with your own agent SDK"**:
        *   the three-step loop;
        *   the `Turn` fields;
        *   the vocabulary table (your SDK's thread id → `thread_id`;
            `topic_id` = a topic inside it);
        *   one object for the whole application;
        *   retries with `message_id`;
        *   a LangGraph `wrap_model_call` sketch and an OpenAI SDK sketch,
            both marked as examples, not supported APIs.
    *   **Accuracy limits:** state them in that section (48% of topic
        returns; a wrong branch gives less context than a flat transcript)
        and point to `reply_to=` / `new_topic=`.
    *   **API reference:** updated for the renames.
    *   **Storage:** a paragraph on the conflict policy.

##### 7.4 `CHANGELOG.md` (Modify)

*   **Type / Scope**: Release notes.
*   **Proposed Changes**: a 0.5.0 section with:
    *   **Added:** route/record, `Turn`, message-id idempotency, one object
        for many conversations, new decision fields, logging.
    *   **Changed:** the conflict policy in `add_message`.
    *   **Deprecated:** `tree_id`, `RoutingDecision.thread_id` and `threads`,
        `ThreadRouter`, `ThreadScore`.
    *   **Fixed:** the existing failed-save entry.

##### 7.5 `pyproject.toml` (Modify)

*   **Type / Scope**: Packaging.
*   **Proposed Changes**: version `0.5.0`.

#### Step 8 — Release 0.5.0

##### 8.1 `uv.lock` (Modify)

*   **Type / Scope**: Lock file.
*   **Proposed Changes**: regenerated with `uv lock` after the version bump.

#### Step 10 — Judge split (0.6.0)

##### 10.1 `src/branchy/router/judge.py` (Modify)

*   **Type / Scope**: LLM check.
*   **Proposed Changes**:
    *   `prepare(tree, message, decision, router) -> ReviewRequest | None`,
        where `ReviewRequest` holds the messages, the options and the start
        time.
    *   `conclude(tree, decision, router, request, answer=None, error=None) -> RoutingDecision`,
        holding today's parse-and-apply logic.
    *   `review()` = `prepare` + `self.complete` + `conclude`, with identical
        results.
    *   `async areview(...)` = `prepare` + `await self.acomplete` +
        `conclude`, inside `asyncio.wait_for(..., timeout=10)`. A timeout is
        recorded as `llm.error`.
    *   The constructor accepts an optional `acomplete`.

##### 10.2 `src/branchy/llm.py` (Modify)

*   **Type / Scope**: LiteLLM client.
*   **Proposed Changes**: `async acomplete(messages, **overrides)` using
    `litellm.acompletion`, and `async areply(history, user_message)`.

#### Step 11 — Async store (0.6.0)

##### 11.1 `src/branchy/stores/base.py` (Modify)

*   **Type / Scope**: Protocols.
*   **Proposed Changes**: an `AsyncTreeStore` `Protocol` with the same methods
    as `TreeStore`, as coroutines, plus `aclose()`.

##### 11.2 `src/branchy/stores/sqlite_async.py` (Create)

*   **Type / Scope**: Async SQLite store.
*   **Proposed Changes**: `AsyncSQLiteStore(path)` on `aiosqlite`:
    *   one connection opened lazily on first use;
    *   the same SQL text as `SQLiteStore`, shared through module-level
        constants in `sqlite.py`;
    *   `BEGIN IMMEDIATE` and the version check exactly as in the sync store;
    *   `aclose()`.

#### Step 12 — `AsyncBranchingChat` (0.6.0)

##### 12.1 `src/branchy/aio.py` (Create)

*   **Type / Scope**: Public async API.
*   **Proposed Changes**: `AsyncBranchingChat` with the same constructor
    arguments as `BranchingChat` (except `viewer=True`) and the coroutines
    `route`, `record`, `add_message` and `aclose`, plus `__aenter__` and
    `__aexit__`.
    *   The LRU cache holds `asyncio.Lock`s.
    *   Rules routing runs via `loop.run_in_executor(None, ...)`.
    *   Everything else goes through `core.py`, `RoutingJudge.areview`,
        `LiteLLMClient.areply` and `AsyncTreeStore`.
    *   `viewer_app()` is provided.

##### 12.2 `src/branchy/__init__.py` (Modify)

*   **Type / Scope**: Exports.
*   **Proposed Changes**: export `AsyncBranchingChat`, `AsyncTreeStore` and
    `AsyncSQLiteStore`.

#### Step 13 — Tests for 0.6.0

##### 13.1 `tests/test_store_contract.py` (Create)

*   **Type / Scope**: Contract tests.
*   **Proposed Changes**: one set of tests, run over `SQLiteStore` and
    `AsyncSQLiteStore` (and the Postgres stores from step 19), covering:
    *   `load` / `version` / `save_turn` / `list_trees` / `snapshot_all` /
        `global_version`;
    *   version conflict;
    *   duplicate message id;
    *   a fresh conversation;
    *   close.

    Async tests use the `anyio` pytest plugin, which is already installed,
    with `@pytest.mark.anyio`.

##### 13.2 `tests/test_async_chat.py` (Create)

*   **Type / Scope**: Unit tests.
*   **Proposed Changes**:
    *   The same scenarios as `test_route_record.py` and
        `test_many_threads.py` against `AsyncBranchingChat`, with results
        identical to the sync class.
    *   A slow fake `acompletion` doesn't block another coroutine.
    *   Cancellation during the check stores nothing.

##### 13.3 `tests/conftest.py` (Modify)

*   **Type / Scope**: Fixtures.
*   **Proposed Changes**: the fake LLM also patches `litellm.acompletion`, and
    there is a fixture parametrised over the store implementations.

#### Step 14 — Release 0.6.0

##### 14.1 `pyproject.toml`, `uv.lock`, `CHANGELOG.md`, `README.md` (Modify)

*   **Type / Scope**: Packaging and docs.
*   **Proposed Changes**:
    *   `pyproject.toml`: add `aiosqlite` to `dependencies`, set version
        `0.6.0`.
    *   `uv.lock`: regenerate.
    *   `CHANGELOG.md`: 0.6.0 section.
    *   `README.md`: an "Async" section with a FastAPI example that creates
        one `AsyncBranchingChat` at startup (lifespan) and calls `route` and
        `record` per request.

#### Step 15 — Postgres stores (0.7.0)

##### 15.1 `src/branchy/stores/postgres.py` (Create)

*   **Type / Scope**: Postgres stores.
*   **Proposed Changes**: `PostgresStore(conninfo=None, *, pool=None, schema="branchy")`
    and `AsyncPostgresStore(...)` on psycopg 3 and `psycopg_pool`.
    *   **Imports:** psycopg is imported lazily, with a clear error when the
        `[postgres]` extra is missing.
    *   **Tables:** `CREATE SCHEMA IF NOT EXISTS` and the three tables plus
        `meta(schema_version)`.
    *   **Save:** in one transaction, insert the conversation's `trees` row
        with `ON CONFLICT DO NOTHING`, take `SELECT ... FOR UPDATE`, check the
        version, insert the nodes, rewrite the stickers and bump the version.
    *   **Errors:** a unique violation becomes `StoreConflict(duplicate=True)`.
    *   **Closing:** only a pool branchy created is closed by it.

##### 15.2 `src/branchy/stores/base.py` (Modify)

*   **Type / Scope**: Store factory.
*   **Proposed Changes**: `open_store(url, *, async_=False)` maps:
    *   a path or `sqlite:///path` → `SQLiteStore` / `AsyncSQLiteStore`;
    *   `postgresql://...` → `PostgresStore` / `AsyncPostgresStore`.

##### 15.3 `src/branchy/stores/sqlite.py` (Modify)

*   **Type / Scope**: Schema version.
*   **Proposed Changes**:
    *   Set `PRAGMA user_version = 1` when it is 0.
    *   Refuse a value above 1 with a clear message naming both versions.

#### Step 16 — Viewer CLI (0.7.0)

##### 16.1 `src/branchy/viewer/__main__.py` (Modify)

*   **Type / Scope**: CLI.
*   **Proposed Changes**:
    *   `--store` (path or URL) with `--db` as an alias, falling back to the
        `BRANCHY_STORE` environment variable.
    *   `--thread` (repeatable) filter.
    *   Open the store with `open_store()`.
    *   Stop joining the private `viewer._thread` and use a public `wait()`
        on `TreeViewer` instead.

##### 16.2 `src/branchy/viewer/core.py`, `src/branchy/viewer/server.py` (Modify)

*   **Type / Scope**: Viewer.
*   **Proposed Changes**:
    *   `ViewerCore` accepts an optional set of thread ids and filters
        snapshots to them.
    *   `TreeViewer` gains `wait()`.

#### Step 17 — Packaging (0.7.0)

##### 17.1 `pyproject.toml`, `uv.lock` (Modify)

*   **Type / Scope**: Packaging.
*   **Proposed Changes**:
    *   Add the extra `postgres = ["psycopg[binary]>=3.2", "psycopg-pool>=3.2"]`.
    *   Add the extra to the dev dependency group for tests.
    *   Set version `0.7.0`.
    *   Regenerate `uv.lock`.

#### Step 18 — Docs (0.7.0)

##### 18.1 `README.md`, `CHANGELOG.md` (Modify)

*   **Type / Scope**: Documentation.
*   **Proposed Changes**:
    *   **README "Storage":** choosing a store, with SQLite for one machine
        and Postgres for several instances or autoscaling.
    *   **Postgres setup:** connection string or pool, the schema name, and
        `BRANCHY_STORE`.
    *   **Viewer:** `--store` and `--thread`, and the no-authentication
        warning.
    *   **CHANGELOG:** a 0.7.0 section.

#### Step 19 — Postgres tests and CI (0.7.0)

##### 19.1 `tests/test_store_contract.py`, `tests/conftest.py` (Modify)

*   **Type / Scope**: Tests.
*   **Proposed Changes**:
    *   Add both Postgres stores to the store fixture when
        `BRANCHY_TEST_POSTGRES_DSN` is set, and skip them otherwise.
    *   Add a two-process conflict test against Postgres.

##### 19.2 `.github/workflows/tests.yml` (Modify)

*   **Type / Scope**: CI.
*   **Proposed Changes**: a `postgres` job with a `postgres:16` service
    container that sets `BRANCHY_TEST_POSTGRES_DSN` and runs the contract and
    chat tests.

### Verification Plan

*   **Compilation/Build**: `uv build` produces a wheel and sdist; `uv sync`
    with and without `--extra postgres`.
*   **Unit Tests**: `uv run pytest` on every push, with all tests passing,
    including the new route/record, many-thread, alias, async and store
    contract tests.
*   **Static Analysis & Linting**: `uv run python -m compileall src`; no new
    linter is introduced by this design.
*   **Test Coverage Requirement**: every new public method (`route`, `record`,
    `Turn`, `AsyncBranchingChat` methods, each store's protocol methods) is
    covered by at least one passing and one failing-path test. No numeric
    coverage gate is added.
*   **E2E/Integration**:
    *   `uv run python eval/run.py --check-baseline eval/baseline.json`
        reports no change in correct placements, history lost or TENTATIVE
        counts (goal G10).
    *   The Postgres CI job passes the contract tests and the two-process
        conflict test (goal G8).
    *   Manual check: run `examples/openai_sdk.py` with a real key, and run
        the README FastAPI example as three processes on one Postgres
        (CUJ 6).

--------------------------------------------------------------------------------

<!-- Provenance: Indicates initial structural drafting via EGM. -->

*Drafted with EGM*
